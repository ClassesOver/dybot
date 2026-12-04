"""巡检分页完整性与准备、保存附件合同的回归。"""
import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import qa_store, qa_workbook, report_appendices, reports
from dybot.superpowers.engine.qa_basis import answer_items, attachment_detail_checks
from dybot.superpowers.engine.inspection_prepare import prepare_inspection
from dybot.superpowers.engine.odoo_jsonrpc import OdooReadClient
from template_qa_helpers import make_report
from test_delivery_report import converter
from test_qa_uploaded_versions import import_case


def test_search_pages_use_unique_order_despite_equal_business_sort_values(monkeypatch):
    client = object.__new__(OdooReadClient)
    rows = [{'id': i, 'sequence': 1} for i in range(1, 7)]

    def execute(model, method, args, kwargs):
        # 相同业务排序值允许数据库在不同分页中选择不同的并列顺序。
        ordered = sorted(rows, key=lambda row: row['id']) if kwargs.get('order') == 'id asc' else (
            rows if kwargs['offset'] == 0 else rows[1:] + rows[:1])
        return ordered[kwargs['offset']:kwargs['offset'] + kwargs['limit']]

    monkeypatch.setattr(client, '_execute_kw', execute)
    result = [row for offset in (0, 2, 4, 6)
              for row in client.search_read('x.configuration', [], ['id', 'sequence'], 2, offset)]
    assert [row['id'] for row in result] == list(range(1, 7))


@pytest.mark.parametrize('uploaded', [False, True])
def test_prepared_pages_can_be_saved_without_inventing_material_collection(tmp_path, monkeypatch, converter, uploaded):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    state = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path)) if uploaded else None
    if state:
        state = {**state, 'records': [answer for _, answer, _ in answer_items(state) if answer]}
    report = make_report(tmp_path, state=state)
    if uploaded:
        record = report['records'][0]
        for check in attachment_detail_checks(state['records'][0]['attachments']):
            record['requirements'].append(dict(requirement_id=check['requirement_id'], text=check['text'],
                source_refs=[check['source_ref']], verification_target='document', result='通过',
                evidence_refs=record['evidence_refs']))
    prepared = prepare_inspection(tmp_path, 'expense', report['basis']['scope_id'], 'UAT')
    guidance = {page['sheet']: page for page in prepared['attachment_guidance']}
    assert guidance[qa_workbook.MATERIALS_SHEET]['collection_required'] is False
    if uploaded:
        assert [c['header'] for c in guidance['自定义附件']['columns']] == ['应用名称', '说明', '链接']
        assert guidance['自定义附件']['collection_required'] is True
    report['configuration_attachments'] = [dict(sheet=name, collection_status='incomplete',
        collection_reason='本轮尚未取得系统证据') for name, page in guidance.items()
        if page['collection_required']]
    result = reports.save_delivery(tmp_path, [report], project_name='附件合同回归')
    assert result['saved'] is True
    assert result['delivery_candidate_paths'] == [result['word_path'], result['pdf_path'], result['research_xlsx_path']]
    assert all(gap.get('sheet') != qa_workbook.MATERIALS_SHEET for gap in result['evidence_gaps'])
    book = load_workbook(tmp_path / result['configuration_xlsx_path'])
    assert qa_workbook.MATERIALS_SHEET in book.sheetnames
    if uploaded:
        assert '自定义附件' in book.sheetnames
    book.close()
    # 材料页自动处理不能放宽真实配置页的缺页校验。
    state = qa_store.read_inspection_qa(tmp_path, 'expense', report['basis']['scope_id'])
    report['configuration_attachments'].pop(0)
    with pytest.raises(ValueError, match='配置附件缺少当前业务页'):
        report_appendices.delivery_evidence_blockers(tmp_path, report, state)


def test_prepare_without_formal_answers_lists_optional_materials(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    prepared = prepare_inspection(tmp_path, 'expense', None, 'UAT', scope='空白范围')
    guidance = {page['sheet']: page for page in prepared['attachment_guidance']}
    assert guidance[qa_workbook.MATERIALS_SHEET]['collection_required'] is False
    assert any(column['instructions'] for page in guidance.values() for column in page['columns'])
    entries = [dict(sheet=name, collection_status='incomplete', collection_reason='尚未取证')
               for name, page in guidance.items() if page['collection_required']]
    indexed = report_appendices._collection_entries(entries, guidance)
    assert set(indexed) == set(guidance)


@pytest.mark.parametrize(('pages', 'candidate'), [
    ([], False),
    ([('blocked', None, 0)], False),
    ([('ready', 0, 0), ('blocked', None, 0)], False),
    ([('ready_with_gaps', 5, 0)], False),
    ([('ready', 0, 0), ('ready', None, 0), ('ready_with_gaps', 5, 5)], True),
])
def test_configuration_delivery_candidates(pages, candidate):
    results = [dict(status=status, row_count=count, exportable_row_count=exported, warnings=[])
               for status, count, exported in pages]
    assert report_appendices._configuration_delivery_candidate(results) is candidate


@pytest.mark.parametrize('warning_kind', ['parent_only', 'expansion'])
def test_unrepresented_configuration_records_block_delivery(warning_kind):
    page = dict(status='ready_with_gaps', row_count=0, exportable_row_count=0,
                warnings=[dict(kind=warning_kind, reason='存在未能导出的配置记录')])
    assert not report_appendices._configuration_delivery_candidate([page])
