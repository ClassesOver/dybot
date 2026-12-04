"""报告保留当前模板问题与原始编号，模块间身份不冲突。"""
import json
import pytest
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine import reports, report_word
from dybot.superpowers.engine.inspection import validate_inspection
from template_qa_helpers import make_report


@pytest.fixture(autouse=True)
def converter(monkeypatch):
    def convert(source, directory):
        from pypdf import PdfWriter
        path = source.with_suffix('.pdf')
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(path)
        return path
    monkeypatch.setattr(report_word, 'convert_word', convert)


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_business_report_keeps_original_question_ids_and_machine_data(tmp_path,module):
    report=make_report(tmp_path,module)
    validation=validate_inspection(tmp_path,report)
    assert validation['valid'],validation['errors']
    saved=reports.save_delivery(tmp_path,[report],project_name='测试项目')
    prose=reports.read_report(tmp_path,module,saved['report_id'])
    from pathlib import Path
    data=json.loads((tmp_path / Path(saved['word_path']).parent / 'snapshot.json').read_text())['entries'][0]['report']
    assert data==report
    assert '优先级' not in prose
    assert len(data['records'])==len(load_template(module)['questions'])
    assert all(q['question_id'] in json.dumps(data) for q in load_template(module)['questions'])


def test_grouped_questions_keep_current_identity_without_duplicate_subitems(tmp_path):
    report=make_report(tmp_path,'general-ledger')
    saved=reports.save_delivery(tmp_path,[report],project_name='测试项目')
    text=reports.read_report(tmp_path,'general-ledger',saved['report_id'])
    template=load_template('general-ledger')
    group=next(q for q in template['questions'] if q['check_order']=='GL-8-024')
    assert group['question_id']=='GL-8-024-1'
    assert group['question'] in text
    assert 'GL-8-024:01' not in text and 'GL-8-024:02' not in text
    templates=[load_template(module) for module in ('expense','general-ledger')]
    ids=[q['question_id'] for template in templates for q in template['questions']]
    assert len(ids)==len(set(ids))==sum(len(t['questions']) for t in templates)
