"""导航修复不得使原始已登记答卷失效，也不得放过实际内容变更。"""
from copy import deepcopy

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import qa_workbook
from dybot.superpowers.engine.qa_templates import load_template


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
@pytest.mark.parametrize('damage', [None, 'answer', 'link', 'tooltip', 'attachment'])
def test_registered_workbook_before_navigation_fix_remains_readable(tmp_path, monkeypatch, module, damage):
    template = load_template(module)
    metadata = {'version_label': 'V001'}
    path = tmp_path / 'answers.xlsx'
    with monkeypatch.context() as legacy:
        legacy.setattr(qa_workbook, '_repair_navigation_links', lambda book, template: None)
        baseline = qa_workbook.build_workbook(path, template, [], metadata, uploaded_sheets=[])
    snapshot = {'bindings': [], 'sheets': [], 'sheet_order': [p['name'] for p in baseline],
                'mapping': deepcopy(next(p for p in baseline if p['name'] == qa_workbook.ATTACHMENTS_SHEET))}
    book = load_workbook(path)
    try:
        main = book.worksheets[0]
        cell = next(c for row in main for c in row if c.hyperlink)
        if damage == 'answer':
            main.cell(template['questions'][0]['row'], qa_workbook.answer_column(template), '未经确认的新答案')
        elif damage == 'link':
            cell.hyperlink.location = "'不存在的附件'!A1"
        elif damage == 'tooltip':
            cell.hyperlink.tooltip = '保存后擅改的提示'
        elif damage == 'attachment':
            book[template['attachments'][0]['name']]['B3'] = '未经确认的附件内容'
        if damage:
            book.save(path)
    finally:
        book.close()
    original = path.read_bytes()
    if damage:
        with pytest.raises(ValueError, match='不一致'):
            qa_workbook.verify_snapshot(path, template, [], metadata, baseline, snapshot)
    else:
        assert qa_workbook.verify_snapshot(path, template, [], metadata, baseline, snapshot) == baseline
    assert path.read_bytes() == original


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_navigation_repair_preserves_existing_display_attributes(module):
    template = load_template(module)
    book = qa_workbook._source_workbook(module)
    try:
        before = {(s.title, c.coordinate): (c.hyperlink.tooltip, c.hyperlink.display)
                  for s in book for row in s for c in row if c.hyperlink}
        qa_workbook._repair_navigation_links(book, template)
        for (sheet, cell), expected in before.items():
            link = book[sheet][cell].hyperlink
            assert (link.tooltip, link.display) == expected
    finally:
        book.close()
