"""答卷回答区遵循发布模板的答案表头，不能按模块硬编码。"""
from pathlib import Path
import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from dybot.superpowers.engine.qa_store import commit_qa, export_qa
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.qa_workbook import answer_column, candidate_column, build_workbook
from dybot.superpowers.engine import qa_workbook


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_numbered_templates_keep_answer_in_column_j(module):
    template=load_template(module)
    assert answer_column(template)==10
    assert candidate_column(template)==10


@pytest.mark.parametrize('module,filename,main_sheet', [
    ('expense', '费用调研清单模板.xlsx', '调研清单'),
    ('general-ledger', '总账调研清单模板.xlsx', '调研清单'),
])
def test_export_starts_from_original_workbook_and_preserves_format(tmp_path, module, filename, main_sheet):
    references = Path(__file__).parents[2] / 'skills/module-research/references'
    source = load_workbook(references / filename)
    template = load_template(module)
    question = template['questions'][0]
    state = commit_qa(
        tmp_path, module, scope='甲院/本期', template_revision=template['revision'],
        answers=[dict(question_id=question['question_id'], answer='本期已确认', research_complete=True,
                      expected_revision=None)], batch_id='基于原始模板', confirmed=True,
    )

    exported = export_qa(tmp_path, module, confirmed=True)
    result = load_workbook(exported['path'])
    try:
        original_names = source.sheetnames
        assert result.sheetnames[:len(original_names)] == original_names
        for source_sheet in source.worksheets:
            result_sheet = result[source_sheet.title]
            assert set(map(str, source_sheet.merged_cells.ranges)) <= set(map(str, result_sheet.merged_cells.ranges))
            assert result_sheet.freeze_panes == source_sheet.freeze_panes
            assert result_sheet.page_setup.orientation == source_sheet.page_setup.orientation
            for column in range(1, source_sheet.max_column + 1):
                letter = get_column_letter(column)
                assert result_sheet.column_dimensions[letter].width == source_sheet.column_dimensions[letter].width
            for row in range(1, source_sheet.max_row + 1):
                assert result_sheet.row_dimensions[row].height == source_sheet.row_dimensions[row].height
                for column in range(1, source_sheet.max_column + 1):
                    assert qa_workbook._style_fingerprint(source, source_sheet.cell(row, column)) == \
                           qa_workbook._style_fingerprint(result, result_sheet.cell(row, column))
                    if not (source_sheet.title == main_sheet and row == question['row'] and
                            column in (9, answer_column(template))):
                        assert result_sheet.cell(row, column).value == source_sheet.cell(row, column).value
        assert result[main_sheet].cell(question['row'], answer_column(template)).value == '本期已确认'
        for attachment in template['attachments']:
            original_sheet = source[attachment['name']]
            result_sheet = result[attachment['name']]
            for row in range(1, original_sheet.max_row + 1):
                for column in range(1, original_sheet.max_column + 1):
                    assert result_sheet.cell(row, column).value == original_sheet.cell(row, column).value
        assert state['records'][0]['answer'] == '本期已确认'
    finally:
        source.close()
        result.close()


@pytest.mark.parametrize('module,filename', [
    ('expense', '费用调研清单模板.xlsx'),
    ('general-ledger', '总账调研清单模板.xlsx'),
])
def test_confirmed_attachment_values_follow_original_header_positions(tmp_path, module, filename):
    template = load_template(module)
    question = next(q for q in template['questions'] if q['attachment_names'])
    attachment = next(page for page in template['attachments'] if page['name'] in question['attachment_names'])
    source = load_workbook(Path(__file__).parents[2] / 'skills/module-research/references' / filename)
    original = source[attachment['name']]
    headers = {cell.value: cell for row in original for cell in row
               if cell.value in attachment['headers']}
    values = {header: f'确认字段{index}' for index, header in enumerate(attachment['headers'])}
    record = dict(question_id=question['question_id'], answer='已确认', research_complete=True,
                  attachments=[dict(reference='材料.txt', sha256='test', requirements=['已确认要求'],
                                    details=[dict(sheet=attachment['name'], rows=[values])])])
    path = tmp_path / '字段对齐.xlsx'
    build_workbook(path, template, [record], {})
    result = load_workbook(path)
    try:
        detail = result[attachment['name']]
        for header, cell in headers.items():
            detail_row = next(row for row in range(1, detail.max_row + 1)
                              if detail.cell(row, headers[attachment['headers'][0]].column).value == values[attachment['headers'][0]])
            assert detail.cell(detail_row, cell.column).value == values[header]
            assert detail.cell(cell.row, cell.column).value == header
        registration = dict(baseline=qa_workbook.describe(result), revisions={}, completeness={},
                            metadata={'scope_id': 'test'})
        first_header = next(iter(headers.values()))
        detail.cell(first_header.row, first_header.column, '篡改原表头')
        with pytest.raises(ValueError, match='表头'):
            qa_workbook.extract_candidates(result, template, registration)
    finally:
        source.close()
        result.close()



@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_previous_nine_column_snapshot_is_rejected(tmp_path, module):
    template = load_template(module)
    book = qa_workbook._make_book(template, [], {})
    book.worksheets[0].delete_cols(8)
    path = tmp_path / '旧九列答卷.xlsx'
    book.save(path)
    baseline = qa_workbook.describe(book)
    book.close()
    with pytest.raises(ValueError, match='最新版|表头'):
        qa_workbook.verify_snapshot(path, template, [], {}, registered_baseline=baseline)
