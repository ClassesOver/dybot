"""模板答卷的构建、内容基线与只读候选提取。"""

import json
import io
import zipfile
from copy import copy
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from xml.etree.ElementTree import tostring

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.cell import quote_sheetname
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.print_settings import PrintArea


META_SHEET = '_dy_qa'
LINKS_SHEET = '_dy_links'
MATERIALS_SHEET = '已确认材料'
ATTACHMENTS_SHEET = '_dy_attachments'
MATERIAL_HEADERS = ('配置项', '调研问题', '材料名称', '已确认要求')
SOURCE_WORKBOOKS = {
    'expense': '费用调研清单模板.xlsx',
    'general-ledger': '总账调研清单模板.xlsx',
}


def answer_column(template):
    return template['layout']['headers'].index('答案') + 1


def status_column(template):
    return template['layout']['headers'].index('状态') + 1


def question_column(template):
    return template['layout']['headers'].index('调研问题编号') + 1


def validate_question_headers(sheet, header_row, template):
    expected = template['layout']['headers']
    actual = [sheet.cell(header_row, col).value for col in range(1, len(expected) + 1)]
    if actual != expected:
        raise ValueError('答卷表头与指定修订模板不一致')


def candidate_column(template):
    return answer_column(template)


def _text_cell(sheet, row, column, value):
    cell = sheet.cell(row, column, value)
    if isinstance(value, str):
        cell.data_type = 's'
    return cell


def _source_workbook(module):
    try:
        filename = SOURCE_WORKBOOKS[module]
    except KeyError as exc:
        raise ValueError(f'未知调研模板模块：{module}') from exc
    plugin_root = Path(__file__).resolve().parents[3] / 'plugins' / 'dybot'
    path = plugin_root / 'skills' / 'module-research' / 'references' / filename
    if not path.is_file():
        raise RuntimeError(f'原始调研工作簿未随插件打包：{filename}')
    try:
        return load_workbook(path)
    except Exception as exc:
        raise ValueError(f'原始调研工作簿无法读取：{filename}') from exc


def _copy_style(source, target):
    if source.has_style and not target.has_style:
        target._style = copy(source._style)


def attachment_columns(sheet, headers):
    """保留重复表头的物理列身份；只有重复字段使用列字母消歧。"""
    for row in sheet.iter_rows():
        cells = [cell for cell in row if cell.value is not None]
        if [cell.value for cell in cells] == headers:
            return row[0].row, [dict(column=cell.column, header=cell.value,
                key=(f'{cell.value}（{get_column_letter(cell.column)}列）'
                     if headers.count(cell.value) > 1 else cell.value)) for cell in cells]
    raise ValueError(f'原始附件页缺少登记表头：{sheet.title}')


def _attachment_header(sheet, headers):
    row, columns = attachment_columns(sheet, headers)
    return row, {column['key']: column['column'] for column in columns}


def question_rows(sheet, header_row, template):
    """固定题号决定归属，拒绝缺失、重复或未知编号。"""
    validate_question_headers(sheet, header_row, template)
    if '调研问题编号' not in template['layout']['headers']:
        # 最早的归并模板没有独立题号列，只能按历史登记行和原题严格识别。
        rows = {}
        text_column = template['layout']['headers'].index('调研问题（按配置项归并）') + 1
        for question in template['questions']:
            row = question['row']
            if (sheet.cell(row, 1).value != question['check_order']
                    or sheet.cell(row, text_column).value != question['question']):
                raise ValueError('历史归并模板题目结构不匹配，无法唯一对应')
            rows[question['question_id']] = row
        return rows
    qid_column = question_column(template)
    question_text_column = template['layout']['headers'].index('调研问题') + 1
    column = answer_column(template)
    expected = {question['question_id'] for question in template['questions']}
    rows = {}
    for row in range(header_row + 1, sheet.max_row + 1):
        qid = sheet.cell(row, qid_column).value
        if qid is None and sheet.cell(row, question_text_column).value is None and sheet.cell(row, column).value is None:
            continue
        if qid is None:
            raise ValueError(f'调研问题编号缺失：第 {row} 行')
        if qid in rows:
            raise ValueError(f'调研问题编号重复：{qid}')
        if qid not in expected:
            raise ValueError(f'未知或空调研问题编号：{qid}')
        rows[qid] = row
    if set(rows) != expected:
        raise ValueError('调研问题编号缺失')
    return rows


def _make_book(template, records, metadata, *, repair_navigation=True):
    book = _source_workbook(template['module'])
    book.active = 0
    sheet = book.worksheets[0]
    column = answer_column(template)
    header_row = template['layout']['header_row']
    by_id = {record['question_id']: record for record in records}
    rows_by_id = question_rows(sheet, header_row, template)
    links = []
    for question in template['questions']:
        row = rows_by_id[question['question_id']]
        record = by_id.get(question['question_id'])
        if record:
            _text_cell(sheet, row, column, record['answer'])
            _text_cell(sheet, row, status_column(template), '已完成' if record['research_complete'] else '部分完成')
        else:
            sheet.cell(row, column).value = None
    for attachment in template['attachments']:
        detail = book[attachment['name']]
        # 字段明细直接写回原模板数据区，不能把示例行或自定义扩展列当成答案。
        linked = []
        for question in template['questions']:
            if attachment['name'] not in question['attachment_names']:
                continue
            for bound in by_id.get(question['question_id'], {}).get('attachments', []):
                rows = [row for page in bound.get('details', []) if page['sheet'] == attachment['name'] for row in page['rows']]
                if rows:
                    linked.extend((question, bound, row, '\n'.join(bound['requirements'])) for row in rows)
                else:
                    linked.extend((question, bound, {}, requirement) for requirement in bound['requirements'])
        if linked:
            detail_header_row, columns = _attachment_header(detail, attachment['headers'])
            detail_start = detail_header_row + 1
            data_end = max(detail.max_row, detail_start + len(linked) - 1)
            # 清掉原模板中的示例数据，保留其行高、样式、合并和链接。
            for detail_row in range(detail_start, data_end + 1):
                for col in columns.values():
                    detail.cell(detail_row, col).value = None
            source_style_row = min(detail.max_row, detail_start)
            for detail_row, (question, bound, values, requirement) in enumerate(linked, detail_start):
                if detail_row > detail.max_row:
                    detail.insert_rows(detail_row)
                    for col in range(1, detail.max_column + 1):
                        _copy_style(detail.cell(source_style_row, col), detail.cell(detail_row, col))
                for header, col in columns.items():
                    _copy_style(detail.cell(source_style_row, col), detail.cell(detail_row, col))
                    _text_cell(detail, detail_row, col, None if values.get(header) == '' else values.get(header))
                links.append((attachment['name'], detail_row, question['question_id'], bound['reference'], bound['sha256']))
    if repair_navigation:
        if repair_navigation == 'legacy-display':
            _repair_navigation_links(book, template, legacy_display_only=True)
        else:
            _repair_navigation_links(book, template)
    # 通用页覆盖全部确认绑定，包括没有模板附件页的问题。
    materials = book.create_sheet(MATERIALS_SHEET)
    for col, header in enumerate(MATERIAL_HEADERS, 1):
        _text_cell(materials, 1, col, header)
        materials.column_dimensions[get_column_letter(col)].width = 40
    material_row = 2
    for record in records:
        question = next(q for q in template['questions'] if q['question_id'] == record['question_id'])
        for bound in record['attachments']:
            for requirement in bound['requirements']:
                for col, value in enumerate((question['config_item'], question['question'], Path(bound['reference']).name, requirement), 1):
                    _text_cell(materials, material_row, col, value)
                links.append((MATERIALS_SHEET, material_row, record['question_id'], bound['reference'], bound['sha256']))
                material_row += 1
    mapping = book.create_sheet(LINKS_SHEET)
    for row, values in enumerate([('sheet', 'row', 'question_id', 'reference', 'sha256'), *links], 1):
        for col, value in enumerate(values, 1):
            _text_cell(mapping, row, col, value)
    mapping.sheet_state = 'veryHidden'
    meta = book.create_sheet(META_SHEET)
    _text_cell(meta, 1, 1, json.dumps(metadata, ensure_ascii=False, sort_keys=True))
    meta.sheet_state = 'veryHidden'
    return book


def _repair_navigation_links(book, template, *, legacy_display_only=False):
    """按当前主表登记重新生成附件页导航，修复旧模板残留的表名和行号。"""
    main = book.worksheets[0]
    headers = template['layout']['headers']
    link_column = next((index for index, header in enumerate(headers, 1)
                        if header in {'附件清单', '附件清单链接'}), None)
    if link_column is None:
        return False
    changed = False
    rows_by_id = question_rows(main, template['layout']['header_row'], template)
    attachment_rows = {}
    forward_rows = {}
    for question in template['questions']:
        row = rows_by_id[question['question_id']]
        names = question['attachment_names']
        for name in names:
            attachment_rows.setdefault(name, []).append(row)
        cell = main.cell(row, link_column)
        link = cell.hyperlink
        reference = (link.location or link.target or '').lstrip('#') if link else ''
        linked_name = reference.rsplit('!', 1)[0]
        if linked_name.startswith("'") and linked_name.endswith("'"):
            linked_name = linked_name[1:-1].replace("''", "'")
        name = (linked_name if linked_name in names else cell.value if cell.value in names
                else names[0] if len(names) == 1 else None)
        if name:
            forward_rows.setdefault(name, []).append(row)
    if legacy_display_only:
        # 仅用于严格重建旧登记：旧算法漏掉显示名与实际页名不同的附件。
        attachment_rows = {attachment['name']: [row for row in
            range(template['layout']['header_row'] + 1, main.max_row + 1)
            if main.cell(row, link_column).value == attachment['name']]
            for attachment in template['attachments']}
        forward_rows = attachment_rows
    elif ATTACHMENTS_SHEET in book:
        # 新增或追加的上传页会有版本别名，返回位置以正式题号绑定为准。
        bound_rows = {}
        for _, qid, name, *_ in book[ATTACHMENTS_SHEET].iter_rows(min_row=2, values_only=True):
            if qid in rows_by_id:
                bound_rows.setdefault(name, []).append(rows_by_id[qid])
        attachment_rows.update(bound_rows)
    for name, rows in attachment_rows.items():
        if name not in book.sheetnames:
            continue
        if not rows:
            continue
        target = f'{quote_sheetname(name)}!B1'
        for row in forward_rows.get(name, []):
            cell = main.cell(row, link_column)
            old = cell.hyperlink
            changed |= old is None or old.target is not None or old.location != target or old.ref != cell.coordinate
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=target,
                tooltip=old.tooltip if old else None, display=old.display if old else None)
        sheet = book[name]
        header = next((cell for cell in sheet[1] if cell.value == '返回调研清单'), None)
        if header:
            old = header.hyperlink
            target = f'{quote_sheetname(main.title)}!{get_column_letter(link_column)}{min(rows)}'
            changed |= old is None or old.target is not None or old.location != target or old.ref != header.coordinate
            header.hyperlink = Hyperlink(ref=header.coordinate,
                location=target,
                tooltip=old.tooltip if old else None, display=old.display if old else None)
    return changed


def _copy_uploaded_sheet(source, book, title):
    """跨工作簿复制用户上传页，不能复用源工作簿的样式索引。"""
    index = book.sheetnames.index(title) if title in book.sheetnames else len(book.worksheets)
    if title in book.sheetnames:
        del book[title]
    target = book.create_sheet(title, index)
    for row in source:
        for cell in row:
            dest = target.cell(cell.row, cell.column, cell.value)
            dest.data_type = cell.data_type
            for attr in ('font', 'fill', 'border', 'alignment', 'protection'):
                setattr(dest, attr, copy(getattr(cell, attr)))
            dest.number_format = cell.number_format
            dest.hyperlink = copy(cell.hyperlink)
            dest.comment = copy(cell.comment)
    for key, dimension in source.row_dimensions.items():
        target.row_dimensions[key] = copy(dimension)
        target.row_dimensions[key].parent = target
        _copy_dimension_style(dimension, target.row_dimensions[key])
    for key, dimension in source.column_dimensions.items():
        target.column_dimensions[key] = copy(dimension)
        target.column_dimensions[key].parent = target
        _copy_dimension_style(dimension, target.column_dimensions[key])
    for region in source.merged_cells.ranges:
        target.merge_cells(str(region))
    for attr in ('sheet_format', 'sheet_properties', 'page_margins', 'page_setup', 'print_options'):
        setattr(target, attr, copy(getattr(source, attr)))
    target.freeze_panes = source.freeze_panes
    if source.print_area:
        target.print_area = [str(region) for region in PrintArea.from_string(source.print_area).ranges]
    target.sheet_state = source.sheet_state
    return target


def _copy_dimension_style(source, target):
    # 行列样式中的索引也属于原工作簿，须逐组件登记到新工作簿。
    target._style = None
    if source.has_style:
        for attr in ('font', 'fill', 'border', 'alignment', 'protection', 'number_format', 'quotePrefix', 'pivotButton'):
            setattr(target, attr, copy(getattr(source, attr)))


def _attachment_mapping(entries, metadata):
    return [['attachment_id', 'question_id', 'sheet', 'data_region', 'source_sha256', 'version', 'import_id'],
            *[[entry['attachment_id'], qid, entry['sheet'], entry['data_region'], entry['source_sha256'],
               metadata.get('version_label'), entry['import_id']] for entry in entries for qid in entry['question_ids']]]


def build_workbook(path, template, records, metadata, uploaded_sheets=None):
    """写入一个新工作簿并返回语义基线，不使用不可编辑的整文件摘要。"""
    book = _make_book(template, records, metadata)
    if uploaded_sheets is not None:
        mapping = book.create_sheet(ATTACHMENTS_SHEET)
        for row in _attachment_mapping(uploaded_sheets, metadata):
            mapping.append(row)
        for entry in uploaded_sheets:
            if entry['sheet'] in (book.worksheets[0].title, META_SHEET, LINKS_SHEET, MATERIALS_SHEET, ATTACHMENTS_SHEET):
                raise ValueError('附件不得覆盖答卷或系统工作表')
            raw = Path(entry['workbook_path']).read_bytes()
            if entry.get('workbook_sha256') and sha256(raw).hexdigest() != entry['workbook_sha256']:
                raise ValueError('上传工作簿摘要变化，拒绝发布')
            source = _load(io.BytesIO(raw))
            try:
                _copy_uploaded_sheet(source[entry['source_sheet']], book, entry['sheet'])
            finally:
                source.close()
        mapping.sheet_state = 'veryHidden'
        # 上传的同名附件页会覆盖模板页，须在覆盖完成后重建本工作簿导航。
        _repair_navigation_links(book, template)
    book.save(path)
    return describe(_load(path))


def _json_scalar(value):
    if isinstance(value, timedelta):
        # Excel 累计时长保留为 ISO 8601 duration，避免超过24小时被误当时刻。
        sign = '-' if value < timedelta(0) else ''
        span = abs(value)
        hours, seconds = divmod(span.seconds, 3600)
        minutes, seconds = divmod(seconds, 60)
        fraction = f'.{span.microseconds:06d}'.rstrip('0') if span.microseconds else ''
        return f'{sign}P{span.days}DT{hours}H{minutes}M{seconds}{fraction}S'
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return value


def _style_fingerprint(book, cell):
    style = cell._style
    if style is None:
        font_id = fill_id = border_id = alignment_id = protection_id = 0
        pivot_button = quote_prefix = False
    else:
        font_id, fill_id, border_id = style.fontId, style.fillId, style.borderId
        alignment_id, protection_id = style.alignmentId, style.protectionId
        pivot_button, quote_prefix = bool(style.pivotButton), bool(style.quotePrefix)
    components = (
        book._fonts[font_id], book._fills[fill_id], book._borders[border_id],
        book._alignments[alignment_id], cell.number_format,
        book._protections[protection_id], pivot_button, quote_prefix,
    )
    result = []
    for index, component in enumerate(components):
        if isinstance(component, str) or isinstance(component, (bool, int)):
            raw = str(component).encode('utf-8')
        elif index == 3:
            values = (component.horizontal or 'general', component.vertical or 'bottom',
                      component.textRotation or 0, bool(component.wrapText),
                      bool(component.shrinkToFit), component.indent or 0,
                      component.relativeIndent or 0, component.justifyLastLine,
                      component.readingOrder or 0)
            raw = repr(values).encode('utf-8')
        else:
            raw = tostring(component.to_tree(), encoding='utf-8')
        result.append(sha256(raw).hexdigest())
    return result


def describe(book):
    pages = []
    for sheet in book.worksheets:
        style_cache = {}
        def fingerprint(cell):
            style = cell._style
            if style not in style_cache:
                style_cache[style] = _style_fingerprint(book, cell)
            return style_cache[style]
        pages.append({'name': sheet.title,
             'merges': sorted(str(merge) for merge in sheet.merged_cells.ranges),
             'hyperlinks': {cell.coordinate: [cell.hyperlink.target, cell.hyperlink.location, cell.hyperlink.tooltip, cell.hyperlink.display]
                            for row in sheet for cell in row if cell.hyperlink},
             'styles': [[fingerprint(cell) for cell in row] for row in sheet.iter_rows()],
             'widths': {key: dimension.width for key, dimension in sheet.column_dimensions.items()},
             'heights': {str(key): dimension.height for key, dimension in sheet.row_dimensions.items()
                         if dimension.height is not None},
             'dimension_styles': {
                 'rows': {str(key): fingerprint(dimension) for key, dimension in sheet.row_dimensions.items() if dimension.has_style},
                 'columns': {key: fingerprint(dimension) for key, dimension in sheet.column_dimensions.items() if dimension.has_style}},
             'freeze_panes': str(sheet.freeze_panes) if sheet.freeze_panes else None,
             'print_area': str(sheet.print_area) if sheet.print_area else None,
             'state': sheet.sheet_state,
             'rows': [[_json_scalar(cell.value) for cell in row] for row in sheet.iter_rows()]})
    return pages


MAX_WORKBOOK_ZIP_ENTRIES = 200
MAX_WORKBOOK_UNPACKED_BYTES = 32 * 1024 * 1024


def _validate_xlsx_archive(source):
    pos = source.tell() if hasattr(source, 'tell') and hasattr(source, 'seek') else None
    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_WORKBOOK_ZIP_ENTRIES or sum(info.file_size for info in entries) > MAX_WORKBOOK_UNPACKED_BYTES:
                raise ValueError('答卷压缩结构或解压体积超出安全上限')
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('答卷无法读取或格式损坏') from exc
    finally:
        if pos is not None:
            source.seek(pos)


def _load(path):
    _validate_xlsx_archive(path)
    try:
        return load_workbook(path, data_only=False)
    except Exception as exc:
        raise ValueError('答卷无法读取或格式损坏') from exc


def _legacy_baseline(baseline):
    return bool(baseline) and all(set(page) == {'name', 'merges', 'rows'} for page in baseline)


def _baseline_shape(pages, baseline):
    if baseline and 'dimension_styles' not in baseline[0]:
        return [{key: value for key, value in page.items() if key != 'dimension_styles'} for page in pages]
    return pages


def verify_snapshot(path, template, records, metadata, registered_baseline=None, attachment_snapshot=None, answer_conflicts=None):
    """不可变答卷必须与同版机器记忆完全一致。"""
    book = _load(path)
    validate_question_headers(book.worksheets[0], template['layout']['header_row'], template)
    actual = _baseline_shape(describe(book), registered_baseline)
    original_baseline = registered_baseline
    if answer_conflicts is not None:
        from copy import deepcopy
        registered_baseline = deepcopy(registered_baseline)
        by_id = {r['question_id']: r for r in records}
        sheet = book.worksheets[0]
        column = answer_column(template)
        for question in template['questions']:
            record = by_id.get(question['question_id'])
            expected = record['answer'] if record else None
            cell = sheet.cell(question['row'], column)
            if cell.value != expected:
                if cell.data_type not in ('s', 'inlineStr', 'n') or (cell.value is not None and not isinstance(cell.value, str)):
                    raise ValueError('答案单元格不是可恢复文本')
                answer_conflicts.append(dict(question_id=question['question_id'],
                    memory_answer=expected, workbook_answer=cell.value))
                cell.value = expected
                if registered_baseline:
                    rows = registered_baseline[0]['rows']
                    row = question['row'] - 1
                    if row < len(rows) and column <= len(rows[row]):
                        rows[row][column - 1] = expected
        if answer_conflicts:
            actual = _baseline_shape(describe(book), registered_baseline)
    from .qa_templates import load_template
    if template['revision'] != load_template(template['module'])['revision']:
        # 历史登记基线已由存储层校验摘要；不能用最新底稿重建旧版样式或示例。
        if _legacy_baseline(registered_baseline):
            actual = [{key: page[key] for key in ('name', 'merges', 'rows')} for page in actual]
        valid = bool(registered_baseline) and actual == registered_baseline
        try:
            valid = valid and json.loads(book[META_SHEET]['A1'].value) == metadata
            rows = question_rows(book.worksheets[0], template['layout']['header_row'], template)
            by_id = {record['question_id']: record for record in records}
            valid = valid and len(by_id) == len(records) and set(by_id) <= set(rows)
            for qid, row in rows.items():
                record = by_id.get(qid)
                valid = valid and book.worksheets[0].cell(row, answer_column(template)).value == (record['answer'] if record else None)
                if '状态' in template['layout']['headers'] and record:
                    status = '已完成' if record['research_complete'] else '部分完成'
                    valid = valid and book.worksheets[0].cell(row, status_column(template)).value == status
            questions = {q['question_id']: q for q in template['questions']}
            materials = [list(MATERIAL_HEADERS)]
            expected_links = set()
            for record in records:
                question = questions[record['question_id']]
                for bound in record.get('attachments', []):
                    expected_links.add((record['question_id'], bound['reference'], bound['sha256']))
                    materials.extend([question['config_item'], question['question'], Path(bound['reference']).name, requirement]
                                     for requirement in bound['requirements'])
            valid = valid and list(map(list, book[MATERIALS_SHEET].values)) == materials
            links = list(book[LINKS_SHEET].values)
            actual_links = {(row[2], row[3], row[4]) for row in links[1:]}
            valid = (valid and actual_links == expected_links
                     and list(links[0]) == ['sheet', 'row', 'question_id', 'reference', 'sha256'])
            if attachment_snapshot is not None:
                mapping = attachment_snapshot['mapping']
                valid = (valid and mapping['name'] == ATTACHMENTS_SHEET and mapping['state'] == 'veryHidden'
                         and mapping['rows'] == _attachment_mapping(attachment_snapshot['bindings'], metadata)
                         and book.sheetnames == attachment_snapshot['sheet_order'])
                snapshots = {page['name']: page for page in actual}
                valid = valid and all(snapshots.get(page['name']) == page
                    for page in [mapping, *attachment_snapshot['sheets']])
        except (KeyError, TypeError, ValueError):
            valid = False
        book.close()
        if not valid:
            raise ValueError('历史答卷与登记基线、答案记忆或附件快照不一致')
        return original_baseline if answer_conflicts else actual
    if attachment_snapshot is not None:
        mapping = attachment_snapshot['mapping']
        if (mapping['name'] != ATTACHMENTS_SHEET or mapping['state'] != 'veryHidden'
                or mapping['rows'] != _attachment_mapping(attachment_snapshot['bindings'], metadata)):
            raise ValueError('上传附件隐藏映射与确认绑定不一致')
        if actual != registered_baseline or book.sheetnames != attachment_snapshot['sheet_order']:
            raise ValueError('同版本答卷与上传附件快照不一致')
        # 旧答卷保留登记时的导航；只兼容已知导航生成差异，不放宽登记基线或附件校验。
        for repair_navigation in (True, False, 'legacy-display'):
            rebuilt = _make_book(template, records, metadata, repair_navigation=repair_navigation)
            try:
                expected = describe(rebuilt)
            finally:
                rebuilt.close()
            uploaded = {page['name']: page for page in attachment_snapshot['sheets']}
            expected = [uploaded.pop(page['name'], page) for page in expected]
            expected.append(attachment_snapshot['mapping'])
            expected.extend(uploaded.values())
            if actual == expected:
                return original_baseline if answer_conflicts else actual
        raise ValueError('同版本答卷与上传附件快照不一致')
    if _legacy_baseline(registered_baseline):
        # 旧版本已经过存储层的文件摘要与登记校验，不用新底稿重建历史版式。
        actual = [{key: page[key] for key in ('name', 'merges', 'rows')} for page in actual]
        column = answer_column(template)
        sheet = book.worksheets[0]
        by_id = {record['question_id']: record for record in records}
        try:
            valid = (actual == registered_baseline and sheet.title == '调研清单'
                     and sheet.cell(template['layout']['header_row'], column).value == '已确认答案'
                     and json.loads(book[META_SHEET]['A1'].value) == metadata)
            for question in template['questions']:
                record = by_id.get(question['question_id'])
                status = ('已完成' if record['research_complete'] else '部分完成') if record else '未回答'
                row = question['row']
                valid = (valid and sheet.cell(row, column).value == (record['answer'] if record else None)
                         and sheet.cell(row, column + 2).value == status)
        except (KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError('同版本答卷与记忆内容不一致')
        return original_baseline if answer_conflicts else actual
    if actual != _baseline_shape(describe(_make_book(template, records, metadata)), registered_baseline):
        raise ValueError('同版本答卷与记忆内容不一致')
    if answer_conflicts and actual != registered_baseline:
        raise ValueError('QA 工作簿登记与记忆不一致')
    return original_baseline if answer_conflicts else actual


def metadata_from(path):
    book = _load(path)
    from .report_appendices import reject_inspection_workbook
    reject_inspection_workbook(book)
    try:
        metadata = json.loads(book[META_SHEET]['A1'].value)
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError('拒绝旧格式或缺少登记元数据的答卷') from exc
    if not isinstance(metadata, dict):
        raise ValueError('答卷元数据格式无效')
    return book, metadata


def _value(rows, row, column):
    return rows[row - 1][column - 1] if row <= len(rows) and column <= len(rows[row - 1]) else None


def extract_candidates(book, template, registration):
    """只提取允许编辑的本轮栏和附件候选，不确认、不写磁盘。"""
    validate_question_headers(book.worksheets[0], template['layout']['header_row'], template)
    baseline = registration['baseline']
    actual = _baseline_shape(describe(book), baseline)
    if _legacy_baseline(baseline):
        actual = [{key: page[key] for key in ('name', 'merges', 'rows')} for page in actual]
    if [sheet['name'] for sheet in actual] != [sheet['name'] for sheet in baseline]:
        raise ValueError('答卷工作表被修改')
    for sheet in book:
        for row in sheet:
            if any(cell.data_type == 'f' for cell in row):
                raise ValueError('答卷不接受公式，请填写明确文本')
    headers = baseline[0]['rows'][template['layout']['header_row'] - 1]
    candidate_col = headers.index('本轮补充或修订') + 1 if '本轮补充或修订' in headers else answer_column(template)
    questions_by_row = {question['row']: question for question in template['questions']}
    if '调研问题编号' in headers:
        uploaded_rows = question_rows(book.worksheets[0], template['layout']['header_row'], template)
        first_col = question_column(template) - 1
        last_col = answer_column(template)
        numbered_values = {qid: list(actual[0]['rows'][row - 1][first_col:last_col]) for qid, row in uploaded_rows.items()}
        for question in template['questions']:
            actual[0]['rows'][question['row'] - 1][first_col:last_col] = numbered_values[question['question_id']]
    question_ids = {question['question_id'] for question in template['questions']}
    original_links = next(page for page in baseline if page['name'] == LINKS_SHEET)
    current_links = next(page for page in actual if page['name'] == LINKS_SHEET)
    # 编辑器另存可能调整字体、行高和隐藏级别；候选导入只核对关联内容与结构。
    if any(original_links.get(key) != current_links.get(key) for key in ('name', 'rows', 'merges', 'hyperlinks')):
        raise ValueError('答卷隐藏关联被修改')
    bindings = {(row[0], row[1]): row[2] for row in original_links['rows'][1:]}
    uploaded_bindings = {}
    mapping = next((page for page in baseline if page['name'] == ATTACHMENTS_SHEET), None)
    if mapping:
        for _, qid, sheet, region, *_ in mapping['rows'][1:]:
            left, top, right, bottom = range_boundaries(region)
            for row in range(top, bottom + 1):
                for col in range(left, right + 1):
                    owners = uploaded_bindings.setdefault((sheet, row, col), [])
                    if qid in question_ids and qid not in owners:
                        owners.append(qid)
    attachment_headers = {page['name']: page['headers'] for page in template['attachments']}
    answers, changes = [], []
    for index, (current, original) in enumerate(zip(actual, baseline, strict=True)):
        if current['merges'] != original['merges']:
            raise ValueError('答卷合并结构被修改')
        detail_header_row = 1
        if current['name'] in attachment_headers:
            headers = attachment_headers[current['name']]
            detail_header_row = next(row for row, values in enumerate(original['rows'], 1)
                                     if all(header in values for header in headers))
        max_row = max(len(current['rows']), len(original['rows']))
        max_col = max(max(map(len, current['rows']), default=0), max(map(len, original['rows']), default=0))
        for row in range(1, max_row + 1):
            for col in range(1, max_col + 1):
                value = _value(current['rows'], row, col)
                previous = _value(original['rows'], row, col)
                if value == previous:
                    continue
                if index == 0 and col == candidate_col and row in questions_by_row:
                    if value is not None and str(value).strip():
                        question_id = questions_by_row[row]['question_id']
                        answers.append({'question_id': question_id, 'answer': str(value).strip(),
                                        'research_complete': registration['completeness'].get(question_id, False),
                                        'expected_revision': registration['revisions'].get(question_id)})
                elif current['name'] not in (actual[0]['name'], META_SHEET, LINKS_SHEET, ATTACHMENTS_SHEET) and row > detail_header_row:
                    linked_qid = bindings.get((current['name'], row))
                    changes.append({'sheet': current['name'], 'cell': f'{get_column_letter(col)}{row}',
                                    'row': row, 'column': col, 'before': previous, 'value': value,
                                    'scope_id': registration['metadata']['scope_id'],
                                    'question_ids': (uploaded_bindings.get((current['name'], row, col)) or ([linked_qid] if linked_qid in question_ids else
                                                     [q['question_id'] for q in template['questions']
                                                      if current['name'] in q['attachment_names']])),
                                    'can_write_confirmed': False})
                else:
                    raise ValueError('答卷题目、已确认栏、状态、附件表头或元数据被修改')
    return answers, changes
