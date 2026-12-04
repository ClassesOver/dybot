"""正式交付保留真实缺口，不因存在性未知中断保存。"""
from copy import deepcopy
import pytest
from docx import Document
from dybot.superpowers.engine import report_appendices, report_summary, report_word, reports
from test_report_summary_v25 import inputs
from template_qa_helpers import make_report
from test_delivery_report import converter
import json


def test_formal_statistics_include_missing_evidence_in_pending_category(inputs):
    inputs[3]['verified_configuration'].clear()
    entry = report_summary.build_entry(*inputs)
    total = report_summary.total_statistics([entry])
    assert total['configuration_counts']['未配置—待调研'] == total['configuration_total']
    assert 'unverified_count' not in total
    assert 'unverified_items' not in entry['statistics']
    assert 'existence_note' not in entry
    assert sum(total['configuration_counts'].values()) == total['configuration_total']
    assert total['covered'] == total['completed'] == 0
    assert entry['configuration_groups'][0]['evidence'][0]['reason'] == '尚未取得完整系统查询证据'
    entry['statistics']['configuration_total'] += 1
    with pytest.raises(ValueError, match='勾稽失败'):
        report_summary.total_statistics([entry])


def test_unverified_difference_does_not_count_as_covered(inputs):
    inputs[3]['verified_configuration'].clear()
    inputs[1]['records'][0].update(result='不通过', requirements=[dict(text='配置要求', result='不通过',
        verification_target='configuration', source_refs=[dict(kind='answer')], evidence_refs=[dict(kind='odoo')])])
    assert report_summary.build_entry(*inputs)['statistics']['covered'] == 0


def test_formal_save_keeps_incomplete_collection_and_unknown_items(tmp_path, converter):
    report = make_report(tmp_path)
    result = reports.save_delivery(tmp_path, [report], project_name='缺口保存测试')
    assert result['saved'] is True
    assert result['evidence_gaps']
    directory = (tmp_path / result['word_path']).parent
    snapshot = json.loads((directory / 'snapshot.json').read_text())
    summary = json.loads((directory / 'summary.json').read_text())
    assert snapshot['evidence_gaps'] == summary['evidence_gaps'] == result['evidence_gaps']
    assert snapshot['entries'][0]['report'] == report
    total = report_summary.total_statistics(summary['entries'])
    assert total['configuration_counts']['未配置—待调研'] > 0
    assert sum(total['configuration_counts'].values()) == total['configuration_total']
    text = '\n'.join(p.text for p in Document(tmp_path / result['word_path']).paragraphs)
    assert '存在性未核实' not in text and '六类数量之和＝配置项总数' in text
    assert '取证缺口：' in reports.read_report(tmp_path, result['module'], result['report_id'])
    assert (tmp_path / result['pdf_path']).is_file()
    assert not list((tmp_path / '.dy_superpowers/reports').glob('.staging-*'))


def test_module_conclusions_keep_complete_separate_paragraphs_after_refresh(inputs, tmp_path):
    from dybot.superpowers.engine.report_uno import normalize_saved_word
    first = report_summary.build_entry(*inputs)
    second = deepcopy(first)
    second.update(module='general-ledger', label='总账')
    first['summary'] = '费用第一段；保留真实差异。\n费用第二段。' * 20
    second['summary'] = '总账第一段；保留未决要求。\n总账第二段。' * 20
    first['evidence_gaps'] = [dict(sheet='公司清单', reason='目标公司或适用共享范围未核实')]
    second['evidence_gaps'] = [dict(sheet='员工与用户清单', reason='名单来源未核实')]
    path = tmp_path / '分模块.docx'
    report_word.render_word(path, project='测试', report_id='编号', entries=[first, second], generated_at='2026-11-12')
    normalize_saved_word(path)
    paragraphs = Document(path).paragraphs
    for entry in (first, second):
        title = next(i for i, p in enumerate(paragraphs) if p.text == entry['label'] + '模块')
        assert all(r.bold for r in paragraphs[title].runs)
        lines = entry['summary'].split('\n')
        assert [p.text for p in paragraphs[title+1:title+1+len(lines)]] == lines
        assert all(r.bold is False for p in paragraphs[title+1:title+1+len(lines)] for r in p.runs)
    text = '\n'.join(p.text for p in paragraphs)
    assert '六类数量之和＝配置项总数' in text
    assert '阻止正式交付' not in text
    assert '取证缺口：公司清单' not in text
    assert '取证缺口：员工与用户清单' not in text


@pytest.mark.parametrize('display,expected', [('name','目标公司'), ('id',7)])
def test_explicit_relation_presentation_follows_template(display, expected):
    mapping = dict(field='company_id', display=display)
    assert report_appendices._mapping_valid(mapping)
    assert report_appendices._mapped_value({'company_id':[7,'目标公司']}, mapping, {}) == expected


def test_relation_code_cannot_be_guessed_from_display_name():
    assert not report_appendices._mapping_valid(dict(field='company_id', display='code'))
    assert report_appendices._mapped_value({'company_id':[7,'C01 目标公司']}, 'company_id', {}) == 'C01 目标公司'
    mapping = dict(query='companies',relation_field='company_id',target_field='code')
    assert report_appendices._mapped_value({'company_id':[7,'显示名含错误编码']},mapping,
        {'companies':[{'id':7,'code':'C01'}]}) == 'C01'


def test_preparation_exposes_original_template_instructions(tmp_path):
    from template_qa_helpers import save_answers
    from dybot.superpowers.engine.inspection_prepare import prepare_inspection
    state = save_answers(tmp_path)
    result = prepare_inspection(tmp_path, 'expense', state['scope_id'], 'UAT')
    page = next(p for p in result['attachment_guidance'] if p['sheet'] == '001｜公司清单')
    assert page['columns'][1]['header'] == '公司编码 *'
    assert page['columns'][1]['instructions'] == ['填写公司／医院唯一编码，与其他清单保持一致。']
    assert page['columns'][7]['instructions'] == ['填写上级公司名称或编码；无上级时留空。']


@pytest.mark.parametrize('damage', [None, 'missing', 'company', 'permission', 'domain', 'source', 'shared'])
def test_formal_query_review_preserves_declared_scope_and_access(tmp_path, monkeypatch, damage):
    from test_report_appendices import configuration
    report, state, question, _ = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    entry['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='目标公司已按正式编码与分配关系核实，共享配置适用关系已核实',
        access_reason='已核对菜单模型、记录规则及当前读取权限，没有影响目标范围的过滤',
        model_reason='菜单动作指向当前持久模型', relations_reason='当前模型无子表',
        domain=[], scope_source_refs=[dict(kind='scope',scope_id=state['scope_id'],scope=state['scope'])],
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    if damage == 'missing': entry.pop('query_review')
    elif damage == 'company': entry['query_review']['scope_status'] = 'unresolved'
    elif damage == 'permission': entry['query_review']['access_status'] = 'restricted'
    elif damage == 'domain': entry['query_review']['domain'] = [['company_id','=',999]]
    elif damage == 'source': entry['query_review']['scope_source_refs'][0]['scope_id'] = '其他范围'
    elif damage == 'shared': entry['query_review']['scope_reason'] = ''
    if damage:
        with pytest.raises(ValueError):
            report_appendices.validate_query_review(tmp_path, entry, dict(question_ids=[question['question_id']]), report, state)
    else:
        report_appendices.validate_query_review(tmp_path, entry, dict(question_ids=[question['question_id']]), report, state)


def test_empty_mapped_column_requires_specific_note_but_false_and_zero_do_not(tmp_path, monkeypatch):
    from test_report_appendices import configuration
    from dybot.superpowers.engine import qa_workbook
    from dybot.superpowers.engine.qa_templates import load_template
    report, state, question, _ = configuration(tmp_path, monkeypatch, [{'id':1,'name':None}])
    entry = report['configuration_attachments'][0]
    entry.update(collection_status='collected',collection_reason='目标范围完整查询')
    entry['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='已核实目标公司及适用共享范围', access_reason='已核实读取权限和过滤',
        model_reason='实际菜单模型', relations_reason='无子表', domain=[],
        scope_source_refs=[dict(kind='scope',scope_id=state['scope_id'],scope=state['scope'])],
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    book = qa_workbook._load(state['path'])
    pages = report_appendices._business_pages(book,load_template('expense'));book.close()
    for name in pages:
        if name != entry['sheet']:
            report['configuration_attachments'].append(dict(sheet=name,collection_status='incomplete',collection_reason='尚未查询'))
    def own_errors():
        return [b for b in report_appendices.delivery_evidence_blockers(tmp_path,report,state) if b.get('sheet')==entry['sheet']]
    assert '空列' in str(own_errors())
    entry['column_notes'] = {key:'已读取该字段，系统原始值确为空' for key in entry['field_mapping']}
    assert own_errors() == []


def test_empty_page_keeps_collection_reason_in_actual_workbook(tmp_path):
    from openpyxl import load_workbook
    from test_report_appendices import build
    result = build(tmp_path)
    book = load_workbook(tmp_path/'stage'/result['configuration_workbook'])
    sheet = book['001｜公司清单']
    assert sheet['A1'].comment and '尚未取得并核实完整系统配置' in sheet['A1'].comment.text
    book.close()


def test_formal_save_exports_scope_unverified_rows_without_target_presence(tmp_path, converter, monkeypatch):
    for key, value in {"APP_URL": "https://example.invalid", "APP_USER": "test", "APP_PASSWORD": "test", "DB_NAME": "UAT"}.items():
        monkeypatch.setenv(key, value)
    from template_qa_helpers import prepared_report
    from dybot.superpowers.engine import qa_store, qa_workbook
    from dybot.superpowers.engine.qa_templates import load_template
    report = prepared_report(tmp_path)
    attachment = next(a for a in report['configuration_attachments'] if a['sheet'] == '001｜公司清单')
    attachment['query_review']['scope_status'] = 'unresolved'
    attachment['query_review']['scope_reason'] = '正式目标公司尚未定位'
    qid = attachment['question_ids'][0]
    evidence = next(e for e in report['configuration_evidence'] if e['question_id'] == qid)
    evidence['query_review']['access_status'] = 'restricted'
    evidence['query_review']['access_reason'] = '结构权限限制影响目标范围'
    result = reports.save_delivery(tmp_path, [report], project_name='范围缺口保存')
    directory = (tmp_path / result['word_path']).parent
    summary = json.loads((directory / 'summary.json').read_text())
    item = next(g for g in summary['entries'][0]['configuration_groups'] if qid in g['question_ids'])
    assert item['presence'] == '未知' and item['category'] == '未配置—待调研'
    assert len(result['evidence_gaps']) == 1
    assert result['evidence_gaps'][0]['question_ids'] == [qid]
    preflight = next(p for p in result['evidence_preflight'][0]['pages'] if p['sheet'] == attachment['sheet'])
    assert preflight['status'] == 'ready_with_gaps'
    assert preflight['scope_verified'] is False and preflight['exportable_row_count'] == 1
    b = qa_workbook._load(tmp_path / result['configuration_xlsx_path'])
    state = qa_store.read_inspection_qa(tmp_path, 'expense', report['basis']['scope_id'])
    original = qa_workbook._load(state['path'])
    page = report_appendices._business_pages(original, load_template('expense'))[attachment['sheet']]
    original.close()
    sheet = b[attachment['sheet']]
    assert sheet.max_row == page['header_row'] + 1
    assert all(sheet.cell(page['header_row'] + 1, col['column']).value == '当前范围配置'
               for col in page['columns'])
    assert any(cell.comment and '目标' in cell.comment.text for cell in sheet[page['header_row']])
    b.close()
