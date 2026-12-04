"""导入诊断区分登记缺失和损坏，编辑器格式变化不改变隐藏关联语义。"""
from copy import copy
from pathlib import Path

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import qa_imports, qa_store, qa_workbook
from template_qa_helpers import save_answers


def test_editor_format_changes_keep_seven_answers_as_unconfirmed_candidates(tmp_path):
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    path = Path(exported['path'])
    book = load_workbook(path)
    for row in range(3, 10):
        book.worksheets[0].cell(row, 10, f'第{row - 2}题已填写的回答')
    for name in (qa_workbook.LINKS_SHEET, qa_workbook.META_SHEET):
        sheet = book[name]
        sheet.sheet_state = 'hidden'
        sheet.row_dimensions[1].height = 15
        for cell in sheet[1]:
            font = copy(cell.font)
            font.name = 'Arial'
            cell.font = font
    book.save(path)
    book.close()
    original = path.read_bytes()

    imported = qa_imports.import_upload(tmp_path, path, module='expense')

    assert len(imported['answers']) == 7
    assert imported['answers'][0]['answer'] == '第1题已填写的回答'
    assert imported['answers'][-1]['question_id'] == 'DY-EXP-03-1'
    assert imported['can_write_confirmed'] is False
    assert qa_store.read_qa(tmp_path, 'expense')['confirmed_count'] == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize('change', ['content', 'merge', 'hyperlink'])
def test_hidden_links_still_reject_semantic_changes(tmp_path, change):
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    path = Path(exported['path'])
    book = load_workbook(path)
    sheet = book[qa_workbook.LINKS_SHEET]
    if change == 'content':
        sheet['A1'] = '修改的关联字段'
    elif change == 'merge':
        sheet.merge_cells('A2:B2')
    else:
        sheet['A1'].hyperlink = 'https://example.org/changed'
    book.save(path)
    book.close()
    with pytest.raises(ValueError, match='隐藏关联'):
        qa_imports.import_upload(tmp_path, path, module='expense')


@pytest.mark.parametrize('damage', ['missing', 'json', 'encoding'])
def test_export_registration_error_identifies_file_and_failure(tmp_path, damage):
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    path = Path(exported['path'])
    book, metadata = qa_workbook.metadata_from(path)
    book.close()
    registry = qa_store._base(tmp_path, 'expense') / 'exports' / (metadata['export_id'] + '.json')
    if damage == 'missing':
        registry.unlink()
    elif damage == 'json':
        registry.write_text('{"data":', encoding='utf-8')
    else:
        registry.write_bytes(b'\xff\xfe')
    original = path.read_bytes()
    with pytest.raises(ValueError) as caught:
        qa_imports.import_upload(tmp_path, path, module='expense')
    message = str(caught.value)
    assert registry.relative_to(tmp_path).as_posix() in message
    assert {'missing': '缺失', 'json': 'JSON', 'encoding': '编码'}[damage] in message
    if damage == 'missing':
        assert '损坏' not in message
    assert not (tmp_path / '.dy_superpowers/research-imports').exists()
    assert path.read_bytes() == original


def test_formal_version_missing_manifest_identifies_version_directory(tmp_path):
    saved = save_answers(tmp_path, count=7, complete=False)
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    manifest = Path(saved['path']).with_name('manifest.json')
    manifest.unlink()
    with pytest.raises(ValueError) as caught:
        qa_imports.import_upload(tmp_path, exported['path'], module='expense')
    message = str(caught.value)
    assert '缺失' in message and '损坏' not in message
    assert manifest.relative_to(tmp_path).as_posix() in message
