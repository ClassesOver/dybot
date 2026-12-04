"""QA 自动检索只读取当前范围、当前版本的确认依据。"""
import pytest

from dybot.superpowers.engine import knowledge
from dybot.superpowers.engine.trace import TraceStore
from template_qa_helpers import save_answers
import server


def test_qa_search_builds_context_and_reads_latest_version(tmp_path, monkeypatch):
    state = save_answers(tmp_path, answer='甲院使用移动报销')
    calls = []

    def search(query, **kwargs):
        calls.append((query, kwargs))
        return {'query': query, 'results': [], 'count': 0,
                'semantic': {'status': 'ok'}, 'lexical': {'status': 'ok'},
                'actual_retrieval_mode': 'hybrid'}

    monkeypatch.setattr(knowledge, 'search', search)
    args = dict(trace_id='qa-search', qa_module='expense', scope_id=state['scope_id'],
                question_id='DY-EXP-01-1')
    result, error = server.execute_engine_tool('dy_knowledge_search', args, tmp_path)
    assert error is None
    text = '\n'.join(q + '\n' + kw['context'] for q, kw in calls)
    assert '应用安装' in text and '甲院使用移动报销' in text
    assert '是否需要移动报销应用' in text
    assert '01_应用安装' not in text
    assert '应用安装符合清单' in text
    assert all(kw['config_path'] == '设置>应用管理' for _, kw in calls)
    assert result['qa_basis']['answer_version'] == state['answer_version']
    save_answers(tmp_path, answer='甲院不交付移动报销')
    calls.clear()
    result, error = server.execute_engine_tool('dy_knowledge_search', args, tmp_path)
    assert error is None
    assert '甲院使用移动报销' not in str(calls)
    assert '甲院不交付移动报销' in str(calls)


@pytest.mark.parametrize('change,category', [
    ('missing', 'qa_answer_missing'),
    ('drift', 'qa_attachment_changed'),
    ('scope', 'qa_basis_unavailable'),
    ('mixed', 'qa_input_conflict'),
    ('no_scope', 'qa_input_incomplete'),
])
def test_qa_search_rejects_unready_or_ambiguous_input(tmp_path, monkeypatch, change, category):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    state = save_answers(tmp_path)
    args = dict(trace_id='qa-invalid', qa_module='expense', scope_id=state['scope_id'],
                question_id='DY-EXP-01-1')
    if change == 'missing':
        args['question_id'] = 'DY-EXP-01-2'
    elif change == 'drift':
        (tmp_path / 'evidence.txt').write_text('已变化')
    elif change == 'scope':
        args['scope_id'] = 'unknown'
    elif change == 'mixed':
        args['context'] = '自行覆盖答案'
    elif change == 'no_scope':
        del args['scope_id']
    monkeypatch.setattr(knowledge, 'search', lambda *a, **k: pytest.fail('拒绝输入不应执行检索'))
    _, error = server.execute_engine_tool('dy_knowledge_search', args, tmp_path)
    assert error and error['code'] == -32602
    failure, = [event for event in TraceStore(tmp_path).read('qa-invalid') if event['event'] == 'tool.error']
    assert failure['category'] == category
    assert 'context' not in failure and 'message' not in failure and 'query' not in failure


def test_qa_search_long_answer_is_fully_windowed(tmp_path, monkeypatch):
    answer = '甲院使用移动报销。' * 200 + '末尾银企支付'
    state = save_answers(tmp_path, answer=answer)
    contexts = []

    def search(query, **kwargs):
        contexts.append(kwargs['context'])
        assert len(query) <= 1024 and len(kwargs['context']) <= 512
        return {'results': [], 'semantic': {'status': 'ok'}, 'lexical': {'status': 'ok'}}

    monkeypatch.setattr(knowledge, 'search', search)
    result, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-long',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1'), tmp_path)
    assert error is None
    assert '末尾银企支付' in ''.join(contexts)
    assert result['qa_window_count'] == len(contexts) > 1


def test_shared_question_uses_declared_basis_not_adjacent_question(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_templates import load_template
    template = load_template('general-ledger')
    qid = 'GL-2-007-1'
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_imports, qa_store
    page = next(p for p in template['attachments'] if p['name'] == '006｜科目清单')
    book = Workbook()
    sheet = book.active
    sheet.title = page['name']
    sheet.append(page['headers'])
    sheet.append(['本期财务已确认' if '*' in str(h) else None for h in page['headers']])
    upload = tmp_path / '财务科目清单.xlsx'
    book.save(upload)
    book.close()
    imported = qa_imports.import_upload(tmp_path, upload, module='general-ledger', mode='attachment_only')
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[qid], action='replace')]
    answers = [dict(question_id=qid, answer='财务科目清单', research_complete=True, expected_revision=None)]
    card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='甲院/一期', scope_id=None, answers=answers)
    state = qa_store.commit_qa(tmp_path, 'general-ledger', scope='甲院/一期',
        template_revision=template['revision'], batch_id='确认财务科目', confirmed=True,
        answers=answers, import_id=imported['import_id'], attachment_bindings=bindings,
        confirmation_digest=card['confirmation_digest'])
    assert state['records'][0]['research_complete'] is True
    calls = []

    def search(query, **kwargs):
        calls.append((query, kwargs))
        return {'results': [], 'semantic': {'status': 'ok'}, 'lexical': {'status': 'ok'}}

    monkeypatch.setattr(knowledge, 'search', search)
    result, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-shared',
        qa_module='general-ledger', scope_id=state['scope_id'], question_id=qid), tmp_path)
    assert error is None
    assert result['qa_basis']['question_ids'] == [qid]
    assert '财务科目' in str(calls) and '预算科目' not in str(calls)
    assert all(query != '/' for query, _ in calls)


def test_qa_windows_merge_late_hits_and_report_degradation(tmp_path, monkeypatch):
    state = save_answers(tmp_path, answer='费用清单。' * 300)
    calls = []

    def search(query, **kwargs):
        calls.append(kwargs)
        last = len(calls) > 1
        return {'results': [{'reference': 'zoekt:v:last' if last else 'zoekt:v:first',
                             'path': 'repo/dy_expense/late.py' if last else 'repo/dy_expense/first.py'}],
                'semantic': {'status': 'degraded' if last else 'ok', 'reason': '服务超时' if last else None},
                'lexical': {'status': 'ok'}, 'actual_retrieval_mode': 'lexical' if last else 'hybrid'}

    monkeypatch.setattr(knowledge, 'search', search)
    result, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-merge',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1',
        module='dy_expense'), tmp_path)
    assert error is None
    assert len(result['results']) == result['count'] == 2
    assert result['semantic']['status'] == 'partial'
    assert result['total_known'] is False and result['total_count'] is None
    assert all(call['module'] == 'dy_expense' for call in calls)


def test_qa_search_rejects_version_change_during_retrieval(tmp_path, monkeypatch):
    state = save_answers(tmp_path)
    changed = False

    def search(query, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            save_answers(tmp_path, answer='检索期间修订的答案')
        return {'results': [], 'semantic': {'status': 'ok'}, 'lexical': {'status': 'ok'}}

    monkeypatch.setattr(knowledge, 'search', search)
    _, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-drift',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1'), tmp_path)
    assert error and error['code'] == -32602


def test_qa_search_rejects_attachment_change_during_retrieval(tmp_path, monkeypatch):
    state = save_answers(tmp_path)

    def search(query, **kwargs):
        (tmp_path / 'evidence.txt').write_text('附件已修订')
        return {'results': []}

    monkeypatch.setattr(knowledge, 'search', search)
    _, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-file-drift',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1'), tmp_path)
    assert error and error['code'] == -32602


def test_qa_search_returns_no_answer_body(tmp_path, monkeypatch):
    state = save_answers(tmp_path, answer='使用移动报销')

    def search(query, **kwargs):
        return {'results': [], 'search_context': kwargs['context']}

    monkeypatch.setattr(knowledge, 'search', search)
    result, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-private',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1'), tmp_path)
    assert error is None
    assert 'search_context' not in result


def test_qa_search_keeps_confirmed_partial_answer_and_reports_readiness(tmp_path, monkeypatch):
    state = save_answers(tmp_path, answer='需要移动报销，岗位职责待明确', complete=False)
    contexts = []

    def search(query, **kwargs):
        contexts.append(kwargs['context'])
        return {'results': [], 'semantic': {'status': 'ok'}, 'lexical': {'status': 'ok'}}

    monkeypatch.setattr(knowledge, 'search', search)
    result, error = server.execute_engine_tool('dy_knowledge_search', dict(trace_id='qa-partial',
        qa_module='expense', scope_id=state['scope_id'], question_id='DY-EXP-01-1'), tmp_path)
    assert error is None
    assert '需要移动报销，岗位职责待明确' in ''.join(contexts)
    assert result['qa_basis']['readiness']['DY-EXP-01-1'] == 'incomplete'
    assert result['qa_basis']['answer_version'] == state['answer_version']
