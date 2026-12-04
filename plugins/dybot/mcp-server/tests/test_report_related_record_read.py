"""关联记录按ID读取时保留真实编码，不放宽主清单分页与证据校验。"""
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import report_appendices as api
from dybot.superpowers.engine.trace import TraceStore
from test_report_appendices import build
from test_report_appendices_gaps import collected, page_preflight


@pytest.fixture(autouse=True)
def isolated_trace(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def record_read(root, report, state, rows, *, requested_count=1, digest=None):
    q = next(q for q in state['questions'] if q['attachment_names'])
    answer = next(a for a in state['records'] if a['question_id'] == q['question_id'])
    store = TraceStore(root)
    store.append('related-read', dict(event='odoo.read', status='ok', tool='dy_odoo_record_read',
        operation='record_read', model='account.account', span_id='linked-account',
        trace_context=dict(report['basis'], question_id=q['question_id'], answer_revision=answer['revision']),
        requested_count=requested_count, result_count=len(rows), count=len(rows),
        rows_sha256=digest or api.rows_digest(rows)))
    store.append('related-read', dict(event='tool.end', status='ok', tool='dy_odoo_record_read',
        span_id='linked-account'))
    for record in report['records']:
        record['verified_at'] = datetime.now(timezone.utc).isoformat()
    return dict(rows=rows, evidence_ref=dict(trace_id='related-read', span_id='linked-account',
                                            model='account.account'))


@pytest.mark.parametrize('fault', [None, 'missing_row', 'digest', 'duplicate_id', 'main_query'])
def test_related_record_read_requires_complete_authentic_linked_rows(tmp_path, monkeypatch, fault):
    report, state, _, attachment, page = collected(tmp_path, monkeypatch,
        [dict(id=1, name='保留主记录', account_id=[9, '显示名称'])])
    entry = report['configuration_attachments'][0]
    column = list(entry['field_mapping'])[1]
    entry['field_mapping'][column] = dict(query='accounts', relation_field='account_id', target_field='code')
    rows = [dict(id=9, code='100201')]
    if fault == 'duplicate_id':
        rows *= 2
    part = record_read(tmp_path, report, state, rows,
        requested_count=2 if fault in {'missing_row', 'duplicate_id'} else 1,
        digest='0' * 64 if fault == 'digest' else None)
    entry['related_queries'] = {'accounts': dict(pages=[part])}
    if fault == 'main_query':
        entry['pages'] = [part]
    preflight = page_preflight(tmp_path, report, state, entry)
    if fault:
        assert preflight['status'] == 'blocked'
        assert preflight['exportable_row_count'] == 0
        return
    assert preflight['exportable_row_count'] == 1
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        columns = {c['key']: c['column'] for c in page['columns']}
        assert book[attachment['name']].cell(page['header_row'] + 1, columns[column]).value == '100201'
    finally:
        book.close()
