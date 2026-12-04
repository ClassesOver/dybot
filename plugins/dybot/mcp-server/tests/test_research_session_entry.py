"""工具入口只在明确启动时选择方式，同轮按草稿继续。"""
from pathlib import Path

import pytest
import server
from openpyxl import Workbook, load_workbook
from dybot.superpowers.engine.qa_templates import load_template


@pytest.fixture(autouse=True)
def isolated_trace(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def call(root, tool='dy_research_draft', **args):
    result, error = server.execute_engine_tool(tool, dict(trace_id='session-entry', module='expense', **args), root)
    assert error is None, error
    return result


@pytest.mark.parametrize('mode', ['interactive', 'template'])
def test_explicit_start_method_still_waits_for_selection(tmp_path, mode):
    state = call(tmp_path, action='start', mode=mode)
    assert state['mode'] is None and state['next_action'] == 'choose_method'
    assert state['method_prompt'] == '请选择调研方式：\n1. 模板填答\n2. 逐题问答'
    assert not state.get('next_question') and not state.get('card')
    assert not list(tmp_path.rglob('*.xlsx'))


@pytest.mark.parametrize('mode,action', [('interactive', 'ask_next'), ('template', 'export_checklist')])
def test_selected_session_progress_does_not_repeat_method_choice(tmp_path, mode, action):
    start = call(tmp_path, action='start')
    chosen = call(tmp_path, action='choose_method', draft_id=start['draft_id'],
                  expected_revision=start['draft_revision'], mode=mode)
    assert chosen['next_action'] == action
    path = next((tmp_path / '.dy_superpowers/research-drafts/expense').glob('*.json'))
    before = path.read_bytes()
    progress = call(tmp_path, 'dy_research_progress', intent='research', draft_id=start['draft_id'])
    assert progress['next_action'] == action
    assert path.read_bytes() == before
    restarted = call(tmp_path, action='start', draft_id=start['draft_id'],
                     expected_revision=chosen['draft_revision'], mode=mode)
    assert restarted['next_action'] == 'choose_method' and restarted['mode'] is None


@pytest.mark.parametrize('intent,action', [('progress', 'report_progress'), ('export', 'export_checklist'),
                                         ('import', 'confirm_source'), ('confirm', 'save_confirmed')])
def test_other_intents_do_not_start_or_resume_a_session(tmp_path, intent, action):
    start = call(tmp_path, action='start')
    result = call(tmp_path, 'dy_research_progress', intent=intent, draft_id=start['draft_id'])
    assert result['next_action'] == action
    state = call(tmp_path, action='read', draft_id=start['draft_id'])
    assert state['draft_revision'] == start['draft_revision'] and state['mode'] is None


def test_skill_declares_fixed_entry_and_batch_collection_contract():
    text = (Path(__file__).parents[2] / 'skills/module-research/SKILL.md').read_text()
    assert '请选择调研方式：\n1. 模板填答\n2. 逐题问答' in text
    assert 'action=start' in text and 'action=choose_method' in text
    assert 'action=prepare_confirmation' in text
    assert '确认保存并继续；修改内容；继续问答' in text
    assert '关联附件数据条数：' in text and '实际数据条数，不含示例' in text
    assert '当前题确认完成、保存并回读后才提出下一题' not in text
    assert '低于70%建议模板填答' not in text
    assert '总账调研清单_20261106_001.xlsx' in text


def test_mcp_collects_multiple_uploads_and_commits_one_confirmed_batch(tmp_path):
    state = call(tmp_path, action='start')
    state = call(tmp_path, action='choose_method', draft_id=state['draft_id'],
                 expected_revision=state['draft_revision'], mode='interactive')
    questions = load_template('expense')['questions'][:2]
    for index, question in enumerate(questions):
        path = tmp_path / f'测试清单{index}.xlsx'
        book = Workbook()
        book.active.title = f'测试清单{index}'
        book.active.append(['配置项', '启用'])
        book.active.append(['测试配置', index == 0])
        book.save(path)
        book.close()
        imported = call(tmp_path, 'dy_research_answers_import', path=str(path), mode='attachment_only')
        state = call(tmp_path, action='save', draft_id=state['draft_id'],
                     expected_revision=state['draft_revision'],
                     answers=[dict(question_id=question['question_id'], answer=f'第{index + 1}题测试回答',
                                   research_complete=False, expected_revision=None)],
                     uploads=[dict(import_id=imported['import_id'], attachment_bindings=[dict(
                         attachment_id=imported['attachments'][0]['attachment_id'],
                         question_ids=[question['question_id']], action='new_sheet')])])
        assert state['card'] == ''
    assert call(tmp_path, 'dy_research_progress', intent='progress')['confirmed_count'] == 0
    card = call(tmp_path, action='prepare_confirmation', phase='ending', draft_id=state['draft_id'],
                expected_revision=state['draft_revision'])
    assert card['card'].count('请选择：') == 1 and len(card['attachment_preview']) == 2
    saved = call(tmp_path, 'dy_research_answers_save', draft_id=card['draft_id'],
                 draft_revision=card['draft_revision'], confirmation_digest=card['confirmation_digest'],
                 question_ids=card['question_ids'], batch_id='两题两文件一次确认', confirmed=True)
    assert saved['version_number'] == 1 and saved['confirmed_count'] == 2
    assert len(saved['attachment_bindings']) == 2
    workbook = load_workbook(saved['path'])
    try:
        for index, binding in enumerate(saved['attachment_bindings']):
            assert workbook[binding['sheet']].cell(2, 2).value is (index == 0)
    finally:
        workbook.close()
    closed = call(tmp_path, action='read', draft_id=card['draft_id'])
    assert closed['phase'] == 'closed' and closed['uploads'] == []
