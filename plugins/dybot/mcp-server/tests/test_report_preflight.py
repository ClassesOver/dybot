"""正文摘要在生成附件前预检，修改正文不影响已确认答卷或证据。"""
import json
from copy import deepcopy
from pathlib import Path

import pytest
from docx import Document

from dybot.superpowers.engine import reports, report_word
from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.qa_store import commit_qa
from template_qa_helpers import prepared_report as make_report, save_answers


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setenv('DB_NAME', 'UAT')
    monkeypatch.setenv('APP_URL', 'https://example.invalid')
    monkeypatch.setenv('APP_USER', 'test')
    monkeypatch.setenv('APP_PASSWORD', 'test')
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)


@pytest.fixture
def converter(monkeypatch):
    def convert(source, directory):
        from pypdf import PdfWriter
        path = Path(directory) / (Path(source).stem + '.pdf')
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(path)
        return path
    monkeypatch.setattr(report_word, 'convert_word', convert)


def test_bad_narrative_is_reported_before_artifacts_then_can_be_corrected(tmp_path, converter):
    report = make_report(tmp_path)
    original = deepcopy(report)
    report['narrative']['progress'] = '事' * 201
    validation = validate_inspection(tmp_path, report)
    assert validation['valid'] is True
    assert validation['report_preflight']['valid'] is False
    assert 'report.narrative.progress' in str(validation['report_preflight']['errors'])
    with pytest.raises(ValueError, match=r'report\.narrative\.progress.*201.*200'):
        reports.save_delivery(tmp_path, [report], project_name='测试项目')
    assert not (tmp_path / '.dy_superpowers/reports').exists()

    summary = '尚未确认的问题需明确业务规则及必需清单'
    report['narrative']['progress'] = summary
    report['narrative']['research_todo'] = summary
    validation = validate_inspection(tmp_path, report)
    assert validation['report_preflight']['valid'] is True
    assert validation['report_preflight']['preview']['research_todo']['summary'] == summary
    saved = reports.save_delivery(tmp_path, [report], project_name='测试项目')
    word = tmp_path / saved['word_path']
    assert summary in ' '.join(cell.text for row in Document(word).tables[6].rows for cell in row.cells)
    assert summary in reports.read_report(tmp_path, 'expense', saved['report_id'])
    snapshot = json.loads((word.parent / 'snapshot.json').read_text())
    assert snapshot['entries'][0]['report']['narrative']['research_todo'] == summary
    assert report['records'] == original['records'] and report['basis'] == original['basis']


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_many_saved_research_gaps_publish_all_artifacts_unchanged(tmp_path, converter, module):
    state = save_answers(tmp_path, module, count=5, complete=False)
    answers = [dict(question_id=a['question_id'], answer=a['answer'], research_complete=False,
                    expected_revision=a['revision'], attachments=a['attachments'],
                    pending=[f'测试职责{i}尚未明确，相关年度、人员范围及完整清单仍待确认'])
               for i, a in enumerate(state['records'])]
    state = commit_qa(tmp_path, module, scope=state['scope'], scope_id=state['scope_id'],
                      template_revision=state['template_revision'], answers=answers,
                      batch_id='pending-test', confirmed=True, confirmed_by='测试')
    report = make_report(tmp_path, module, state=state)
    validation = validate_inspection(tmp_path, report)
    assert validation['valid'], validation['errors']
    assert validation['report_preflight']['valid'], validation['report_preflight']
    source = Path(state['path']).read_bytes()
    before = deepcopy(report)
    saved = reports.save_delivery(tmp_path, [report], project_name='摘要归纳测试')
    for key in ('word_path', 'pdf_path', 'research_xlsx_path', 'configuration_xlsx_path'):
        assert (tmp_path / saved[key]).is_file()
    assert (tmp_path / saved['research_xlsx_path']).read_bytes() == source
    assert Path(state['path']).read_bytes() == source
    summary = json.loads((tmp_path / saved['word_path']).with_name('summary.json').read_text())['entries'][0]
    assert len(summary['research_todo']['summary']) <= 80
    assert summary['research_todo']['count'] == len(state['questions'])
    for answer in answers:
        assert answer['pending'][0] in str(summary['research_gaps'])
    assert report == before


def test_validated_document_failure_stays_in_details_without_configuration_remediation(tmp_path):
    from dybot.superpowers.engine.report_summary import build_entry
    from dybot.superpowers.engine.qa_store import read_qa
    report=make_report(tmp_path)
    record=report['records'][0]
    for requirement in record['requirements']:
        requirement['result']='不通过'
        requirement['gap']='确认的业务材料与独立核验材料不一致'
    validation=validate_inspection(tmp_path,report)
    assert validation['valid'],validation['errors']
    state=read_qa(tmp_path,'expense',report['basis']['scope_id'])
    entry=build_entry(state,report,validation,dict(research_workbook='A.xlsx',configuration_workbook='B.xlsx',
        verified_configuration={record['question_id']:dict(status='存在',reason='完整查询已证实')}))
    assert entry['statistics']['configuration_counts']['已配置—待调研']==1
    assert entry['statistics']['covered']==0
    assert entry['configuration_items']==[]


def test_evidence_preflight_is_separate_from_business_validation(tmp_path):
    report = make_report(tmp_path)
    result = validate_inspection(tmp_path, report)
    assert result['valid'] is True
    assert result['evidence_preflight']['valid'] is True
    assert not result['evidence_preflight']['errors']
    report.pop('configuration_attachments', None)
    result = validate_inspection(tmp_path, report)
    assert result['valid'] is True
    assert result['evidence_preflight']['valid'] is False
    assert result['evidence_preflight']['errors'][0]['reason']


def test_evidence_preflight_lists_unmapped_columns_without_business_inference(tmp_path):
    report = make_report(tmp_path)
    entry = report['configuration_attachments'][0]
    entry['unmapped_columns'] = {'性质': '字段尚未定位'}
    result = validate_inspection(tmp_path, report)
    assert [item for item in result['evidence_preflight']['unmapped_columns'] if item['sheet'] == entry['sheet']] == [
        {'sheet': entry['sheet'], 'column': '性质', 'reason': '字段尚未定位'}]


def test_page_preflight_reports_verified_rows_and_no_list_separately(tmp_path):
    report = make_report(tmp_path)
    before = deepcopy(report)
    result = validate_inspection(tmp_path, report)['evidence_preflight']
    pages = {page['sheet']: page for page in result['pages']}
    expected = {entry['sheet'] for entry in report['configuration_attachments']
                if entry['collection_status'] in {'collected', 'no_list'}}
    assert set(pages) == expected
    for entry in report['configuration_attachments']:
        if entry['sheet'] not in pages:
            continue
        page = pages[entry['sheet']]
        # 合成页面查询使用通用模型，单据类型反查列会报告模型不匹配。
        assert page['status'] == ('ready_with_gaps' if entry['sheet'] == '004｜单据页面清单' else 'ready')
        assert page['collection_status'] == entry['collection_status']
        assert page['row_count'] == (1 if entry['collection_status'] == 'collected' else None)
    assert report == before


def test_page_preflight_repairs_independent_mapping_without_losing_main_rows(tmp_path):
    report = make_report(tmp_path)
    entry = next(e for e in report['configuration_attachments'] if e['collection_status'] == 'collected')
    column = next(iter(entry['field_mapping']))
    baseline = validate_inspection(tmp_path, report)['evidence_preflight']['pages']
    original_pages = deepcopy(entry['pages'])
    entry['field_mapping'][column] = 'missing_field'
    result = validate_inspection(tmp_path, report)['evidence_preflight']
    partial = next(p for p in result['pages'] if p['sheet'] == entry['sheet'])
    assert result['valid']
    assert partial['status'] == 'ready_with_gaps'
    assert partial['stage'] == 'verified'
    assert partial['row_count'] == partial['exportable_row_count'] == 1
    assert partial['scope_verified'] is True
    assert any(w.get('column') == column and 'missing_field' in w['reason'] for w in partial['warnings'])
    assert [p for p in result['pages'] if p['sheet'] != entry['sheet']] == [
        p for p in baseline if p['sheet'] != entry['sheet']]
    del entry['field_mapping'][column]
    entry['unmapped_columns'] = {column: '已检查元数据，此独立字段尚未定位'}
    repaired = validate_inspection(tmp_path, report)['evidence_preflight']
    assert repaired['valid']
    assert next(p for p in repaired['pages'] if p['sheet'] == entry['sheet'])['row_count'] == 1
    assert entry['pages'] == original_pages


@pytest.mark.parametrize('stage', ['collection', 'scope_access'])
def test_page_preflight_identifies_recovery_stage(tmp_path, stage):
    report = make_report(tmp_path)
    entry = next(e for e in report['configuration_attachments'] if e['collection_status'] == 'collected')
    if stage == 'collection':
        entry.update(collection_status='incomplete', collection_reason='关联未查完')
    else:
        entry['query_review']['scope_status'] = 'unknown'
    result = validate_inspection(tmp_path, report)['evidence_preflight']
    page = next(p for p in result['pages'] if p['sheet'] == entry['sheet'])
    assert page['stage'] == stage
    assert page['status'] == 'blocked'
    assert page['reason'] and page['next_action']


def test_missing_page_declaration_cannot_appear_ready(tmp_path):
    report = make_report(tmp_path)
    report['configuration_attachments'].pop(0)
    result = validate_inspection(tmp_path, report)['evidence_preflight']
    assert not result['valid']
    assert result['pages']
    assert all(p['status'] == 'blocked' and p['stage'] == 'declaration' for p in result['pages'])


def test_long_remark_passes_preflight_and_is_preserved_in_saved_delivery(tmp_path, converter):
    from openpyxl import load_workbook
    from dybot.superpowers.engine.qa_templates import load_template

    report = make_report(tmp_path)
    record = report['records'][0]
    reason = '本轮已按正式范围完成系统读取及要求比较；' + '关联对象、核验范围与实际观察均保留在本轮证据中。' * 4
    record['reason'] = reason
    validation = validate_inspection(tmp_path, report)
    assert validation['valid'] and validation['report_preflight']['valid']
    saved = reports.save_delivery(tmp_path, [report], project_name='长备注测试')
    book = load_workbook(tmp_path / saved['configuration_xlsx_path'])
    template = load_template('expense')
    sheet = book.worksheets[0]
    column = next(c.column for c in sheet[template['layout']['header_row']] if c.value == '备注')
    row = next(q['row'] for q in template['questions'] if q['question_id'] == record['question_id'])
    assert sheet.cell(row, column).value == reason
    book.close()
    snapshot = json.loads((tmp_path / saved['word_path']).with_name('snapshot.json').read_text())
    assert snapshot['entries'][0]['report']['records'][0]['reason'] == reason
    assert record['reason'] == reason
