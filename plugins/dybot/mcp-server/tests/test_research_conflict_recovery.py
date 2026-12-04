"""答案差异恢复必须保留材料、逐题确认，并原子发布新版本。"""
import json
from pathlib import Path

import pytest
import server
from openpyxl import load_workbook
from dybot.superpowers.engine import qa_store as qa, qa_workbook
from dybot.superpowers.engine.qa_templates import load_template


def call(root, tool, **args):
    result, error = server.execute_engine_tool(tool, dict(trace_id='conflict-test', module='expense', **args), root)
    assert error is None, error
    return result


def rehash(saved, *, baseline=False):
    directory = Path(saved['path']).parent
    manifest = qa._open_envelope(directory / 'manifest.json')
    for name in manifest['hashes']:
        manifest['hashes'][name] = qa._file_digest(directory / name)
    if baseline:
        book = load_workbook(saved['path'])
        manifest['baseline'] = qa_workbook.describe(book)
        book.close()
    qa.atomic_write(directory / 'manifest.json', qa._json(qa._envelope(manifest)))
    qa.atomic_write(directory.parent.parent / 'current.json', qa._json(dict(
        answer_version=saved['answer_version'], manifest_sha256=qa._file_digest(directory / 'manifest.json'))))


@pytest.fixture
def conflict(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template('expense')
    q = template['questions'][0]
    saved = qa.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=template['revision'],
        answers=[dict(question_id=q['question_id'], answer='记忆回答', research_complete=False, expected_revision=None)],
        batch_id='初次确认', confirmed=True)
    draft = call(tmp_path, 'dy_research_draft', action='start')
    draft = call(tmp_path, 'dy_research_draft', action='choose_method',
        draft_id=draft['draft_id'], expected_revision=draft['draft_revision'], mode='interactive')
    draft = call(tmp_path, 'dy_research_draft', action='save',
        draft_id=draft['draft_id'], expected_revision=draft['draft_revision'], answers=[dict(
        question_id=q['question_id'], answer='草稿回答', research_complete=False,
        expected_revision=saved['records'][0]['revision'])])
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(q['row'], qa_workbook.answer_column(template), '答卷回答')
    book.save(saved['path'])
    book.close()
    memory_path = Path(saved['path']).with_name('memory.json')
    memory = json.loads(memory_path.read_text())
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    memory_path.write_text(qa._json(memory))
    rehash(saved)
    return saved, draft, q


def prepare(root, saved, q, **changes):
    return call(root, 'dy_research_recovery_prepare', scope_id=saved['scope_id'],
        answers=[dict(question_id=q['question_id'], answer='用户合并回答', research_complete=False) | changes])


def publish(root, card, **changes):
    return call(root, 'dy_research_recovery_save', recovery_id=card['recovery_id'],
        confirmation_digest=card['confirmation_digest'], confirmed=True, **changes)


def test_conflict_exposes_candidates_and_progress_without_formal_answers(tmp_path, conflict):
    saved, draft, q = conflict
    state = call(tmp_path, 'dy_module_memory_read')
    assert state['recovery_status'] == 'required'
    assert state['records'] == [] and state['answered'] == 0
    row = state['answer_conflicts'][0]
    assert row['question_id'] == q['question_id']
    assert row['memory_answer'] == '记忆回答' and row['workbook_answer'] == '答卷回答'
    assert row['draft_candidates'][0]['answer'] == '草稿回答'
    progress = call(tmp_path, 'dy_research_progress', intent='progress')
    assert progress['next_action'] == 'resolve_answer_conflicts'
    assert '需处理冲突' in progress['progress_summary']
    assert call(tmp_path, 'dy_research_draft', action='read', draft_id=draft['draft_id'])['answers'] == draft['answers']


def test_session_initialize_keeps_conflict_status_without_injecting_candidate_answers(tmp_path, conflict):
    saved, draft, q = conflict
    context, error = server.execute_engine_tool('dy_session_initialize',
        dict(trace_id='conflict-test', source='resume'), tmp_path)
    assert error is None
    payload = context.split('最新模板 QA 概要（不注入答案正文）：', 1)[1].split('\n', 1)[0]
    summaries = {item['module']: item for item in json.loads(payload)}
    summary = summaries['expense']
    assert summary['recovery_status'] == 'required'
    assert summary['next_action'] == 'resolve_answer_conflicts'
    assert summary['answer_version'] == saved['answer_version']
    assert 'dy_module_memory_read' in context
    assert all(value not in context for value in ('记忆回答', '答卷回答', '草稿回答'))


def test_confirmed_recovery_publishes_consistent_new_version_and_is_idempotent(tmp_path, conflict):
    saved, draft, q = conflict
    old_bytes = Path(saved['path']).read_bytes()
    card = prepare(tmp_path, saved, q)
    assert '用户合并回答' in card['card'] and '记忆回答' in card['card'] and '答卷回答' in card['card']
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == saved['answer_version']
    result = publish(tmp_path, card)
    assert result['answer_version'] != saved['answer_version']
    assert result['version_number'] == 2 and result['records'][0]['answer'] == '用户合并回答'
    assert result['recovery_status'] == 'none'
    book = load_workbook(result['path'])
    assert book.worksheets[0].cell(q['row'], 10).value == '用户合并回答'
    assert book.worksheets[0].cell(q['row'], 9).value == '部分完成'
    assert result['records'][0]['completion'] == card['completion'][0]
    book.close()
    assert Path(saved['path']).read_bytes() == old_bytes
    assert publish(tmp_path, card)['answer_version'] == result['answer_version']
    assert call(tmp_path, 'dy_research_draft', action='read', draft_id=draft['draft_id'])['answers'] == draft['answers']


def test_recovery_requires_complete_selection_confirmation_and_valid_digest(tmp_path, conflict):
    saved, _, q = conflict
    with pytest.raises(AssertionError):
        call(tmp_path, 'dy_research_recovery_prepare', scope_id=saved['scope_id'], answers=[])
    card = prepare(tmp_path, saved, q)
    for changes in [dict(confirmed=False), dict(confirmation_digest='0' * 64)]:
        args = dict(recovery_id=card['recovery_id'], confirmation_digest=card['confirmation_digest'], confirmed=True)
        args.update(changes)
        _, error = server.execute_engine_tool('dy_research_recovery_save', dict(trace_id='conflict-test', module='expense', **args), tmp_path)
        assert error is not None
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == saved['answer_version']


def test_recovery_failure_retains_pointer_drafts_and_card(tmp_path, conflict, monkeypatch):
    saved, draft, q = conflict
    card = prepare(tmp_path, saved, q)
    pointer = Path(saved['path']).parent.parent.parent / 'current.json'
    before = pointer.read_bytes()
    original = qa.atomic_write
    def fail(path, content):
        if path.name == 'current.json':
            raise OSError('发布失败')
        return original(path, content)
    with monkeypatch.context() as patch:
        patch.setattr(qa, 'atomic_write', fail)
        _, error = server.execute_engine_tool('dy_research_recovery_save', dict(trace_id='conflict-test', module='expense',
            recovery_id=card['recovery_id'], confirmation_digest=card['confirmation_digest'], confirmed=True), tmp_path)
        assert error is not None
    assert pointer.read_bytes() == before
    assert call(tmp_path, 'dy_research_draft', action='read', draft_id=draft['draft_id'])['answers'] == draft['answers']
    assert publish(tmp_path, card)['version_number'] == 2


def test_pending_draft_remains_readable_when_formal_version_has_conflict(tmp_path, conflict):
    from dybot.superpowers.engine import qa_drafts
    _, draft, _ = conflict
    path = qa_drafts._file(tmp_path, 'expense', draft['draft_id'])
    state = qa_drafts._load(tmp_path, 'expense', draft['draft_id'])
    state['submissions']['a' * 64] = dict(settled=False, payload_hash='b' * 64)
    qa_drafts._write(path, state)
    result = call(tmp_path, 'dy_research_draft', action='read', draft_id=draft['draft_id'])
    assert result['answers'] == draft['answers']
    assert qa_drafts._load(tmp_path, 'expense', draft['draft_id'])['submissions']['a' * 64]['settled'] is False


def test_recovery_rejects_changed_conflict_since_card(tmp_path, conflict):
    saved, _, q = conflict
    card = prepare(tmp_path, saved, q)
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(q['row'], 10, '后来变化的答卷')
    book.save(saved['path'])
    book.close()
    path = Path(saved['path']).with_name('memory.json')
    memory = qa._read_json(path)
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    path.write_text(qa._json(memory))
    rehash(saved, baseline=True)
    _, error = server.execute_engine_tool('dy_research_recovery_save', dict(trace_id='conflict-test', module='expense',
        recovery_id=card['recovery_id'], confirmation_digest=card['confirmation_digest'], confirmed=True), tmp_path)
    assert error is not None and '变化' in error['message']
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == saved['answer_version']


def test_selecting_memory_answer_still_publishes_repaired_workbook(tmp_path, conflict):
    saved, _, q = conflict
    card = prepare(tmp_path, saved, q, answer='记忆回答')
    result = publish(tmp_path, card)
    assert result['version_number'] == 2 and result['records'][0]['answer'] == '记忆回答'
    assert result['recovery_status'] == 'none'


@pytest.mark.parametrize('damage', ['hash', 'structure', 'metadata', 'attachment'])
def test_other_corruption_is_not_recoverable(tmp_path, conflict, damage):
    saved, _, _ = conflict
    directory = Path(saved['path']).parent
    if damage == 'attachment':
        snapshot = json.loads((directory / 'attachment-snapshot.json').read_text())
        snapshot['sheet_order'] = []
        (directory / 'attachment-snapshot.json').write_text(json.dumps(snapshot))
    else:
        book = load_workbook(saved['path'])
        if damage in ('hash', 'structure'):
            book.worksheets[0]['A1'] = '结构损坏'
        else:
            book[qa_workbook.META_SHEET]['A1'] = '{}'
        book.save(saved['path'])
        book.close()
    if damage != 'hash':
        rehash(saved, baseline=True)
    with pytest.raises(ValueError):
        qa.read_qa(tmp_path, 'expense')


def test_excel_error_cell_is_not_a_recoverable_answer(tmp_path, conflict):
    saved, _, q = conflict
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(q['row'], 10, '#REF!')
    book.save(saved['path'])
    book.close()
    path = Path(saved['path']).with_name('memory.json')
    memory = qa._read_json(path)
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    path.write_text(qa._json(memory))
    rehash(saved, baseline=True)
    with pytest.raises(ValueError):
        qa.read_qa(tmp_path, 'expense')


def test_recovery_retry_returns_its_published_version_after_later_updates(tmp_path, conflict):
    saved, _, q = conflict
    card = prepare(tmp_path, saved, q)
    recovered = publish(tmp_path, card)
    later = qa.commit_qa(tmp_path, 'expense', scope=recovered['scope'], scope_id=recovered['scope_id'],
        template_revision=recovered['template_revision'], answers=[dict(question_id=q['question_id'],
            answer='后续正常修改', research_complete=False, expected_revision=recovered['records'][0]['revision'])],
        batch_id='恢复后正常修改', confirmed=True)
    retry = publish(tmp_path, card)
    assert retry['idempotent'] is True
    assert retry['answer_version'] == recovered['answer_version']
    assert retry['records'][0]['answer'] == '用户合并回答'
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == later['answer_version']


def test_recovery_preserves_uploaded_sheet_and_rejects_attachment_tampering(tmp_path, monkeypatch):
    from test_qa_uploaded_versions import import_case
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    saved = qa.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    q = load_template('expense')['questions'][0]
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(q['row'], 10, '有冲突的文字')
    book.save(saved['path'])
    book.close()
    path = Path(saved['path']).with_name('memory.json')
    memory = qa._read_json(path)
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    path.write_text(qa._json(memory))
    rehash(saved, baseline=True)
    card = prepare(tmp_path, saved, q)
    result = publish(tmp_path, card)
    book = load_workbook(result['path'])
    assert book['自定义附件']['A2'].value == '用户上传内容'
    assert book['自定义附件']['A2'].hyperlink.target == 'https://example.org/app'
    book.worksheets[0].cell(q['row'], 10, '再次冲突')
    book['自定义附件']['A2'] = '附件被改'
    book.save(result['path'])
    book.close()
    path = Path(result['path']).with_name('memory.json')
    memory = qa._read_json(path)
    memory['workbook_sha256'] = qa._file_digest(Path(result['path']))
    path.write_text(qa._json(memory))
    rehash(result, baseline=True)
    with pytest.raises(ValueError):
        qa.read_qa(tmp_path, 'expense')


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_legacy_snapshot_is_rejected_instead_of_recovered(tmp_path, monkeypatch, module):
    from legacy_qa_helpers import install_legacy_snapshot
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template(module)
    q = template['questions'][0]
    with pytest.raises(ValueError, match='旧|新版|模板'):
        install_legacy_snapshot(tmp_path, [dict(question_id=q['question_id'], answer='历史记忆',
            research_complete=False, expected_revision=None)], module=module)
    with pytest.raises(ValueError, match='旧|新版|模板'):
        qa.read_qa(tmp_path, module)


def test_multiple_conflicts_require_every_selection_and_preserve_other_answers(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template('expense')
    questions = template['questions'][:3]
    saved = qa.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=template['revision'],
        answers=[dict(question_id=q['question_id'], answer=f'原回答{index}',
                      research_complete=False, expected_revision=None) for index, q in enumerate(questions)],
        batch_id='多题初次', confirmed=True)
    book = load_workbook(saved['path'])
    for q in questions[:2]:
        book.worksheets[0].cell(q['row'], 10, '答卷有不同内容')
    book.save(saved['path'])
    book.close()
    path = Path(saved['path']).with_name('memory.json')
    memory = qa._read_json(path)
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    path.write_text(qa._json(memory))
    rehash(saved, baseline=True)
    from dybot.superpowers.engine import qa_recovery
    selections = [dict(question_id=q['question_id'], answer=f'选择{index}', research_complete=False)
                  for index, q in enumerate(questions[:2])]
    with pytest.raises(ValueError, match='全部冲突'):
        qa_recovery.prepare(tmp_path, 'expense', scope_id=saved['scope_id'], answers=selections[:1])
    card = qa_recovery.prepare(tmp_path, 'expense', scope_id=saved['scope_id'], answers=selections)
    result = publish(tmp_path, card)
    assert [r['answer'] for r in result['records']] == ['选择0', '选择1', '原回答2']
    assert result['records'][2] == saved['records'][2]
    assert result['confirmed_count'] == 3


def test_conflict_cannot_hide_non_answer_corruption_in_registered_baseline(tmp_path):
    template = load_template('expense')
    q = template['questions'][0]
    saved = qa.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=template['revision'],
        answers=[dict(question_id=q['question_id'], answer='原记忆', research_complete=False,
                      expected_revision=None)], batch_id='正常版本', confirmed=True)
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(q['row'], 10, '冲突答案')
    book.save(saved['path'])
    book.close()
    rehash(saved)
    directory = Path(saved['path']).parent
    manifest = qa._open_envelope(directory / 'manifest.json')
    manifest['baseline'][0]['rows'][0][0] = '登记结构损坏'
    qa.atomic_write(directory / 'manifest.json', qa._json(qa._envelope(manifest)))
    qa.atomic_write(directory.parent.parent / 'current.json', qa._json(dict(
        answer_version=saved['answer_version'], manifest_sha256=qa._file_digest(directory / 'manifest.json'))))
    with pytest.raises(ValueError):
        qa.read_qa(tmp_path, 'expense')


def test_recovery_rejects_changed_completion_assessment(tmp_path, conflict, monkeypatch):
    saved, _, q = conflict
    card = prepare(tmp_path, saved, q)
    original = qa._evaluate_candidates
    def changed(*args, **kwargs):
        projected = original(*args, **kwargs)
        projected[q['question_id']]['completion']['gaps'].append('新发现业务缺口')
        return projected
    monkeypatch.setattr(qa, '_evaluate_candidates', changed)
    _, error = server.execute_engine_tool('dy_research_recovery_save', dict(trace_id='completion-changed', module='expense',
        recovery_id=card['recovery_id'], confirmation_digest=card['confirmation_digest'], confirmed=True), tmp_path)
    assert error and '完成判定' in error['message']
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == saved['answer_version']


def test_recovery_digest_binds_preview_completion(tmp_path, conflict):
    from dybot.superpowers.engine import qa_recovery
    saved, _, q = conflict
    card = prepare(tmp_path, saved, q)
    path = qa_recovery._file(tmp_path, 'expense', card['recovery_id'])
    altered = qa._open_envelope(path)
    altered['completion'][0]['complete'] = not altered['completion'][0]['complete']
    qa.atomic_write(path, qa._json(qa._envelope(altered)))
    _, error = server.execute_engine_tool('dy_research_recovery_save', dict(trace_id='completion-digest', module='expense',
        recovery_id=card['recovery_id'], confirmation_digest=card['confirmation_digest'], confirmed=True), tmp_path)
    assert error and '摘要' in error['message']
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == saved['answer_version']


@pytest.mark.parametrize('complete_list', [False, True])
def test_recovery_uses_actual_uploaded_required_fields_for_preview_and_save(tmp_path, monkeypatch, complete_list):
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_imports
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template('expense')
    question = next(q for q in template['questions'] if q['question_id'] == 'DY-EXP-03-1')
    attachment = next(a for a in template['attachments'] if a['name'] == question['attachment_names'][0])
    source = tmp_path / '角色配置.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = attachment['name']
    sheet.append(attachment['headers'])
    values = [None if header == '返回调研清单' else '本期正式配置' for header in attachment['headers']]
    if not complete_list:
        required = next(index for index, header in enumerate(attachment['headers']) if '*' in header or '＊' in header)
        values[required] = None
    sheet.append(values)
    book.save(source)
    book.close()
    imported = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    answers = [dict(question_id=question['question_id'], answer='本期角色菜单和分配用户按已核对清单设置',
                    research_complete=True, expected_revision=None)]
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[question['question_id']], action='replace')]
    upload_card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='当前项目', scope_id=None, answers=answers)
    saved = qa.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=template['revision'],
        answers=answers, batch_id='上传角色', confirmed=True, import_id=imported['import_id'],
        attachment_bindings=bindings, confirmation_digest=upload_card['confirmation_digest'])
    book = load_workbook(saved['path'])
    book.worksheets[0].cell(question['row'], 10, '存在冲突的角色答案')
    book.save(saved['path'])
    book.close()
    memory_path = Path(saved['path']).with_name('memory.json')
    memory = qa._read_json(memory_path)
    memory['workbook_sha256'] = qa._file_digest(Path(saved['path']))
    memory_path.write_text(qa._json(memory))
    rehash(saved, baseline=True)
    card = prepare(tmp_path, saved, question, answer=answers[0]['answer'], research_complete=True)
    assert card['completion'][0]['complete'] is complete_list
    recovered = publish(tmp_path, card)
    assert recovered['records'][0]['research_complete'] is complete_list
    assert recovered['records'][0]['completion'] == card['completion'][0]
    book = load_workbook(recovered['path'])
    assert list(book[attachment['name']].values)[1] == tuple(values)
    assert book.worksheets[0].cell(question['row'], 9).value == ('已完成' if complete_list else '部分完成')
    assert book.worksheets[0].cell(question['row'], 8).value == '必填'
    book.close()
