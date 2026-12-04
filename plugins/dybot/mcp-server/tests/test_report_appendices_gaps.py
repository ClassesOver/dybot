"""系统现状可带范围和逐列缺口导出，真实证据门禁保持不变。"""
from copy import deepcopy
import json

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import qa_workbook, report_appendices as api, reports
from dybot.superpowers.engine.qa_templates import load_template
from test_report_appendices import build, configuration, evidence
from test_delivery_report import converter


@pytest.fixture(autouse=True)
def isolated_trace(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def collected(root, monkeypatch, rows):
    report, state, question, attachment = configuration(root, monkeypatch, rows)
    entry = report['configuration_attachments'][0]
    entry.update(collection_status='collected' if rows else 'empty', collection_reason='完整读取系统现状')
    entry['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='已核实当前项目范围', access_reason='已核实菜单模型和读取权限',
        model_reason='实际菜单对应的持久模型', relations_reason='逐列声明关联关系', domain=[],
        scope_source_refs=[dict(kind='scope', scope_id=state['scope_id'], scope=state['scope'])],
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    book = qa_workbook._load(state['path'])
    pages = api._business_pages(book, load_template('expense'))
    book.close()
    report['configuration_attachments'].extend(dict(sheet=name, collection_status='incomplete',
        collection_reason='其他页面尚未采集') for name in pages if name != entry['sheet'])
    return report, state, question, attachment, pages[entry['sheet']]


def page_preflight(root, report, state, entry):
    preflight = api.preflight_evidence(root, report, state)
    return next(page for page in preflight['pages'] if page['sheet'] == entry['sheet'])


@pytest.mark.parametrize('status', ['collected', 'scope_unresolved'])
@pytest.mark.parametrize('rows', [[{'id': 1, 'name': '实际系统配置'}], []])
def test_unresolved_scope_exports_real_rows_without_target_presence(tmp_path, monkeypatch, status, rows):
    report, state, question, attachment, page = collected(tmp_path, monkeypatch, rows)
    entry = report['configuration_attachments'][0]
    entry['collection_status'] = status if rows or status == 'scope_unresolved' else 'empty'
    entry['query_review'].update(scope_status='unresolved', scope_reason='公司适用范围尚待业务确认',
                                 scope_source_refs=[])
    before = deepcopy(report)
    preflight = page_preflight(tmp_path, report, state, entry)
    assert preflight['status'] == 'ready_with_gaps'
    assert preflight['row_count'] == preflight['exportable_row_count'] == len(rows)
    assert preflight['scope_verified'] is False
    assert '公司适用范围尚待业务确认' in str(preflight['warnings'])
    result = build(tmp_path, report)
    assert report == before
    verified = result['verified_configuration'][question['question_id']]
    assert verified['status'] == '未知'
    assert '已核实无配置' not in verified['reason']
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        sheet = book[attachment['name']]
        values = [cell.value for row in sheet.iter_rows(min_row=page['header_row'] + 1) for cell in row]
        assert ('实际系统配置' in values) is bool(rows)
        assert any(cell.comment and '公司适用范围尚待业务确认' in cell.comment.text
                   for cell in sheet[page['header_row']])
        main = book.worksheets[0]
        explanation_col = next(c.column for c in main[1] if c.value == '配置采集说明')
        assert '公司适用范围尚待业务确认' in main.cell(question['row'], explanation_col).value
    finally:
        book.close()


def test_legacy_unresolved_scope_without_query_stays_empty(tmp_path, monkeypatch):
    report, state, question, attachment, _ = collected(tmp_path, monkeypatch, [{'id': 1, 'name': '不得导出'}])
    entry = report['configuration_attachments'][0]
    entry.update(collection_status='scope_unresolved', pages=[])
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '未知'
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert not any(c.value == '不得导出' for row in book[attachment['name']] for c in row)
    book.close()
    assert page_preflight(tmp_path, report, state, entry)['exportable_row_count'] == 0


def test_empty_company_assignments_preserve_all_configuration_rows(tmp_path, monkeypatch):
    rows = [dict(id=i, name=f'费用项目{i}', company_ids=[1] if i <= 3 else [])
            for i in range(1, 14)]
    report, state, question, attachment, page = collected(tmp_path, monkeypatch, rows)
    entry = report['configuration_attachments'][0]
    # 测试辅助默认每页两条；这里保留完整主查询和结束页证据。
    entry['pages'] = [evidence(tmp_path, report, state, rows, limit=100, span='all-items')]
    entry['query_review'].update(scope_status='unresolved', scope_source_refs=[],
        scope_reason='目标公司分配及空分配记录均已读取，空分配的业务适用性待核实',
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    preflight = page_preflight(tmp_path, report, state, entry)
    assert preflight['row_count'] == preflight['exportable_row_count'] == 13
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '未知'
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        values = {c.value for row in book[attachment['name']] for c in row if isinstance(c.value, str)}
        assert {row['name'] for row in rows} <= values
    finally:
        book.close()


@pytest.mark.parametrize('gap', ['field', 'query', 'query_pages', 'mixed_batch', 'related_id', 'target_field', 'name', 'raw_ids'])
def test_mapping_gap_blanks_only_affected_column(tmp_path, monkeypatch, gap):
    report, state, _, attachment, page = collected(tmp_path, monkeypatch,
        [{'id': 1, 'name': '保留主记录', 'department_ids': [9], 'state': 'unknown'}])
    entry = report['configuration_attachments'][0]
    affected, retained = list(entry['field_mapping'])[1:3]
    if gap == 'field':
        entry['field_mapping'][affected] = 'missing_field'
    elif gap in {'query', 'query_pages', 'mixed_batch', 'related_id', 'target_field'}:
        entry['field_mapping'][affected] = dict(query='departments', relation_field='department_ids', target_field='name')
        if gap == 'query_pages':
            entry['related_queries'] = {'departments': dict(pages=[])}
        elif gap == 'mixed_batch':
            entry['related_queries'] = {'departments': dict(batches=[dict(pages=[]),
                dict(pages=[evidence(tmp_path, report, state, [{'id': 9, 'name': '关联名称'}], span='partial')])])}
        elif gap != 'query':
            related_rows = [{'id': 8, 'name': '不匹配科室'}] if gap == 'related_id' else [{'id': 9}]
            entry['related_queries'] = {'departments': dict(pages=[evidence(tmp_path, report, state,
                related_rows, span='departments')])}
    elif gap == 'name':
        entry['field_mapping'][affected] = dict(field='department_ids', display='name')
    else:
        entry['field_mapping'][affected] = 'department_ids'
    before = deepcopy(report)
    preflight = page_preflight(tmp_path, report, state, entry)
    assert preflight['status'] == 'ready_with_gaps'
    assert preflight['row_count'] == preflight['exportable_row_count'] == 1
    assert affected in str(preflight['warnings'])
    result = build(tmp_path, report)
    assert report == before
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        sheet = book[attachment['name']]
        columns = {col['key']: col['column'] for col in page['columns']}
        assert sheet.cell(page['header_row'] + 1, columns[affected]).value is None
        assert sheet.cell(page['header_row'] + 1, columns[retained]).value == '保留主记录'
        assert sheet.cell(page['header_row'], columns[affected]).comment.text
    finally:
        book.close()


def test_unlabelled_selection_preserves_all_rows_and_discloses_warning(tmp_path, monkeypatch):
    rows = [{'id': 1, 'name': '第一项', 'state': 'draft'}, {'id': 2, 'name': '第二项', 'state': 'unknown'}]
    report, state, _, attachment, page = collected(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    entry.update(collection_status='collected', pages=[evidence(tmp_path, report, state, rows, limit=3, span='two')])
    entry['query_review']['evidence_refs'] = [entry['pages'][0]['evidence_ref']]
    affected, retained = list(entry['field_mapping'])[1:3]
    entry['field_mapping'][affected] = dict(field='state', labels={'draft': '草稿'})
    verified = api.preflight_evidence(tmp_path, report, state)
    projection = next(item for item in verified['pages'] if item['sheet'] == entry['sheet'])
    assert projection['exportable_row_count'] == 2
    assert projection['status'] == 'ready_with_gaps'
    assert any(w.get('column') == affected and '中文含义待核实' in w['reason'] for w in projection['warnings'])
    assert not any(item['column'] == affected for item in verified['unmapped_columns'])
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    columns = {col['key']: col['column'] for col in page['columns']}
    sheet = book[attachment['name']]
    assert [sheet.cell(i, columns[affected]).value for i in (2, 3)] == ['草稿（draft）', 'unknown']
    assert [sheet.cell(i, columns[retained]).value for i in (2, 3)] == ['第一项', '第二项']
    assert '中文含义待核实' in sheet.cell(page['header_row'], columns[affected]).comment.text
    main = book.worksheets[0]
    assert any('中文含义待核实' in str(cell.value) for row in main for cell in row)
    book.close()


@pytest.mark.parametrize('declared_unmapped', [False, True])
def test_no_usable_columns_discloses_real_count_without_business_rows(tmp_path, monkeypatch, declared_unmapped):
    report, state, _, attachment, page = collected(tmp_path, monkeypatch, [{'id': 1, 'name': '原始行不能冒充业务行'}])
    entry = report['configuration_attachments'][0]
    if declared_unmapped:
        entry['unmapped_columns'] = {key: '业务字段尚未定位' for key in entry['field_mapping']}
        entry['field_mapping'] = {}
    else:
        entry['field_mapping'] = {key: 'missing' for key in entry['field_mapping']}
    preflight = page_preflight(tmp_path, report, state, entry)
    assert preflight['status'] == 'ready_with_gaps'
    assert preflight['row_count'] == 1
    assert preflight['exportable_row_count'] == 0
    assert '无法形成业务数据行' in str(preflight['warnings'])
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    sheet = book[attachment['name']]
    assert all(cell.value is None for row in sheet.iter_rows(min_row=page['header_row'] + 1) for cell in row)
    assert any(c.comment and '无法形成业务数据行' in c.comment.text for c in sheet[page['header_row']])
    book.close()


@pytest.mark.parametrize('related', [False, True])
@pytest.mark.parametrize('damage', ['forged', 'environment', 'pagination', 'duplicate_id'])
def test_evidence_failure_never_becomes_mapping_warning(tmp_path, monkeypatch, related, damage):
    report, state, _, attachment, page = collected(tmp_path, monkeypatch,
        [{'id': 1, 'name': '不可导出主记录', 'department_ids': [9]}])
    entry = report['configuration_attachments'][0]
    if related:
        affected = list(entry['field_mapping'])[1]
        entry['field_mapping'][affected] = dict(query='departments', relation_field='department_ids', target_field='name')
        parts = [evidence(tmp_path, report, state, [{'id': 9, 'name': '真实关联'}], span='related')]
        entry['related_queries'] = {'departments': dict(pages=parts)}
    else:
        parts = entry['pages']
    if damage == 'forged':
        parts[0]['rows'][0]['name'] = '伪造名称'
    else:
        original = report['basis']['environment']
        if damage == 'environment':
            report['basis']['environment'] = '其他环境'
        rows = [{'id': 9 if related else 1, 'name': '不可导出主记录', 'department_ids': [9]}]
        if damage == 'duplicate_id':
            rows *= 2
        parts[:] = [evidence(tmp_path, report, state, rows, span='damaged',
            limit=1 if damage == 'pagination' else 3)]
        report['basis']['environment'] = original
        if not related:
            entry['query_review']['evidence_refs'] = [parts[0]['evidence_ref']]
    preflight = page_preflight(tmp_path, report, state, entry)
    assert preflight['status'] == 'blocked'
    assert preflight['exportable_row_count'] == 0
    result = build(tmp_path, report, evidence_gaps=[dict(sheet=entry['sheet'], reason=preflight['reason'])])
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert all(cell.value is None for row in book[attachment['name']].iter_rows(min_row=page['header_row'] + 1) for cell in row)
    book.close()


@pytest.mark.parametrize('damage', ['forged', 'pagination'])
def test_empty_related_batch_cannot_hide_invalid_evidence_in_another_batch(tmp_path, monkeypatch, damage):
    report, state, _, _, _ = collected(tmp_path, monkeypatch,
        [{'id': 1, 'name': '主记录', 'department_ids': [9]}])
    entry = report['configuration_attachments'][0]
    affected = list(entry['field_mapping'])[1]
    entry['field_mapping'][affected] = dict(query='departments', relation_field='department_ids', target_field='name')
    related = evidence(tmp_path, report, state, [{'id': 9, 'name': '真实关联'}],
                       span='partial', limit=1 if damage == 'pagination' else 2)
    if damage == 'forged':
        related['rows'][0]['name'] = '伪造关联'
    entry['related_queries'] = {'departments': dict(batches=[dict(pages=[]), dict(pages=[related])])}
    result = page_preflight(tmp_path, report, state, entry)
    assert result['status'] == 'blocked' and result['exportable_row_count'] == 0
    assert '关联查询' in result['reason']


@pytest.mark.parametrize('kind', ['employee', 'role'])
def test_unresolved_scope_cannot_bypass_formal_people_list(tmp_path, monkeypatch, kind):
    report, state, question, _, page = collected(tmp_path, monkeypatch,
        [{'id': 1, 'name': '名单外人员'}])
    entry = report['configuration_attachments'][0]
    answer = next(a for a in state['records'] if a['question_id'] == question['question_id'])
    entry.update(collection_status='scope_unresolved', selection=dict(
        source_refs=[dict(kind='answer', question_id=question['question_id'], revision=answer['revision'], quote=answer['answer'])],
        items=[dict(identifier=dict(type='name', field='name', value=answer['answer']), matched_ids=[])]))
    with pytest.raises(ValueError, match='名单之外'):
        api._collected_rows(tmp_path, entry, dict(page, business_kind=kind), report, state)


def test_saved_and_reexported_delivery_preserves_preflight_gaps_and_counts(tmp_path, monkeypatch, converter):
    from template_qa_helpers import prepared_report
    from dybot.superpowers.engine import qa_store
    for key, value in {'APP_URL': 'https://example.invalid', 'APP_USER': 'test', 'APP_PASSWORD': 'test', 'DB_NAME': 'UAT'}.items():
        monkeypatch.setenv(key, value)
    report = prepared_report(tmp_path)
    entry = next(e for e in report['configuration_attachments'] if e['sheet'] == '001｜公司清单')
    entry['query_review'].update(scope_status='unresolved', scope_reason='项目公司适用关系待确认', scope_source_refs=[])
    affected = list(entry['field_mapping'])[1]
    entry['field_mapping'][affected] = 'missing_field'
    qid = entry['question_ids'][0]
    report['configuration_evidence'] = [e for e in report['configuration_evidence'] if e['question_id'] != qid]
    state = qa_store.read_inspection_qa(tmp_path, 'expense', report['basis']['scope_id'])
    preflight = api.preflight_evidence(tmp_path, report, state)
    before = deepcopy(report)
    saved = reports.save_delivery(tmp_path, [report], project_name='带缺口交付')
    assert report == before
    assert saved['evidence_preflight'] == [dict(module='expense', label='费用', **preflight)]
    expected_page = next(page for page in saved['evidence_preflight'][0]['pages'] if page['sheet'] == entry['sheet'])
    assert expected_page['status'] == 'ready_with_gaps' and expected_page['exportable_row_count'] == 1
    directory = (tmp_path / saved['word_path']).parent
    snapshot = json.loads((directory / 'snapshot.json').read_text())
    summary = json.loads((directory / 'summary.json').read_text())
    assert snapshot['evidence_preflight'] == summary['evidence_preflight'] == saved['evidence_preflight']
    group = next(g for g in summary['entries'][0]['configuration_groups'] if qid in g['question_ids'])
    assert group['presence'] == '未知'
    xlsx = tmp_path / saved['configuration_xlsx_path']
    original_xlsx = xlsx.read_bytes()
    (tmp_path / saved['pdf_path']).unlink()
    pdf, created = reports.export_report_pdf(tmp_path, 'expense', saved['report_id'])
    assert created and pdf.is_file()
    assert xlsx.read_bytes() == original_xlsx
    assert json.loads((directory / 'summary.json').read_text())['evidence_preflight'] == saved['evidence_preflight']


def test_null_requires_note_while_business_text_false_and_zero_are_real_values(tmp_path, monkeypatch):
    rows = [{'id': 1, 'empty': None, 'literal': '未设置', 'enabled': False, 'amount': 0}]
    report, state, _, attachment, page = collected(tmp_path, monkeypatch, rows)
    entry = report['configuration_attachments'][0]
    keys = list(entry['field_mapping'])[1:5]
    entry['field_mapping'] = dict.fromkeys(entry['field_mapping'], 'literal')
    entry['field_mapping'].update(zip(keys, ['empty', 'literal', 'enabled', 'amount'], strict=True))
    result = page_preflight(tmp_path, report, state, entry)
    assert result['stage'] == 'column_notes' and keys[0] in result['reason']
    entry['column_notes'] = {keys[0]: '已读取字段，当前未设置'}
    assert page_preflight(tmp_path, report, state, entry)['status'] == 'ready'
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        columns = {col['key']: col['column'] for col in page['columns']}
        cells = [book[attachment['name']].cell(page['header_row'] + 1, columns[key]) for key in keys]
        assert [cell.value for cell in cells] == ['未设置', '未设置', '否', 0]
        assert cells[-1].data_type == 'n'
    finally:
        book.close()
