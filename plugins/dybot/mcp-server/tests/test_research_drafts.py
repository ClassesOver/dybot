"""草稿、固定确认、上下文清单与正式批次的真实文件闭环。"""
import copy
import json
from pathlib import Path

import pytest
import server
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.qa_store import read_qa
from dybot.superpowers.engine.basic_memory import BasicMemoryAdapter


@pytest.fixture(autouse=True)
def isolated_trace(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def call(root, tool='dy_research_draft', **args):
    # 这些测试覆盖草稿内容和提交；入口门禁另由 batch_uploads 覆盖。
    if tool == 'dy_research_draft' and args.get('action') == 'save' and not args.get('draft_id'):
        module = args.get('module', 'expense')
        from dybot.superpowers.engine import qa_drafts
        initial = qa_drafts.draft_action(root, module, action='start', scope_id=args.get('scope_id'))
        selected = qa_drafts.draft_action(root, module, action='choose_method', draft_id=initial['draft_id'],
            expected_revision=initial['draft_revision'], mode=args.pop('mode', 'interactive'))
        args.update(draft_id=selected['draft_id'], expected_revision=selected['draft_revision'])
    result, error = server.execute_engine_tool(tool, dict({'trace_id': 'draft-regression', 'module': 'expense'}, **args), root)
    assert error is None, error
    if tool == 'dy_research_draft' and args.get('action') == 'save' and result['phase'] != 'closed':
        result, error = server.execute_engine_tool(tool, dict(trace_id='draft-preview', module=args.get('module', 'expense'),
            action='prepare_confirmation', draft_id=result['draft_id'], expected_revision=result['draft_revision']), root)
        assert error is None, error
    return result


def candidate(module='expense', index=0, **changes):
    return dict(question_id=load_template(module)['questions'][index]['question_id'],
                answer='本期使用移动报销', research_complete=False, expected_revision=None,
                pending=['公司范围待补'], completion_basis='尚缺公司范围', **changes)


def draft(root, **args):
    return call(root, action='save', answers=[candidate()], **args)


def submit(root, state, batch='草稿确认', **args):
    return call(root, 'dy_research_answers_save', draft_id=state['draft_id'],
                draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
                question_ids=state['question_ids'], batch_id=batch, confirmed=True, **args)


def test_draft_is_fast_pure_candidate_and_survives_process_read(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_workbook
    monkeypatch.setattr(qa_workbook, '_make_book', lambda *a: pytest.fail('草稿不能构建答卷'))
    one = draft(tmp_path)
    two = draft(tmp_path)
    listing = call(tmp_path, action='read')
    assert len(listing['drafts']) == 2 and 'answers' not in listing
    again = call(tmp_path, action='read', draft_id=one['draft_id'], recovered=True)
    assert again['answers'] == one['answers'] and again['card'] == one['card']
    assert two['draft_id'] != one['draft_id']
    assert read_qa(tmp_path, 'expense')['confirmed_count'] == 0
    assert not list((tmp_path / '.dy_superpowers/research-drafts').rglob('*.md'))


def test_fixed_card_contains_full_answers_and_empty_fields_in_order(tmp_path):
    state = draft(tmp_path)
    card = state['card']
    question = load_template('expense')['questions'][0]['question']
    assert card == (f'问题：{question}\n整理后的回答：本期使用移动报销\n'
                    '关联附件数据条数：0 条\n待补内容：公司范围待补\n完成情况：部分完成\n\n'
                    '请选择：确认保存并继续；修改内容；继续问答')
    assert state['draft_id'] not in card


def test_revision_conflict_stale_card_and_unknown_fields_are_rejected(tmp_path):
    state = draft(tmp_path)
    changed = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'],
                   answers=[{**candidate(), 'answer': '本期不启用移动报销'}])
    for tool, args in [('dy_research_draft', dict(action='save', draft_id=state['draft_id'],
                        expected_revision=state['draft_revision'], answers=[])),
                       ('dy_research_answers_save', dict(draft_id=state['draft_id'],
                        draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
                        question_ids=state['question_ids'], batch_id='旧卡片', confirmed=True))]:
        result, error = server.execute_engine_tool(tool, dict(trace_id='stale', module='expense', **args), tmp_path)
        assert result is None and error and ('修订' in error['message'] or '确认' in error['message'])
    assert call(tmp_path, action='read', draft_id=state['draft_id'])['answers'] == changed['answers']
    forged = {**state, 'confirmation_digest': '0' * 64}
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='forged-card', module='expense',
        draft_id=forged['draft_id'], draft_revision=forged['draft_revision'],
        confirmation_digest=forged['confirmation_digest'], question_ids=forged['question_ids'],
        batch_id='伪造卡片', confirmed=True), tmp_path)
    assert result is None and error and '卡片' in error['message']


def test_end_state_paused_groups_and_mode_survive_recovery(tmp_path):
    state = draft(tmp_path, phase='ending', paused_question_ids=[candidate()['question_id']], mode='interactive')
    again = call(tmp_path, action='read', draft_id=state['draft_id'], recovered=True)
    assert again['phase'] == 'ending' and again['mode'] == 'interactive'
    assert again['paused_question_ids'] == state['paused_question_ids']
    assert '确认保存并结束；修改内容；放弃未保存内容并结束' in again['card']
    changed = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'],
                   answers=[{**candidate(), 'answer': '结束前补充回答'}])
    assert changed['phase'] == 'ending'


def test_confirmed_batch_readback_cleanup_and_replay(tmp_path):
    state = draft(tmp_path, phase='ending')
    saved = submit(tmp_path, state)
    assert saved['records'][0]['answer'] == candidate()['answer']
    assert saved['partial_count'] == 1
    current = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert current['answers'] == [] and current['phase'] == 'closed'
    replay = submit(tmp_path, state)
    assert replay['answer_version'] == saved['answer_version'] and replay['idempotent']


def test_new_answers_during_save_are_not_removed(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_store
    state = draft(tmp_path)
    original = qa_store.commit_qa
    def concurrent(*args, **kwargs):
        call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'],
             answers=[{**candidate(), 'answer': '保存期间新增要求'}])
        return original(*args, **kwargs)
    monkeypatch.setattr(qa_store, 'commit_qa', concurrent)
    submit(tmp_path, state)
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert remaining['answers'][0]['answer'] == '保存期间新增要求'
    assert remaining['phase'] != 'closed'


def test_partial_group_selection_cannot_omit_other_candidates(tmp_path):
    state = call(tmp_path, action='save', answers=[candidate(), candidate(index=1)])
    result, error = server.execute_engine_tool('dy_research_draft', dict(trace_id='partial', module='expense',
        action='read', draft_id=state['draft_id'], question_ids=[candidate()['question_id']]), tmp_path)
    assert result is None and error and '全部' in error['message']
    saved = submit(tmp_path, state)
    assert len(saved['records']) == 2


def test_unchanged_candidate_keeps_confirmation_and_generated_list(tmp_path):
    a = {**candidate(index=7), 'details': [{'sheet': '003｜角色分工清单', 'rows': [{'角色名称 *': '候选角色'}]}]}
    state = call(tmp_path, action='save', answers=[a])
    same = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'], answers=[a])
    assert same['draft_revision'] == state['draft_revision']
    assert same['confirmation_digest'] == state['confirmation_digest']
    minimal = {k: a[k] for k in ('question_id', 'answer', 'research_complete', 'expected_revision')}
    updated = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'], answers=[minimal])
    assert updated['answers'][0]['details'] == a['details']


def test_inherited_materials_are_preserved_without_card_expansion(tmp_path):
    from dybot.superpowers.engine import qa_store
    source = tmp_path / '确认材料.txt'
    source.write_text('本期角色要求', encoding='utf-8')
    attachment = dict(reference=source.name, sha256=qa_store._file_digest(source), requirements=['当前确认要求'])
    answer = {key: value for key, value in candidate(index=7).items()
              if key in ('question_id', 'answer', 'research_complete', 'expected_revision')}
    saved = qa_store.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=load_template('expense')['revision'],
        answers=[{**answer, 'attachments': [attachment]}], batch_id='确认原材料', confirmed=True)
    new = call(tmp_path, action='save', answers=[{**candidate(index=7), 'expected_revision': saved['records'][0]['revision']}])
    assert all(text not in new['card'] for text in ('确认材料.txt', '当前确认要求', '关联清单'))
    preserved = submit(tmp_path, new)
    assert preserved['records'][0]['attachments'] == [attachment]


def test_required_fields_inside_bound_details_are_checked(tmp_path):
    from dybot.superpowers.engine import qa_drafts
    t = load_template('general-ledger')
    item = {**candidate('general-ledger', index=1), 'pending': [], 'details': [],
        'attachments': [{'reference': 'exists.json', 'sha256': '0'*64, 'requirements': [],
                         'details': [{'sheet': '001｜公司清单', 'rows': [{'公司名称 *': '甲院'}]}]}]}
    assert any('本位币 *' in gap for gap in qa_drafts._gaps(t, item))


def test_old_entry_batch_collision_does_not_clear_unsaved_candidates(tmp_path):
    from dybot.superpowers.engine.qa_store import commit_qa
    t = load_template('expense')
    commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=t['revision'], batch_id='旧批次',
        confirmed=True, answers=[{k: v for k, v in candidate().items() if k in {
            'question_id', 'answer', 'research_complete', 'expected_revision'}}])
    prior = read_qa(tmp_path, 'expense')['records'][0]
    state = call(tmp_path, action='save', answers=[{**candidate(), 'answer': '未保存的新回答', 'expected_revision': prior['revision']}])
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='batch-collision', module='expense',
        draft_id=state['draft_id'], draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id='旧批次', confirmed=True), tmp_path)
    assert error and result is None
    status = call(tmp_path, 'dy_research_save_control', action='status', batch_id='旧批次')
    assert status['status'] == 'failed'
    restored = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert restored['answers'][0]['answer'] == '未保存的新回答'


def test_discard_keeps_only_saved_binding_for_response_loss_replay(tmp_path):
    state = draft(tmp_path)
    saved = submit(tmp_path, state)
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    unsaved = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=remaining['draft_revision'],
        answers=[{**candidate(index=1), 'answer': '放弃时须清理的未保存内容'}])
    call(tmp_path, action='discard', draft_id=state['draft_id'], expected_revision=unsaved['draft_revision'])
    assert not any('放弃时须清理的未保存内容' in p.read_text() for p in
        (tmp_path / '.dy_superpowers/research-drafts').glob('expense/*.json'))
    replay = submit(tmp_path, state)
    assert replay['idempotent'] and replay['answer_version'] == saved['answer_version']


def test_mutable_draft_cannot_be_bound_as_formal_material(tmp_path):
    from dybot.superpowers.engine import qa_store
    file = tmp_path / '.dy_superpowers/research-drafts/expense/source.json'
    file.parent.mkdir(parents=True)
    file.write_text('未确认草稿')
    a = {**candidate(), 'attachments': [dict(reference=str(file.relative_to(tmp_path)),
        sha256=qa_store._file_digest(file), requirements=['不能引用待清理草稿'])]}
    initial = call(tmp_path, action='save', answers=[])
    result, error = server.execute_engine_tool('dy_research_draft', dict(trace_id='internal-material', module='expense',
        action='save', draft_id=initial['draft_id'], expected_revision=initial['draft_revision'], answers=[a]), tmp_path)
    assert result is None and error and '草稿' in error['message']


def test_generated_content_hash_is_not_mistaken_for_phone_number(tmp_path):
    from dybot.superpowers.engine import qa_store
    template = load_template('expense')
    digest = 'a' * 20 + '13812345678' + 'b' * 33
    bound = dict(reference=f'.dy_superpowers/research-materials/expense/{digest}.json',
                 sha256=digest, requirements=['根据用户回答整理'])
    assert qa_store._attachments(None, [bound], template, template['questions'][0], verify_files=False) == [bound]


def test_omitted_nested_details_keeps_unsaved_candidate_and_explicit_empty_clears(tmp_path):
    from dybot.superpowers.engine import qa_store
    file = tmp_path / '材料.txt'
    file.write_text('固定材料')
    bound = dict(reference=file.name, sha256=qa_store._file_digest(file), requirements=['原要求'])
    def details(label):
        return [dict(sheet='003｜角色分工清单', rows=[{'角色名称 *': label}])]
    t = load_template('expense')
    first = qa_store.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=t['revision'],
        answers=[dict(question_id=t['questions'][7]['question_id'], answer='原答案', research_complete=False,
            expected_revision=None, attachments=[bound])], batch_id='原确认材料', confirmed=True)
    a = {**candidate(index=7), 'expected_revision': first['records'][0]['revision']}
    state = call(tmp_path, action='save', answers=[{**a, 'attachments': [{**bound, 'details': details('候选B')}]}])
    updated = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=state['draft_revision'],
        answers=[{**a, 'attachments': [{**bound, 'requirements': ['补充要求']}]}])
    assert updated['answers'][0]['attachments'][0]['details'] == details('候选B')
    cleared = call(tmp_path, action='save', draft_id=state['draft_id'], expected_revision=updated['draft_revision'],
        answers=[{**a, 'attachments': [{**bound, 'details': []}]}])
    assert cleared['answers'][0]['attachments'][0]['details'] == []
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='reject-clear-legacy', module='expense',
        draft_id=cleared['draft_id'], draft_revision=cleared['draft_revision'], confirmation_digest=cleared['confirmation_digest'],
        question_ids=cleared['question_ids'], batch_id='拒绝清空历史明细', confirmed=True), tmp_path)
    assert result is None and error and ('只读' in error['message'] or '上传' in error['message'])
    assert read_qa(tmp_path, 'expense')['answer_version'] == first['answer_version']


def test_generated_details_cannot_publish_or_create_model_material_files(tmp_path):
    row = {'角色名称 *': '本期角色', '适用公司': False}
    a = {**candidate(index=7), 'details': [{'sheet': '003｜角色分工清单', 'rows': [row]}]}
    state = call(tmp_path, action='save', answers=[a])
    assert '本期角色' not in state['card'] and 'False' not in state['card']
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='reject-model-material', module='expense',
        draft_id=state['draft_id'], draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id='禁止生成附件', confirmed=True), tmp_path)
    assert result is None and error and '上传' in error['message']
    assert read_qa(tmp_path, 'expense')['records'] == []
    assert not list((tmp_path / '.dy_superpowers/research-materials').rglob('*.json'))
    assert call(tmp_path, action='read', draft_id=state['draft_id'])['answers'][0]['details'] == a['details']


def test_missing_required_fields_prevent_complete_generated_list(tmp_path):
    a = {**candidate('general-ledger', index=1), 'pending': [], 'research_complete': True,
         'answer': '甲院、乙院两家公司上线',
         'completion_review': {'companies': ['甲院', '乙院'], 'company_basis': '甲院、乙院两家公司上线'},
         'details': [{'sheet': '001｜公司清单', 'rows': [{'公司名称 *': '甲院'}]}]}
    state = call(tmp_path, action='save', module='general-ledger', answers=[a])
    assert '待补内容：相关材料待提供' in state['card']
    assert '本位币 *' not in state['card']
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='incomplete', module='general-ledger',
        draft_id=state['draft_id'], draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id='不完整', confirmed=True), tmp_path)
    assert result is None and error and '上传' in error['message']
    assert read_qa(tmp_path, 'general-ledger')['records'] == []


def test_pending_items_cannot_be_marked_complete(tmp_path):
    state = call(tmp_path, action='save', answers=[{**candidate(), 'research_complete': True}])
    assert state['answers'][0]['research_complete'] is False
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='pending', module='expense',
        draft_id=state['draft_id'], draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id='待补', confirmed=True), tmp_path)
    assert error is None
    assert result['records'][0]['research_complete'] is False


def test_drafts_and_generated_materials_never_appear_in_memory_search(tmp_path):
    state = draft(tmp_path)
    adapter = BasicMemoryAdapter(tmp_path)
    rows = [{'path': 'research-drafts/expense/a.json', 'content': '草稿'},
            {'path': 'research-materials/expense/a.json', 'content': '整理材料'},
            {'path': 'profile.md', 'content': '正式记忆'}]
    assert adapter._filter_results(rows, None) == rows[2:]


@pytest.mark.parametrize('mutation', ['secret', 'unknown_sheet', 'unknown_field', 'symlink'])
def test_draft_validation_rejects_unsafe_or_unmapped_content(tmp_path, mutation):
    a = candidate()
    if mutation == 'secret':
        a['answer'] = 'password=not-safe'
    elif mutation == 'unknown_sheet':
        a['details'] = [{'sheet': '不存在', 'rows': [{'名称': '应用'}]}]
    elif mutation == 'unknown_field':
        a['arbitrary'] = '非合同字段'
    else:
        outside = tmp_path / 'outside'; outside.mkdir()
        (tmp_path / '.dy_superpowers').symlink_to(outside, target_is_directory=True)
    result, error = server.execute_engine_tool('dy_research_draft', dict(trace_id='invalid-draft', module='expense',
        action='save', answers=[a]), tmp_path)
    assert result is None and error and error['code'] == -32602


def test_template_drift_preserves_draft_but_blocks_submission(tmp_path):
    state = draft(tmp_path)
    file = next((tmp_path / '.dy_superpowers/research-drafts').rglob(state['draft_id'] + '.json'))
    value = json.loads(file.read_text())
    from dybot.superpowers.engine.qa_store import _envelope, _json
    value['data']['template_revision'] = '旧模板'
    file.write_text(_json(_envelope(value['data'])))
    content = file.read_bytes()
    result, error = server.execute_engine_tool('dy_research_draft', dict(trace_id='old-draft', module='expense',
        action='read', draft_id=state['draft_id']), tmp_path)
    assert error is None and result['migration_status'] == 'blocked'
    assert '旧草稿' in result['blocking_reasons'][0]['reason']
    assert file.read_bytes() == content
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='drift', module='expense',
        draft_id=state['draft_id'], draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id='模板漂移', confirmed=True), tmp_path)
    assert error is None and result['migration_status'] == 'blocked'
    assert '模板' in result['blocking_reasons'][0]['reason']
    assert file.read_bytes() == content


@pytest.mark.parametrize('phase', ['asking', 'ending'])
def test_multiple_cards_repeat_only_question_blocks_and_recover_same_phase(tmp_path, phase):
    items = [{**candidate(index=i), 'pending': [], 'research_complete': True} for i in range(2)]
    state = call(tmp_path, action='save', answers=items, phase=phase)
    options = ('确认保存并结束；修改内容；放弃未保存内容并结束' if phase == 'ending'
               else '确认保存并继续；修改内容；继续问答')
    blocks = [f"问题：{q['question']}\n整理后的回答：本期使用移动报销\n关联附件数据条数：0 条\n待补内容：无\n完成情况：完整"
              for q in load_template('expense')['questions'][:2]]
    assert state['card'] == '\n\n'.join(blocks) + '\n\n请选择：' + options
    restored = call(tmp_path, action='read', draft_id=state['draft_id'], recovered=True)
    assert restored['card'] == state['card']


def test_attachment_gaps_hide_names_but_remain_bound_to_confirmation(tmp_path):
    item = {**candidate(index=7), 'pending': ['公司范围待补', '003｜角色分工清单：附件待上传'],
            'details': [{'sheet': '003｜角色分工清单', 'rows': []}]}
    first = call(tmp_path, action='save', answers=[item])
    assert '待补内容：公司范围待补；相关材料待提供' in first['card']
    changed = call(tmp_path, action='save', draft_id=first['draft_id'],
        expected_revision=first['draft_revision'], answers=[{**item, 'details': [
            {'sheet': '003｜角色分工清单', 'rows': [{'角色名称 *': '确认后的角色'}]}]}])
    assert changed['confirmation_digest'] != first['confirmation_digest']
