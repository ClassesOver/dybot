"""正式 V2.5 八表与封面、统计说明格式。"""
from copy import deepcopy
from pathlib import Path
import pytest
from docx import Document
from dybot.superpowers.engine import report_word
from dybot.superpowers.engine.report_summary import build_entry
from test_report_summary_v25 import inputs


def test_official_eight_table_template():
    doc=Document(report_word.TEMPLATE)
    assert [len(t.columns) for t in doc.tables]==[2,4,6,4,9,4,6,4]
    report_word._validate_template(doc)


def test_six_categories_reconcile_all_22_items_with_missing_evidence(inputs, monkeypatch, tmp_path):
    state, report, validation, appendix = inputs
    questions, answers, records, known = [], [], [], {}
    for i in range(22):
        qid = f'Q{i}'
        questions.append(dict(question_id=qid, check_order=f'C{i}', config_item='配置项', question=qid))
        answer = deepcopy(state['records'][0])
        answer['question_id'] = qid
        answers.append(answer)
        record = deepcopy(report['records'][0])
        record['question_id'] = qid
        record['configuration_requirement']['source_refs'][0]['question_id'] = qid
        if 2 <= i < 5:
            record.update(result='不通过', requirements=[dict(text='已确认要求', result='不通过',
                verification_target='configuration', source_refs=[dict(kind='answer')],
                evidence_refs=[dict(kind='odoo')])])
        elif 5 <= i < 13:
            record.update(result='待调研确认', requirements=[])
        elif i == 15:
            record['result'] = '不通过'
        elif 13 <= i < 15:
            record['result'] = '无需配置'
            record['configuration_requirement']['required'] = False
        records.append(record)
        if i < 16:
            known[qid] = dict(status='存在' if i < 13 else '空', reason='完整查询证实', evidence_refs=[])
    monkeypatch.setattr('dybot.superpowers.engine.report_summary.load_template', lambda module: dict(questions=questions))
    state['records'], report['records'], appendix['verified_configuration'] = answers, records, known
    entry = build_entry(state, report, validation, appendix)
    target = tmp_path / '六类汇总.docx'
    report_word.render_word(target, project='测试', report_id='编号', entries=[entry], generated_at='2026-11-17')
    doc = Document(target)
    values = [cell.text for cell in doc.tables[4].rows[2].cells]
    assert values == ['费用', '22', '2', '3', '8', '2', '1', '6', '4/22（18.2%）']
    assert sum(map(int, values[2:8])) == int(values[1])
    assert sum(item['presence'] == '未知' for item in entry['configuration_groups']) == 6
    assert all(item['category'] is not None for item in entry['configuration_groups'])


def test_legacy_template_column_and_header_rejected():
    doc = Document(report_word.TEMPLATE)
    table = doc.tables[4]
    table.cell(1, 5).text = '无需配置'
    with pytest.raises(ValueError, match='第二层表头'):
        report_word._validate_template(doc)
    table._tbl.tblGrid.remove(table._tbl.tblGrid.gridCol_lst[-1])
    with pytest.raises(ValueError, match='列数'):
        report_word._validate_template(doc)


def test_broken_two_level_merge_rejected():
    doc=Document(report_word.TEMPLATE)
    doc.tables[4].rows[0]._tr.tc_lst[2].grid_span=2
    with pytest.raises(ValueError,match='合并'): report_word._validate_template(doc)


def test_template_missing_body_cell_is_rejected():
    doc=Document(report_word.TEMPLATE)
    row=doc.tables[6].rows[1]._tr
    row.remove(row.tc_lst[-1])
    with pytest.raises(ValueError,match='结构'): report_word._validate_template(doc)


def test_render_preserves_cover_and_statistics(inputs,tmp_path):
    entry=build_entry(*inputs)
    target=tmp_path/'报告.docx'
    report_word.render_word(target,project='测试项目',report_id='测试编号',entries=[entry],generated_at='2026-11-11 12:00:00')
    doc=Document(target)
    assert len(doc.tables)==8
    assert doc.paragraphs[2].text=='测试项目'
    assert [p.text for p in doc.paragraphs[3:6]]==['','','']
    assert doc.paragraphs[0].runs[0].font.size.pt==13.5
    assert doc.paragraphs[1].runs[0].font.size.pt==20
    assert doc.paragraphs[2].runs[0].font.size.pt==20
    assert doc.paragraphs[6].runs[0].font.size.pt==10
    index=next(i for i,p in enumerate(doc.paragraphs) if p.text=='当前主要进展：')
    assert doc.paragraphs[index].paragraph_format.keep_with_next
    assert doc.paragraphs[index+1].text==entry['progress']
    assert doc.paragraphs[index+1].paragraph_format.keep_together is True
    assert all(r.bold is False for r in doc.paragraphs[index+1].runs)
    notes=[p for p in doc.paragraphs if p.style.name=='统计说明']
    assert len(notes)>=5
    for p in notes:
        assert all(r.font.size.pt==9 and str(r.font.color.rgb)=='666666' and r.bold is False for r in p.runs)
    assert not any('【' in p.text or '首期／不可比' in p.text for p in doc.paragraphs)
    assert sum('本轮范围与正式版本：' in p.text for p in doc.paragraphs)==1


def test_directory_refresh_keeps_cover_and_statistics(inputs,tmp_path):
    from dybot.superpowers.engine.report_uno import normalize_saved_word
    entry=build_entry(*inputs)
    path=tmp_path/'刷新.docx'
    report_word.render_word(path,project='刷新项目',report_id='编号',entries=[entry],generated_at='2026-11-11')
    normalize_saved_word(path)
    doc=Document(path)
    assert doc.paragraphs[0].runs[0].font.size.pt==13.5
    assert str(doc.paragraphs[0].runs[0].font.color.rgb)=='1565C0'
    assert doc.paragraphs[2].runs[0].font.size.pt==20
    for p in doc.paragraphs:
        if p.style.name=='统计说明':
            assert all(r.font.size.pt==9 and str(r.font.color.rgb)=='666666' and r.bold is False for r in p.runs)


@pytest.mark.parametrize('configured', [True, False])
def test_report_metadata_uses_captured_connection_values(inputs, tmp_path, monkeypatch, configured):
    if configured:
        monkeypatch.setenv('APP_URL', 'https://hrp.example.test:8069')
        monkeypatch.setenv('DB_NAME', 'hrp_delivery')
    else:
        monkeypatch.delenv('APP_URL', raising=False)
        monkeypatch.delenv('DB_NAME', raising=False)
    entry = build_entry(*inputs)
    # 渲染与重导使用本次保存的展示值，不混用内部依据环境标识或后续进程配置。
    monkeypatch.setenv('APP_URL', 'https://other.example.test')
    monkeypatch.setenv('DB_NAME', 'other_database')
    target = tmp_path / '元信息.docx'
    report_word.render_word(target, project='项目', report_id='编号', entries=[entry],
                            generated_at='2026-11-12 10:00:00')
    doc = Document(target)
    metadata = {row.cells[0].text: row.cells[1].text for row in doc.tables[0].rows[1:]}
    assert metadata['巡检环境'] == ('https://hrp.example.test:8069' if configured else '')
    assert metadata['数据库'] == ('hrp_delivery' if configured else '')
    assert metadata['模块负责人'] == ''
    assert all(row.cells[1].text == '' for row in doc.tables[6].rows[1:])
    assert entry['environment'] == inputs[1]['basis']['environment']


def test_module_owner_metadata_is_rendered_per_module(inputs, tmp_path):
    from copy import deepcopy
    general = build_entry(*inputs)
    general.update(module='general-ledger', label='总账', module_owner='张卫')
    expense = deepcopy(general)
    expense.update(module='expense', label='费用', module_owner='刘媛')
    target = tmp_path / '模块负责人.docx'
    report_word.render_word(target, project='项目', report_id='编号',
                            entries=[general, expense], generated_at='2026-11-25')
    doc = Document(target)
    metadata = {row.cells[0].text: row.cells[1].text for row in doc.tables[0].rows[1:]}
    assert metadata['模块负责人'] == '总账：张卫；费用：刘媛'


@pytest.mark.parametrize('generated_at', ['2026-11-12 10:00:00', '2026-11-12 10:00:00（北京时间）'])
def test_report_omits_timezone_label_at_every_display_location(inputs, tmp_path, generated_at):
    target = tmp_path / '时间.docx'
    report_word.render_word(target, project='项目', report_id='编号', entries=[build_entry(*inputs)],
                            generated_at=generated_at)
    doc = Document(target)
    assert doc.paragraphs[6].text.endswith('2026-11-12 10:00:00')
    metadata = {row.cells[0].text: row.cells[1].text for row in doc.tables[0].rows[1:]}
    assert metadata['巡检时间'] == '2026-11-12 10:00:00'
    text = '\n'.join([p.text for p in doc.paragraphs] + [cell.text for t in doc.tables for row in t.rows for cell in row.cells])
    assert '北京时间' not in text


def test_render_discloses_proven_difference_outside_presence_categories(inputs, tmp_path):
    inputs[3]['verified_configuration'].clear()
    inputs[1]['records'][0].update(result='不通过', requirements=[dict(
        text='应有配置', result='不通过', verification_target='configuration',
        source_refs=[dict(kind='answer')], evidence_refs=[dict(kind='odoo')])])
    target = tmp_path / '差异统计.docx'
    report_word.render_word(target, project='测试', report_id='编号', entries=[build_entry(*inputs)], generated_at='2026-11-16')
    text = '\n'.join(p.text for p in Document(target).paragraphs)
    assert '已证实差异：费用1项' in text
    assert '存在性未核实' not in text
    assert '六类数量之和＝配置项总数' in text
    assert '配置存在性待核实' in text
