"""最终独立审查的三个实质边界；仅使用临时工作区。"""
import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from openpyxl import Workbook

import server
from mcp_helpers import call_tool
from dybot.superpowers.engine import qa_workbook, report_word
from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.inspection_prepare import prepare_inspection
from dybot.superpowers.engine.qa_basis import optional_attachment
from dybot.superpowers.engine.qa_store import commit_qa, read_qa
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.reports import export_report_pdf, read_report, save_report
from template_qa_helpers import make_report


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.delenv('DB_NAME', raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)


def _manual_report(root, qid, answer, *, completion_review=None):
    template = load_template('general-ledger')
    state = commit_qa(root, 'general-ledger', scope='甲院/一期', template_revision=template['revision'],
        answers=[dict(question_id=qid, answer=answer, research_complete=True, expected_revision=None, attachments=[],
                      completion_review=completion_review or {})],
        batch_id='人工签认', confirmed=True, confirmed_by='测试')
    report = make_report(root, 'general-ledger', state=state)
    signed = root / '签认.txt'
    signed.write_text('本期该功能及对应附件不适用，已由业务负责人签认', encoding='utf-8')
    evidence = dict(kind='manual', reference=signed.name, sha256=hashlib.sha256(signed.read_bytes()).hexdigest(),
        signed_by='业务负责人', signed_at=datetime.now(timezone.utc).isoformat())
    record = next(r for r in report['records'] if r['question_id'] == qid)
    record.update(result='无需配置', verified_at=datetime.now(timezone.utc).isoformat(), evidence_refs=[evidence],
        requirements=[dict(requirement_id='不适用范围', text=answer, result='不适用', verification_target='document',
            source_refs=[dict(kind='answer', question_id=qid, revision=record['answer_revision'])], evidence_refs=[evidence])])
    record['configuration_requirement'] = dict(required=False, reason=answer, source_refs=record['requirements'][0]['source_refs'])
    return state, report


def test_required_attachment_is_not_waived_by_declaring_it_inapplicable(tmp_path):
    state, report = _manual_report(tmp_path, 'GL-2-006-1', '本期科目类型清单不适用')
    prepared = prepare_inspection(tmp_path, 'general-ledger', state['scope_id'], 'UAT')
    assert state['records'][0]['completion']['attachment_required'] is True
    assert state['records'][0]['research_complete'] is False
    assert any('相关材料待提供' in gap for gap in state['records'][0]['completion']['gaps'])
    assert next(q for q in prepared['items'] if q['question_id'] == 'GL-2-006-1')['readiness'] == 'incomplete'
    validated = validate_inspection(tmp_path, report)
    assert not validated['valid']


def test_current_template_attachment_instruction_and_question_are_runtime_basis(tmp_path):
    template = load_template('expense')
    assert optional_attachment(next(q for q in template['questions'] if q['attachment_policy'] == 'optional'))
    state = commit_qa(tmp_path, 'expense', scope='甲院', template_revision=template['revision'],
        answers=[dict(question_id=template['questions'][1]['question_id'], answer='局部事实',
                      research_complete=False, expected_revision=None)],
        batch_id='当前模板', confirmed=True)
    prepared = prepare_inspection(tmp_path, 'expense', state['scope_id'], 'UAT')
    assert prepared['items'][0]['question'] == template['questions'][0]['question']
    assert 'next_question' not in prepared['items'][0]


@pytest.mark.parametrize('qid,answer,review', [
    ('GL-2-005-1', '本期沿用统一科目结构，独立科目结构清单不适用', {}),
    ('GL-2-009-1', '本期不限制用户使用指定科目',
     {'condition': False, 'condition_basis': '不限制用户使用指定科目'}),
])
def test_optional_attachment_exemption_requires_manual_proof(tmp_path, qid, answer, review):
    state, report = _manual_report(tmp_path, qid, answer, completion_review=review)
    assert state['records'][0]['research_complete'] is True
    assert validate_inspection(tmp_path, report)['valid']
    record = next(r for r in report['records'] if r['question_id'] == qid)
    record['evidence_refs'] = []
    record['requirements'][0]['evidence_refs'] = []
    assert not validate_inspection(tmp_path, report)['valid']


@pytest.mark.parametrize('qid,answer', [
    ('GL-2-009-1', '本期需要科目授权，应按清单配置'),
    ('GL-1-003-1', '本期员工与用户清单不适用'),
    ('GL-2-006-1', '本期财务科目类型不适用'),
    ('GL-2-007-1', '本期科目清单不适用'),
])
def test_required_attachment_or_applicable_branch_still_blocks(tmp_path, qid, answer):
    state, report = _manual_report(tmp_path, qid, answer)
    prepared = prepare_inspection(tmp_path, 'general-ledger', state['scope_id'], 'UAT')
    item = next(q for q in prepared['items'] if q['question_id'] == qid)
    assert item['readiness'] == 'incomplete'
    assert state['records'][0]['research_complete'] is False
    if qid == 'GL-2-009-1':
        record = next(r for r in report['records'] if r['question_id'] == qid)
        record['result'] = '通过'
        record['requirements'][0]['result'] = '通过'
    assert not validate_inspection(tmp_path, report)['valid']


@pytest.mark.parametrize('value,expected', [
    (datetime(2026, 10, 1), '2026-10-01T00:00:00'),
    (date(2026, 10, 1), '2026-10-01T00:00:00'),
    (time(9, 30, 15), '09:30:15'),
    (timedelta(hours=36), 'P1DT12H0M0S'),
    (2026, 2026), (1.25, 1.25), (True, True),
])
def test_attachment_excel_scalars_survive_mcp_serialization_readonly(tmp_path, value, expected):
    from dybot.superpowers.engine.qa_imports import load_import
    path = tmp_path / '会计年度上传.xlsx'
    book = Workbook()
    detail = book.active
    detail.title = '会计年度与分配公司清单'
    detail.append(['年度开始日期'])
    detail['A2'] = value
    if isinstance(value, timedelta):
        detail['A2'].number_format = '[hh]:mm:ss'
    book.save(path)
    book.close()
    original = path.read_bytes()
    response = call_tool('dy_research_answers_import', dict(trace_id='date-repro', path=str(path),
                         module='general-ledger', mode='attachment_only'), tmp_path)
    json.dumps(response)
    assert 'error' not in response, response
    result = json.loads(response['result']['content'][0]['text'])
    assert len(result['attachments']) == 1
    candidate = result['attachments'][0]
    assert candidate['sheet'] == '会计年度与分配公司清单'
    assert candidate['headers'] == ['年度开始日期'] and candidate['row_count'] == 1
    assert candidate['preview'] == [[expected]]
    imported = load_import(tmp_path, result['import_id'])
    assert imported['normalized']['sheets'][0]['rows'] == [['年度开始日期'], [expected]]
    assert imported['source_path'].read_bytes() == original == path.read_bytes()
    assert not result['can_write_confirmed']
    assert result['answers'] == [] and read_qa(tmp_path, 'general-ledger')['records'] == []
    assert not list((tmp_path / '.dy_superpowers/modules').rglob('current.json'))
    assert not list((tmp_path / '.dy_superpowers/modules').rglob('answers.xlsx'))
    traces = ''.join(p.read_text() for p in tmp_path.rglob('*.jsonl'))
    assert 'preview' not in traces and '年度开始日期' not in traces


def test_workbook_semantic_baseline_dates_are_json_stable():
    book = Workbook()
    book.active.append([date(2026, 10, 1), datetime(2026, 10, 1, 12, 30), time(9, 30)])
    baseline = qa_workbook.describe(book)
    assert baseline == json.loads(json.dumps(baseline))
    assert baseline[0]['rows'][0] == ['2026-10-01', '2026-10-01T12:30:00', '09:30:00']


def _advance_answer(root, report):
    state = read_qa(root, 'expense', report['basis']['scope_id'])
    answer = state['records'][0]
    changed = commit_qa(root, 'expense', scope=state['scope'], scope_id=state['scope_id'],
        template_revision=state['template_revision'], batch_id='渲染期间确认新答案', confirmed=True,
        answers=[dict(question_id=answer['question_id'], answer='渲染期间已确认新业务要求', research_complete=True,
                      expected_revision=answer['revision'])])
    assert changed['answer_version'] != report['basis']['answer_version']


@pytest.fixture
def converter(monkeypatch):
    """本组验证发布竞态，字体和实际转换由报告专用测试验证。"""
    def convert(source, directory):
        from pypdf import PdfWriter
        path = Path(directory) / source.with_suffix('.pdf').name
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(path)
        return path
    monkeypatch.setattr(report_word, 'convert_word', convert)


@pytest.mark.parametrize('entry', ['mcp', 'direct'])
def test_report_rechecks_basis_after_pdf_render_before_publication(tmp_path, monkeypatch, entry, converter):
    report = make_report(tmp_path)
    validation = validate_inspection(tmp_path, report)
    assert validation['valid']
    original = report_word.convert_word
    def render_and_confirm(*args, **kwargs):
        content = original(*args, **kwargs)
        _advance_answer(tmp_path, report)
        return content
    monkeypatch.setattr(report_word, 'convert_word', render_and_confirm)
    if entry == 'mcp':
        result, error = server.execute_engine_tool('dy_inspection_report_save', dict(trace_id='race', project_name='测试项目', report=report, confirmed=True), tmp_path)
        assert error is not None and not (result and result.get('saved'))
    else:
        with pytest.raises(ValueError, match='版本|依据|校验'):
            save_report(tmp_path, 'expense', report, validation, project_name='测试项目')
    assert not list((tmp_path / '.dy_superpowers' / 'reports').rglob('*.md'))
    assert not list((tmp_path / '.dy_superpowers' / 'reports').rglob('*.pdf'))


def test_pdf_reexport_rechecks_basis_and_keeps_historical_word(tmp_path, monkeypatch, converter):
    report = make_report(tmp_path)
    report_id, word_path, pdf_path = save_report(tmp_path, 'expense', report, validate_inspection(tmp_path, report), project_name='测试项目')
    historical = word_path.read_bytes()
    pdf_path.unlink()
    original = report_word.convert_word
    def render_and_confirm(*args, **kwargs):
        content = original(*args, **kwargs)
        _advance_answer(tmp_path, report)
        return content
    monkeypatch.setattr(report_word, 'convert_word', render_and_confirm)
    with pytest.raises(ValueError, match='版本|依据|校验'):
        export_report_pdf(tmp_path, 'expense', report_id)
    assert not pdf_path.exists()
    assert word_path.read_bytes() == historical
    assert '甲院/一期' in read_report(tmp_path, 'expense', report_id)
