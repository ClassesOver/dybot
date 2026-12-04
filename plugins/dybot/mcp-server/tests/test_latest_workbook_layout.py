"""新版主表按表头读写，保留附件说明与重复字段的物理列。"""
import copy
import importlib.util
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_templates, qa_workbook

REFERENCES = Path(__file__).parents[2] / 'skills/module-research/references'


def current_template(module):
    template = qa_templates.load_template(module)
    source = load_workbook(REFERENCES / qa_workbook.SOURCE_WORKBOOKS[module])
    sheet = source.worksheets[0]
    header = template['layout']['header_row']
    by_id = {q['question_id']: q for q in template['questions']}
    questions = []
    for row in range(header + 1, sheet.max_row + 1):
        qid = sheet.cell(row, 4).value
        if not qid:
            continue
        old = copy.deepcopy(by_id.get(qid, {}))
        old.update(question_id=qid, row=row, rows=[row], question=sheet.cell(row, 5).value,
                   attachment_names=[], config_item=old.get('config_item', '配置'),
                   check_order=old.get('check_order', qid.rsplit('-', 1)[0]), attachment_instruction='')
        questions.append(old)
    template['questions'] = questions
    template['attachments'] = []
    template['layout']['headers'] = [sheet.cell(header, col).value for col in range(1, 11)]
    template['layout']['header_row'] = header
    source.close()
    return template


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_latest_status_and_answer_columns_preserve_attachment_requirement(tmp_path, module):
    template = current_template(module)
    q = next(q for q in template['questions'] if q['question_id'].endswith('03-1' if module == 'expense' else '003-1'))
    book = qa_workbook._make_book(template, [dict(question_id=q['question_id'], answer='确认答案',
        research_complete=False, attachments=[])], {})
    sheet = book.worksheets[0]
    assert sheet.cell(q['row'], 8).value == '必填'
    assert sheet.cell(q['row'], 9).value == '部分完成'
    assert sheet.cell(q['row'], 10).value == '确认答案'
    assert qa_workbook.status_column(template) == 9
    assert qa_workbook.answer_column(template) == 10
    book.close()


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_latest_numbered_row_reorder_keeps_j_answers(module):
    template = current_template(module)
    book = qa_workbook._make_book(template, [], {})
    registration = dict(baseline=qa_workbook.describe(book), revisions={}, completeness={}, metadata={'scope_id': 'test'})
    first, second = template['questions'][:2]
    sheet = book.worksheets[0]
    for column in range(4, 11):
        a, b = sheet.cell(first['row'], column).value, sheet.cell(second['row'], column).value
        sheet.cell(first['row'], column).value = b
        sheet.cell(second['row'], column).value = a
    sheet.cell(first['row'], 10, '第二题答案')
    answers, changes = qa_workbook.extract_candidates(book, template, registration)
    assert changes == []
    assert answers == [dict(question_id=second['question_id'], answer='第二题答案', research_complete=False, expected_revision=None)]
    book.close()


def test_previous_nine_column_workbook_is_rejected():
    template = current_template('expense')
    book = load_workbook(REFERENCES / qa_workbook.SOURCE_WORKBOOKS['expense'])
    book.worksheets[0].delete_cols(8)
    with pytest.raises(ValueError, match='最新版|表头'):
        qa_workbook.question_rows(book.worksheets[0], 2, template)
    book.close()


def test_duplicate_attachment_headers_keep_distinct_physical_columns():
    book = Workbook()
    sheet = book.active
    sheet.append(['序号', '核算类型 *', '公司', '核算类型 *'])
    row, columns = qa_workbook._attachment_header(sheet, ['序号', '核算类型 *', '公司', '核算类型 *'])
    assert row == 1
    assert list(columns.values()) == [1, 2, 3, 4]
    assert list(columns) == ['序号', '核算类型 *（B列）', '公司', '核算类型 *（D列）']


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_source_parser_uses_latest_j_answer_and_rejects_old_layout(tmp_path, module):
    template = qa_templates.load_template(module)
    script = REFERENCES.parent / 'scripts/research_sources.py'
    spec = importlib.util.spec_from_file_location('latest_sources', script)
    sources = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sources)
    book = load_workbook(REFERENCES / qa_workbook.SOURCE_WORKBOOKS[module])
    q = template['questions'][0]
    book.worksheets[0].cell(q['row'], 10, '当前列答案')
    path = tmp_path / '最新版.xlsx'
    book.save(path)
    result = sources.parse_xlsx(path, module)
    assert result['rows'][0]['conclusion'] == '当前列答案'
    assert result['rows'][0]['locator']['cells'] == [f'J{q["row"]}']
    book.worksheets[0].delete_cols(8)
    book.save(path)
    with pytest.raises(ValueError, match='最新版|表头'):
        sources.parse_xlsx(path, module)
    book.close()
