"""导出后的导航必须是工作簿内部跳转，不能被当作外部文件。"""
from zipfile import ZipFile
from xml.etree import ElementTree

import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import quote_sheetname

from dybot.superpowers.engine.qa_store import export_qa
from dybot.superpowers.engine.qa_workbook import build_workbook, _source_workbook
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.report_appendices import _rename_main


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
@pytest.mark.parametrize('inspection', [False, True])
def test_export_navigation_is_internal_after_save(tmp_path, module, inspection):
    result = export_qa(tmp_path, module, confirmed=True)
    template = load_template(module)
    book = load_workbook(result['path'])
    if inspection:
        _rename_main(book)
        book.save(result['path'])
        book.close()
        book = load_workbook(result['path'])
    try:
        main = book.worksheets[0]
        link_column = next(index for index, header in enumerate(template['layout']['headers'], 1)
                           if header in {'附件清单', '附件清单链接'})
        checked = 0
        for attachment in template['attachments']:
            name = attachment['name']
            rows = [row for row in range(template['layout']['header_row'] + 1, main.max_row + 1)
                    if main.cell(row, link_column).value == name]
            for row in rows:
                link = main.cell(row, link_column).hyperlink
                assert link.location == f'{quote_sheetname(name)}!B1'
                assert link.target is None
            navigation = next(cell for cell in book[name][1] if cell.value == '返回调研清单')
            if rows:
                assert navigation.hyperlink.location == (
                    f'{quote_sheetname(main.title)}!{get_column_letter(link_column)}{rows[0]}')
            else:
                # 总账角色页没有独立附件入口，保留模板已有的有效返回位置。
                assert navigation.hyperlink.location.startswith(f'{quote_sheetname(main.title)}!')
                address = navigation.hyperlink.location.rsplit('!', 1)[-1]
                assert main[address].value is not None
            assert navigation.hyperlink.target is None
            assert navigation.hyperlink.ref == navigation.coordinate
            checked += 1
        assert checked == len(template['attachments']) > 0
    finally:
        book.close()
    with ZipFile(result['path']) as archive:
        for name in archive.namelist():
            if name.startswith('xl/worksheets/') and name.endswith('.xml'):
                root = ElementTree.fromstring(archive.read(name))
                for link in root.findall('.//{*}hyperlink'):
                    if link.get('location'):
                        assert '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id' not in link.attrib


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
@pytest.mark.parametrize('inspection', [False, True])
def test_uploaded_template_page_cannot_restore_broken_return_link(tmp_path, module, inspection):
    template = load_template(module)
    source = _source_workbook(module)
    main = source.worksheets[0]
    column = next(index for index, title in enumerate(template['layout']['headers'], 1)
                  if title in {'附件清单', '附件清单链接'})
    attachment = next(item for item in template['attachments']
                      if any(main.cell(row, column).value == item['name']
                             for row in range(template['layout']['header_row'] + 1, main.max_row + 1)))
    name = attachment['name']
    row = next(row for row in range(template['layout']['header_row'] + 1, main.max_row + 1)
               if main.cell(row, column).value == name)
    navigation = next(cell for cell in source[name][1] if cell.value == '返回调研清单')
    coordinate = navigation.coordinate
    navigation.hyperlink = "#'不存在的旧调研清单'!A1"
    source[name]['B3'] = '保留上传内容'
    upload = tmp_path / 'upload.xlsx'
    source.save(upload)
    source.close()
    destination = tmp_path / 'answers.xlsx'
    build_workbook(destination, template, [], {'version_label': 'V001'}, uploaded_sheets=[dict(
        workbook_path=str(upload), source_sheet=name, sheet=name, question_ids=[],
        attachment_id='上传附件', import_id='测试导入', source_sha256='测试摘要', data_region='B3:B3')])
    book = load_workbook(destination)
    if inspection:
        _rename_main(book)
        book.save(destination)
        book.close()
        book = load_workbook(destination)
    try:
        link = book[name][coordinate].hyperlink
        assert link.target is None
        assert link.location == (
            f'{quote_sheetname(book.worksheets[0].title)}!{get_column_letter(column)}{row}')
        assert book[name]['B3'].value == '保留上传内容'
    finally:
        book.close()
