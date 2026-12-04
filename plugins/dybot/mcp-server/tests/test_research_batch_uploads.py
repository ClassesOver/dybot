"""会话内收集多次上传，统一预览并原子发布。"""
import pytest
from openpyxl import Workbook

from dybot.superpowers.engine import qa_drafts, qa_imports, qa_store, qa_workbook
from dybot.superpowers.engine.qa_templates import load_template


def answer(index=0, **updates):
    return dict(question_id=load_template('expense')['questions'][index]['question_id'],
                answer='按本期配置执行', research_complete=True, expected_revision=None, **updates)


def call(root, state=None, **args):
    if state:
        args.update(draft_id=state['draft_id'], expected_revision=state['draft_revision'])
    return qa_drafts.draft_action(root, 'expense', **args)


def begin(root):
    return call(root, call(root, action='start'), action='choose_method', mode='interactive')


def upload(root, name, index=0, value=0):
    path = root / (name + '.xlsx')
    book = Workbook()
    book.active.title = name
    book.active.append(['项目', '值'])
    book.active.append(['实际配置', value])
    book.save(path)
    result = qa_imports.import_upload(root, path, module='expense', mode='attachment_only')
    return {'import_id': result['import_id'], 'attachment_bindings': [{
        'attachment_id': result['attachments'][0]['attachment_id'],
        'question_ids': [answer(index)['question_id']], 'action': 'replace'}]}


def save(root, state, batch='统一保存'):
    return qa_drafts.commit_draft(root, 'expense', draft_id=state['draft_id'],
        draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
        question_ids=state['question_ids'], batch_id=batch, confirmed=True)


def test_start_requires_explicit_choice_and_collecting_has_no_card(tmp_path):
    waiting = call(tmp_path, action='start', mode='interactive')
    assert waiting['mode'] is None and waiting['next_action'] == 'choose_method'
    assert waiting['method_prompt'] == '请选择调研方式：\n1. 模板填答\n2. 逐题问答'
    with pytest.raises(ValueError, match='选择调研方式'):
        call(tmp_path, waiting, action='save', answers=[answer()])
    state = call(tmp_path, waiting, action='choose_method', mode='interactive')
    staged = call(tmp_path, state, action='save', answers=[answer()])
    assert staged['card'] == '' and staged['next_question']['question_id'] == answer(1)['question_id']
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []


def test_multiple_uploads_one_confirmation_one_version_and_replay(tmp_path):
    first, second = upload(tmp_path, '清单甲'), upload(tmp_path, '清单乙', 1)
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[first])
    state = call(tmp_path, state, action='save', answers=[answer(1)], uploads=[second])
    assert len(state['uploads']) == 2 and not state['card']
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    assert state['card'].count('请选择：') == 1
    assert len(state['attachment_preview']) == 2
    assert all('completion' not in preview and 'answers' not in preview for preview in state['attachment_preview'])
    assert all(name in state['card'] for name in ('清单甲.xlsx', '清单乙.xlsx'))
    assert '关联附件数据条数：清单甲：1 条' in state['card']
    assert '关联附件数据条数：清单乙：1 条' in state['card']
    result = save(tmp_path, state)
    assert result['version_number'] == 1
    assert len(result['attachment_bindings']) == 2
    assert len(result['records']) == 2
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert remaining['uploads'] == [] and remaining['answers'] == [] and remaining['phase'] == 'closed'
    assert save(tmp_path, state)['answer_version'] == result['answer_version']


def test_replacement_conflict_preserves_all_candidates_for_clarification(tmp_path):
    first = upload(tmp_path, '同一清单')
    second = upload(tmp_path, '同一清单', value=False)
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[first, second])
    assert len(state['uploads']) == 2
    assert state['next_action'] == 'clarify_attachments'
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    assert state['next_action'] == 'clarify_attachments' and state['card'] == ''
    assert state['confirmation_digest'] is None
    state = call(tmp_path, state, action='save', remove_import_ids=[second['import_id']])
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    assert save(tmp_path, state)['version_number'] == 1


def test_publish_failure_keeps_whole_batch_and_no_formal_version(tmp_path, monkeypatch):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer(), answer(1)],
                 uploads=[upload(tmp_path, '甲'), upload(tmp_path, '乙', 1)])
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    def fail(*args, **kwargs):
        raise OSError('模拟写入失败')
    monkeypatch.setattr(qa_workbook, 'build_workbook', fail)
    with pytest.raises(OSError):
        save(tmp_path, state)
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert len(remaining['uploads']) == len(remaining['answers']) == 2


def test_resume_preserves_ending_intent_and_invalidates_old_choice(tmp_path):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()])
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    resumed = call(tmp_path, state, action='start', mode='template')
    assert resumed['mode'] is None and resumed['phase'] == 'ending'
    chosen = call(tmp_path, resumed, action='choose_method', mode='template')
    assert chosen['next_action'] == 'confirm_batch' and '确认保存并结束' in chosen['card']


def test_intermediate_confirmation_includes_all_candidates(tmp_path):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer(), answer(1)])
    with pytest.raises(ValueError, match='全部'):
        call(tmp_path, state, action='prepare_confirmation', question_ids=[answer()['question_id']])
    state = call(tmp_path, state, action='prepare_confirmation')
    assert state['card'].endswith('确认保存并继续；修改内容；继续问答')
    save(tmp_path, state)
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert remaining['phase'] == 'asking' and remaining['next_action'] == 'ask_next'


def test_attachment_only_batch_reuses_confirmed_answer(tmp_path):
    original = qa_store.commit_qa(tmp_path, 'expense', scope='当前项目',
        template_revision=load_template('expense')['revision'], answers=[answer()],
        batch_id='原答案', confirmed=True)
    state = call(tmp_path, begin(tmp_path), action='save', uploads=[upload(tmp_path, '补充材料')])
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    assert len(state['answers']) == 1 and state['answers'][0]['answer'] == answer()['answer']
    saved = save(tmp_path, state)
    assert saved['version_number'] == original['version_number'] + 1
    assert saved['records'][0]['answer'] == answer()['answer']


def test_changed_upload_strategy_invalidates_old_confirmation(tmp_path):
    entry = upload(tmp_path, '材料')
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[entry])
    card = call(tmp_path, state, action='prepare_confirmation')
    replacement = {**entry, 'attachment_bindings': [{**entry['attachment_bindings'][0], 'action': 'new_sheet'}]}
    changed = call(tmp_path, card, action='save', uploads=[replacement])
    assert changed['confirmation_digest'] != card['confirmation_digest']
    with pytest.raises(ValueError, match='修订|变化'):
        save(tmp_path, card)
    assert save(tmp_path, changed)['attachment_bindings'][0]['sheet'] != '材料'


def test_concurrent_answer_changes_survive_batch_cleanup(tmp_path, monkeypatch):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[upload(tmp_path, '材料')])
    state = call(tmp_path, state, action='prepare_confirmation')
    commit = qa_store.commit_qa
    def interleave(*args, **kwargs):
        call(tmp_path, state, action='save', answers=[{**answer(), 'answer': '保存期间的新要求'}])
        return commit(*args, **kwargs)
    monkeypatch.setattr(qa_store, 'commit_qa', interleave)
    save(tmp_path, state)
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert remaining['answers'][0]['answer'] == '保存期间的新要求'
    assert remaining['uploads'] == []


def test_company_change_does_not_invalidate_unrelated_numbering_answer(tmp_path):
    template = load_template('general-ledger')
    company = dict(question_id='GL-1-002-1', answer='本期单公司上线', research_complete=True, expected_revision=None)
    numbering = dict(question_id='GL-6-015-1', answer='统一按月编号', research_complete=True, expected_revision=None)
    original = qa_store.commit_qa(tmp_path, 'general-ledger', scope='当前项目', template_revision=template['revision'],
        answers=[company, numbering], batch_id='原范围', confirmed=True)
    state = qa_drafts.draft_action(tmp_path, 'general-ledger', action='start')
    state = qa_drafts.draft_action(tmp_path, 'general-ledger', action='choose_method', draft_id=state['draft_id'],
        expected_revision=state['draft_revision'], mode='interactive')
    company.update(answer='本期甲公司、乙公司两家公司上线。', expected_revision=original['records'][0]['revision'],
        completion_review={'companies': ['甲公司', '乙公司'], 'company_basis': '本期甲公司、乙公司两家公司上线'})
    state = qa_drafts.draft_action(tmp_path, 'general-ledger', action='save', draft_id=state['draft_id'],
        expected_revision=state['draft_revision'], answers=[company])
    card = qa_drafts.draft_action(tmp_path, 'general-ledger', action='prepare_confirmation', draft_id=state['draft_id'],
        expected_revision=state['draft_revision'], phase='ending')
    assert {item['question_id'] for item in card['answers']} == {'GL-1-002-1'}
    saved = qa_drafts.commit_draft(tmp_path, 'general-ledger', draft_id=card['draft_id'],
        draft_revision=card['draft_revision'], confirmation_digest=card['confirmation_digest'],
        question_ids=card['question_ids'], batch_id='统一确认新范围', confirmed=True)
    assert next(item for item in saved['records'] if item['question_id'] == 'GL-6-015-1')['research_complete']


def test_continue_after_intermediate_card_preserves_candidates(tmp_path):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()])
    card = call(tmp_path, state, action='prepare_confirmation')
    continuing = call(tmp_path, card, action='continue')
    assert continuing['answers'] == card['answers']
    assert continuing['card'] == '' and continuing['next_action'] == 'ask_next'
    with pytest.raises(ValueError, match='卡片|修订'):
        save(tmp_path, card)


def test_confirmation_counts_exclude_marked_rows_but_keep_real_placeholder_gaps(tmp_path):
    template = load_template('expense')
    question = next(q for q in template['questions'] if q['question_id'] == 'DY-EXP-03-1')
    attachment = next(page for page in template['attachments'] if page['name'] == '003｜角色分工清单')
    book = Workbook()
    sheet = book.active
    sheet.title = '003｜角色分工清单'
    sheet.append(attachment['headers'])
    sheet.append(['示例'] + ['模板内容'] * (len(attachment['headers']) - 1))
    sheet.append(attachment['headers'])
    sheet.append([None] + ['待填写'] * (len(attachment['headers']) - 1))
    sheet.append([None, False] + ['实际内容'] * (len(attachment['headers']) - 2))
    path = tmp_path / '角色清单.xlsx'
    book.save(path)
    imported = qa_imports.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    entry = dict(import_id=imported['import_id'], attachment_bindings=[dict(
        attachment_id=imported['attachments'][0]['attachment_id'],
        question_ids=[question['question_id']], action='replace')])
    state = call(tmp_path, begin(tmp_path), action='save',
        answers=[{**answer(), 'question_id': question['question_id']}], uploads=[entry])
    card = call(tmp_path, state, action='prepare_confirmation')
    assert '关联附件数据条数：003｜角色分工清单：2 条' in card['card']
    assert card['answers'][0]['research_complete'] is False


def test_identical_uploaded_batch_does_not_create_another_version(tmp_path):
    entry = upload(tmp_path, '同内容材料')
    first = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[entry])
    first = call(tmp_path, first, action='prepare_confirmation', phase='ending')
    original = save(tmp_path, first)
    # 发布后重新导入同一真实文件，绑定到同一题和同一工作表。
    imported = qa_imports.import_upload(tmp_path, tmp_path / '同内容材料.xlsx', module='expense', mode='attachment_only')
    entry = {**entry, 'import_id': imported['import_id'], 'attachment_bindings': [{
        **entry['attachment_bindings'][0], 'attachment_id': imported['attachments'][0]['attachment_id']}]}
    state = call(tmp_path, begin(tmp_path), action='save', uploads=[entry])
    state = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    replay = save(tmp_path, state, batch='无变更再确认')
    assert replay['answer_version'] == original['answer_version']
    assert replay['stored'] is False


def test_renamed_template_page_does_not_count_original_example(tmp_path):
    template = load_template('expense')
    attachment = next(page for page in template['attachments'] if page['name'] == '003｜角色分工清单')
    source = qa_workbook._source_workbook('expense')
    example = list(next(source['003｜角色分工清单'].iter_rows(min_row=3, max_row=3, values_only=True)))[:len(attachment['headers'])]
    source.close()
    book = Workbook()
    book.active.title = '本期角色清单'
    book.active.append(attachment['headers'])
    book.active.append(example)
    path = tmp_path / '重命名清单.xlsx'
    book.save(path)
    imported = qa_imports.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    entry = dict(import_id=imported['import_id'], attachment_bindings=[dict(
        attachment_id=imported['attachments'][0]['attachment_id'], question_ids=['DY-EXP-03-1'], action='replace')])
    state = call(tmp_path, begin(tmp_path), action='save',
        answers=[{**answer(), 'question_id': 'DY-EXP-03-1'}], uploads=[entry])
    card = call(tmp_path, state, action='prepare_confirmation')
    assert '关联附件数据条数：本期角色清单：0 条' in card['card']


def test_failed_batch_cannot_retry_old_confirmation_after_edit(tmp_path, monkeypatch):
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()])
    card = call(tmp_path, state, action='prepare_confirmation')
    build = qa_workbook.build_workbook
    def fail(*args, **kwargs):
        raise OSError('模拟失败')
    monkeypatch.setattr(qa_workbook, 'build_workbook', fail)
    with pytest.raises(OSError):
        save(tmp_path, card)
    changed = call(tmp_path, card, action='save', answers=[{**answer(), 'answer': '修改后的新结论'}])
    monkeypatch.setattr(qa_workbook, 'build_workbook', build)
    with pytest.raises(ValueError, match='修订|变化|确认'):
        save(tmp_path, card)
    saved = save(tmp_path, changed, batch='修改后重新确认')
    assert saved['records'][0]['answer'] == '修改后的新结论'


def test_resolved_target_collision_preserves_both_uploads_for_clarification(tmp_path):
    first = upload(tmp_path, '同一清单')
    first['attachment_bindings'][0]['action'] = 'new_sheet'
    second = upload(tmp_path, '同一清单_V001')
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[first, second])
    assert len(state['uploads']) == 2
    assert state['next_action'] == 'clarify_attachments'
    state = call(tmp_path, state, action='prepare_confirmation')
    assert state['next_action'] == 'clarify_attachments' and state['card'] == ''
    assert state['confirmation_digest'] is None


def test_template_upload_does_not_repeat_export(tmp_path):
    state = call(tmp_path, call(tmp_path, action='start'), action='choose_method', mode='template')
    assert state['next_action'] == 'export_checklist'
    collected = call(tmp_path, state, action='save', answers=[answer()], uploads=[upload(tmp_path, '填答附件')])
    assert collected['next_action'] == 'collect_uploads' and collected['card'] == ''
    current = qa_store.read_qa(tmp_path, 'expense')
    assert qa_drafts.next_step(load_template('expense'), collected, current)['next_action'] == 'collect_uploads'
    restarted = call(tmp_path, collected, action='start')
    chosen = call(tmp_path, restarted, action='choose_method', mode='template')
    assert chosen['next_action'] == 'export_checklist'


def test_one_upload_with_conflicting_final_sheet_names_is_retained(tmp_path):
    book = Workbook()
    book.active.title = '同一清单'
    book.create_sheet('同一清单_V001')
    for sheet in book:
        sheet.append(['项目', '值'])
        sheet.append(['实际配置', 0])
    path = tmp_path / '同文件双页.xlsx'
    book.save(path)
    imported = qa_imports.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    bindings = [dict(attachment_id=item['attachment_id'], question_ids=[answer()['question_id']],
        action='new_sheet' if item['sheet'] == '同一清单' else 'replace') for item in imported['attachments']]
    entry = dict(import_id=imported['import_id'], attachment_bindings=bindings)
    with pytest.raises(ValueError, match='多个替换'):
        qa_imports.prepare_confirmation(tmp_path, entry['import_id'], bindings,
            scope='当前项目', scope_id=None, answers=[answer()])
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[entry])
    assert state['next_action'] == 'clarify_attachments'
    assert state['uploads'] == [entry]
    assert len(state['uploads'][0]['attachment_bindings']) == 2
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []


def test_mid_save_preserves_current_round_progress_for_partial_answers(tmp_path):
    items = [{**answer(index), 'research_complete': False, 'pending': ['业务范围待补']} for index in (0, 1)]
    state = call(tmp_path, begin(tmp_path), action='save', answers=items)
    assert state['next_question']['question_id'] == answer(2)['question_id']
    card = call(tmp_path, state, action='prepare_confirmation')
    result = save(tmp_path, card)
    assert result['partial_count'] == 2
    remaining = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert remaining['answers'] == []
    assert remaining['next_question']['question_id'] == answer(2)['question_id']
    resumed = call(tmp_path, remaining, action='start')
    resumed = call(tmp_path, resumed, action='choose_method', mode='interactive')
    assert resumed['next_question']['question_id'] == answer()['question_id']


def test_ending_conflict_preserves_intent_through_resume_and_clarification(tmp_path):
    first = upload(tmp_path, '结束冲突', value=0)
    second = upload(tmp_path, '结束冲突', value=False)
    state = call(tmp_path, begin(tmp_path), action='save', answers=[answer()], uploads=[first, second])
    ending = call(tmp_path, state, action='prepare_confirmation', phase='ending')
    assert ending['phase'] == 'ending' and ending['next_action'] == 'clarify_attachments'
    assert ending['card'] == '' and ending['confirmation_digest'] is None
    restored = call(tmp_path, action='read', draft_id=state['draft_id'])
    assert restored['phase'] == 'ending' and restored['confirmation_requested'] is True
    resumed = call(tmp_path, restored, action='start')
    assert resumed['next_action'] == 'choose_method' and resumed['phase'] == 'ending'
    selected = call(tmp_path, resumed, action='choose_method', mode='interactive')
    assert selected['next_action'] == 'clarify_attachments' and selected['phase'] == 'ending'
    resolved = call(tmp_path, selected, action='save', remove_import_ids=[second['import_id']])
    assert resolved['phase'] == 'ending' and resolved['next_action'] == 'confirm_batch'
    assert resolved['card'].endswith('确认保存并结束；修改内容；放弃未保存内容并结束')
    result = save(tmp_path, resolved)
    assert result['version_number'] == 1
    assert call(tmp_path, action='read', draft_id=state['draft_id'])['phase'] == 'closed'
