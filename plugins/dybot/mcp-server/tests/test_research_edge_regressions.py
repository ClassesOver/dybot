"""确认状态、历史批次、跨范围附件及发布中断的回归。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import server
from openpyxl import load_workbook

from dybot.superpowers.engine import qa_store as qa
from dybot.superpowers.engine import qa_workbook
from dybot.superpowers.engine.qa_templates import load_template
from test_numbered_template_answers import answer, save
from test_research_drafts import call, candidate, submit
from test_research_conflict_recovery import rehash
from template_qa_helpers import save_answers


@pytest.mark.parametrize('entry', ['ordinary', 'unchanged', 'draft', 'draft_discard', 'empty'])
def test_replay_uses_receipt_version_after_later_publication(tmp_path, monkeypatch, entry):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    qid = load_template('expense')['questions'][0]['question_id']
    first_request = [answer(qid, '首版答案')]
    if entry.startswith('draft'):
        draft = call(tmp_path, action='save', answers=[candidate()])
        first = submit(tmp_path, draft, batch='原批次')
        if entry == 'draft_discard':
            latest = call(tmp_path, action='read', draft_id=draft['draft_id'])
            call(tmp_path, action='discard', draft_id=draft['draft_id'], expected_revision=latest['draft_revision'])
    elif entry == 'empty':
        first_request = []
        first = save(tmp_path, 'expense', first_request, '原批次')
    else:
        first = save(tmp_path, 'expense', first_request, '原批次')
        if entry == 'unchanged':
            first_request = [answer(qid, '首版答案', first['records'][0]['revision'])]
            save(tmp_path, 'expense', first_request, '相同内容批次')
    second = qa.commit_qa(tmp_path, 'expense', scope=first['scope'] or '甲院/本期',
        template_revision=first['template_revision'], confirmed=True, batch_id='后续批次',
        answers=[answer(qid, '后续版本答案', first['records'][0]['revision'] if first['records'] else None)])
    if entry.startswith('draft'):
        replay = submit(tmp_path, draft, batch='原批次')
    else:
        replay = save(tmp_path, 'expense', first_request, '相同内容批次' if entry == 'unchanged' else '原批次')
    assert replay['idempotent'] and not replay['stored']
    for field in ('answer_version', 'version_number', 'version_label', 'version_created_at', 'records'):
        assert replay[field] == first[field]
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == second['answer_version']


@pytest.mark.parametrize('changed_candidate', [False, True])
def test_partial_card_saves_partial_and_invalidates_changed_confirmation(tmp_path, monkeypatch, changed_candidate):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    state = call(tmp_path, action='save', answers=[{**candidate(), 'research_complete': True}])
    if changed_candidate:
        path = next((tmp_path / '.dy_superpowers/research-drafts').rglob(state['draft_id'] + '.json'))
        old = qa._open_envelope(path)
        old['answers'][0]['pending'] = ['新增待确认业务缺口']
        path.write_text(qa._json(qa._envelope(old)), encoding='utf-8')
        prior_revision = old['draft_revision']
        prior_card = state
        state = call(tmp_path, action='read', draft_id=state['draft_id'], recovered=True)
        assert state['draft_revision'] != prior_revision
        _, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='old-card', module='expense',
            draft_id=prior_card['draft_id'], draft_revision=prior_card['draft_revision'],
            confirmation_digest=prior_card['confirmation_digest'], question_ids=prior_card['question_ids'],
            batch_id='旧确认', confirmed=True), tmp_path)
        assert error and '修订冲突' in error['message']
    assert '完成情况：部分完成' in state['card']
    assert state['answers'][0]['research_complete'] is False
    saved = submit(tmp_path, state)
    assert saved['records'][0]['research_complete'] is False
    assert saved['partial_count'] == 1 and saved['answered'] == 0


@pytest.mark.parametrize('pending', [
    '报销材料保留年限尚未确定', '附件是否必须纸质归档尚未确定', '01_应用安装：清单审批流程待确认',
])
def test_business_gaps_keep_their_meaning(tmp_path, monkeypatch, pending):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    state = call(tmp_path, action='save', answers=[{**candidate(), 'pending': [pending],
        'research_complete': True, 'completion_basis': ''}])
    assert '待补内容：' + pending in state['card']


@pytest.mark.parametrize('pending', ['相关材料待提供', '缺少附件', '01_应用安装：附件待上传'])
def test_missing_materials_use_generic_summary(tmp_path, monkeypatch, pending):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    state = call(tmp_path, action='save', answers=[{**candidate(), 'pending': [pending],
        'research_complete': True, 'completion_basis': ''}])
    assert '待补内容：相关材料待提供' in state['card'].splitlines()


@pytest.mark.parametrize('conflicting', [False, True])
def test_multiple_scopes_report_attachment_drift_without_merging_answers(tmp_path, monkeypatch, conflicting):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    first = save_answers(tmp_path, scope='甲院', answer='甲院私有答案')
    save_answers(tmp_path, scope='乙院', answer='乙院私有答案')
    if conflicting:
        template = load_template('expense')
        book = load_workbook(first['path'])
        book.worksheets[0].cell(template['questions'][0]['row'], qa_workbook.answer_column(template), '答卷冲突回答')
        book.save(first['path'])
        book.close()
        memory_path = Path(first['path']).with_name('memory.json')
        memory = json.loads(memory_path.read_text())
        memory['workbook_sha256'] = qa._file_digest(Path(first['path']))
        memory_path.write_text(qa._json(memory))
        rehash(first)
    (tmp_path / 'evidence.txt').unlink()
    state = qa.read_qa(tmp_path, 'expense')
    assert state['attachment_integrity'] is False and state['records'] == []
    assert state['recovery_status'] == ('required' if conflicting else 'none')
    assert all(scope['attachment_integrity'] is False for scope in state['scopes'])
    assert {change['scope_id'] for change in state['attachment_changes']} == {s['scope_id'] for s in state['scopes']}
    assert qa.read_qa(tmp_path, 'expense', first['scope_id'])['attachment_integrity'] is False
    context, error = server.execute_engine_tool('dy_session_initialize', dict(trace_id='scope-drift', source='resume'), tmp_path)
    assert error is None and '甲院私有答案' not in context and '乙院私有答案' not in context
    summaries = json.loads(context.split('最新模板 QA 概要（不注入答案正文）：', 1)[1].splitlines()[0])
    assert next(item for item in summaries if item['module'] == 'expense')['attachment_integrity'] is False


@pytest.mark.parametrize('published_first', [False, True])
def test_process_exit_before_pointer_does_not_consume_number(tmp_path, published_first):
    qid = load_template('expense')['questions'][0]['question_id']
    first = save(tmp_path, 'expense', [answer(qid, '原答案')], '首版') if published_first else None
    request = [answer(qid, '新答案', first['records'][0]['revision'] if first else None)]
    code = '''
import json, os, sys
from pathlib import Path
from dybot.superpowers.engine import qa_store as qa
from dybot.superpowers.engine.qa_templates import load_template
original = qa.atomic_write
def crash(path, *args, **kwargs):
    if path.name == 'current.json':
        os._exit(73)
    return original(path, *args, **kwargs)
qa.atomic_write = crash
qa.commit_qa(Path(sys.argv[1]), 'expense', scope='甲院/本期', template_revision=load_template('expense')['revision'],
    answers=json.loads(sys.argv[2]), batch_id='中断批次', confirmed=True)
'''
    src = str(Path(__file__).parents[1] / 'src')
    result = subprocess.run([sys.executable, '-c', code, str(tmp_path), json.dumps(request)],
        env={**os.environ, 'PYTHONPATH': src}, capture_output=True, text=True, timeout=45)
    assert result.returncode == 73, result.stderr
    assert qa.read_qa(tmp_path, 'expense')['answer_version'] == (first['answer_version'] if first else None)
    retried = save(tmp_path, 'expense', request, '中断批次')
    assert retried['version_number'] == (2 if first else 1)


def test_numbering_uses_published_pointers_across_template_revisions(tmp_path, monkeypatch):
    template = load_template('expense')
    first = save(tmp_path, 'expense', [answer(template['questions'][0]['question_id'], '旧模板答案')], '旧模板')
    revised_template = {**template, 'revision': 'a' * 64}
    monkeypatch.setattr(qa, 'load_template', lambda module: revised_template)
    second = qa.commit_qa(tmp_path, 'expense', scope=first['scope'], template_revision='a' * 64,
        answers=[answer(template['questions'][0]['question_id'], '新模板答案')], batch_id='新模板', confirmed=True)
    assert second['version_number'] == 2
    monkeypatch.setattr(qa, 'load_template', load_template)
    third = save(tmp_path, 'expense', [answer(template['questions'][0]['question_id'], '旧模板续答',
        first['records'][0]['revision'])], '旧模板续答')
    assert third['version_number'] == 3
