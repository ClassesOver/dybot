"""巡检附件：复用正式答卷，仅将可验证的完整系统查询写入配置附件。"""
from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import uuid
import unicodedata
from copy import copy
from itertools import product
from pathlib import Path

from openpyxl.cell.cell import MergedCell
from openpyxl.comments import Comment
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.utils.cell import quote_sheetname

from . import qa_store, qa_workbook, report_summary
from .inspection import _time
from .qa_templates import load_template
from .trace import TraceStore

INSPECTION_SHEET = '_dy_inspection'
INSPECTION_FORMAT = 'dy-inspection-appendix-v1'
LIST_SELECTION_SHEETS = {'002｜员工与用户清单': 'employee', '003｜角色分工清单': 'role'}


def rows_digest(rows):
    """仅计算摘要；原始系统返回行不进入追踪。"""
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def reject_inspection_workbook(book):
    if INSPECTION_SHEET in book.sheetnames:
        raise ValueError('巡检附件不能作为调研答卷或附件导入')


def _rename_reference(value, old, new):
    if not isinstance(value, str) or not value:
        return value
    prefix = '#' if value.startswith('#') else '=' if value.startswith('=') else ''
    formula = value[len(prefix):] if prefix else value
    tokens = Tokenizer('=' + formula)
    def replace(reference):
        if '!' not in reference:
            return reference
        sheet, address = reference.rsplit('!', 1)
        unquoted = sheet[1:-1].replace("''", "'") if sheet.startswith("'") and sheet.endswith("'") else sheet
        if '[' in unquoted or ']' in unquoted:
            return reference
        names = unquoted.split(':')
        if old not in names:
            return reference
        names = [new if name == old else name for name in names]
        return quote_sheetname(':'.join(names)) + '!' + address
    return prefix + ''.join(replace(token.value) if token.subtype == 'RANGE' else token.value
                            for token in tokens.items)


def _rename_main(book):
    old = book.worksheets[0].title
    if old != '巡检清单' and '巡检清单' in book.sheetnames:
        raise ValueError('已有同名工作表“巡检清单”，拒绝自动改名')
    book.worksheets[0].title = '巡检清单'
    for sheet in book:
        for row in sheet:
            for cell in row:
                if cell.data_type == 'f':
                    cell.value = _rename_reference(cell.value, old, '巡检清单')
                if cell.hyperlink:
                    if cell.hyperlink.target and cell.hyperlink.target.startswith('#'):
                        cell.hyperlink.target = _rename_reference(cell.hyperlink.target, old, '巡检清单')
                    if cell.hyperlink.location:
                        cell.hyperlink.location = _rename_reference(cell.hyperlink.location, old, '巡检清单')
        for name in sheet.defined_names.values():
            name.attr_text = _rename_reference(name.attr_text, old, '巡检清单')
        for validation in sheet.data_validations.dataValidation:
            for attr in ('formula1', 'formula2'):
                setattr(validation, attr, _rename_reference(getattr(validation, attr), old, '巡检清单'))
        for rules in sheet.conditional_formatting._cf_rules.values():
            for rule in rules:
                if rule.formula:
                    rule.formula = [_rename_reference(value, old, '巡检清单') for value in rule.formula]
    for name in book.defined_names.values():
        name.attr_text = _rename_reference(name.attr_text, old, '巡检清单')


def _business_pages(book, template):
    pages = {}
    for attachment in template['attachments']:
        sheet = book[attachment['name']]
        header_row, columns = qa_workbook.attachment_columns(sheet, attachment['headers'])
        owners = [q['question_id'] for q in template['questions'] if sheet.title in q['attachment_names']]
        kind = LIST_SELECTION_SHEETS.get(sheet.title, 'configuration')
        pages[sheet.title] = dict(header_row=header_row, columns=columns, question_ids=owners, business_kind=kind)
    if qa_workbook.ATTACHMENTS_SHEET in book:
        for row in list(book[qa_workbook.ATTACHMENTS_SHEET].values)[1:]:
            _, qid, name, region, *_ = row
            if name not in pages:
                left, top, right, _ = range_boundaries(region)
                sheet = book[name]
                header_row = max(1, top - 1)
                headers = [sheet.cell(header_row, col).value for col in range(left, right + 1)]
                columns = [dict(column=col, header=header,
                    key=f'{header}（{get_column_letter(col)}列）' if headers.count(header) > 1 else header)
                    for col, header in zip(range(left, right + 1), headers)]
                pages[name] = dict(header_row=header_row, columns=columns, question_ids=[])
            if qid not in pages[name]['question_ids']:
                pages[name]['question_ids'].append(qid)
    # 空答卷导出也会创建材料登记页，准备与保存共用同一页定义。
    pages[qa_workbook.MATERIALS_SHEET] = dict(header_row=1,
        columns=[dict(column=i, header=h, key=h) for i, h in enumerate(qa_workbook.MATERIAL_HEADERS, 1)],
        question_ids=[], business_kind='material')
    for name, page in pages.items():
        if 'business_kind' not in page:
            page['business_kind'] = 'configuration'
    return pages


def _clear_page(sheet, page):
    for region in list(sheet.merged_cells.ranges):
        if region.max_row > page['header_row']:
            sheet.unmerge_cells(str(region))
    # 实际删除旧行，避免新配置继承填写指引的行高、隐藏状态和单元格样式。
    first_data_row = page['header_row'] + 1
    if sheet.max_row >= first_data_row:
        sheet.delete_rows(first_data_row, sheet.max_row - page['header_row'])
    for row_number in list(sheet.row_dimensions):
        if row_number >= first_data_row:
            del sheet.row_dimensions[row_number]
    headers = {column['column']: column['header'] for column in page['columns']}
    for row in sheet.iter_rows(max_row=page['header_row']):
        for cell in row:
            if isinstance(cell, MergedCell):
                continue
            cell.value = headers.get(cell.column) if cell.row == page['header_row'] else None
            cell.comment = None
            cell.hyperlink = None
    # 清除附件中的示例图片与图表，保留物理表头和列样式。
    sheet._images.clear()
    sheet._charts.clear()


def _restore_empty_list_grid(sheet, source, page):
    """仅复用正式模板示例行的排版，空网格不代表已采集到配置。"""
    target_row = page['header_row'] + 1
    for row in source.iter_rows(min_row=page['header_row'] + 1):
        if str(row[0].value or '').strip() != '示例':
            continue
        sheet.row_dimensions[target_row].height = source.row_dimensions[row[0].row].height
        for cell in row:
            target = sheet.cell(target_row, cell.column)
            # 不同工作簿的样式索引不可直接复用。
            target.font = copy(cell.font)
            target.fill = copy(cell.fill)
            target.border = copy(cell.border)
            target.alignment = copy(cell.alignment)
            target.number_format = cell.number_format
            target.protection = copy(cell.protection)
        target_row += 1


def _preparation_time(workspace, report, state):
    """仅接受当前已登记业务范围对应的真实成功准备事件。"""
    ref = report.get('preparation_ref')
    basis = report.get('basis', {})
    if not isinstance(ref, dict) or not state.get('scope_id') or basis.get('scope_id') != state['scope_id']:
        return None
    try:
        events = TraceStore(workspace).read(ref.get('trace_id'))
    except (ValueError, OSError, TypeError):
        return None
    ended = any(e.get('event') == 'tool.end' and e.get('tool') == 'dy_inspection_prepare'
                and e.get('status') == 'ok' and e.get('span_id') == ref.get('span_id') for e in events)
    matches = [e for e in events if e.get('event') == 'inspection.prepare'
        and e.get('tool') == 'dy_inspection_prepare' and e.get('status') == 'ok'
        and e.get('span_id') == ref.get('span_id') and all(e.get('trace_context', {}).get(k) == basis.get(k)
        for k in ('module','scope_id','environment','template_revision','answer_version','connection_fingerprint'))]
    return _time(matches[0].get('timestamp')) if ended and len(matches) == 1 else None


def _collection_entries(entries, pages):
    if not isinstance(entries, list):
        raise ValueError('配置附件取证必须为列表')
    indexed = {}
    statuses = {'collected', 'empty', 'no_list', 'scope_unresolved', 'query_failed', 'incomplete'}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('sheet') not in pages or entry.get('sheet') in indexed:
            raise ValueError('配置附件工作表未知、属于隐藏登记或重复，请修订')
        status, reason = entry.get('collection_status'), entry.get('collection_reason')
        if status not in statuses or not isinstance(reason, str) or not reason.strip():
            raise ValueError('每页必须明确有效采集状态和非空采集原因，请修订')
        if status == 'no_list' and pages[entry['sheet']].get('business_kind') not in {'employee', 'role'}:
            raise ValueError('仅员工和角色附件可使用无名单状态')
        if 'parent_only' in entry:
            parent = entry['parent_only']
            if (pages[entry['sheet']].get('business_kind') not in {'configuration', 'role'}
                    or not isinstance(parent, dict) or set(parent) != {'query', 'relation_field'}
                    or any(not _field(value) for value in parent.values())):
                raise ValueError('无明细配置头声明须指定父查询和子表外键')
        if 'expand_relations' in entry:
            fields = entry['expand_relations']
            mappings = entry.get('field_mapping', {})
            if (not isinstance(fields, list) or not fields or len(set(fields)) != len(fields)
                    or any(not _field(field) for field in fields)
                    or not isinstance(mappings, dict)
                    or any(not any(isinstance(spec, dict) and spec.get('relation_field') == field
                                   for spec in mappings.values()) for field in fields)):
                raise ValueError('展开字段须对应已声明的直接关联映射')
        notes = entry.get('column_notes', {})
        if (not isinstance(notes, dict)
                or set(notes) - {c['key'] for c in pages[entry['sheet']]['columns']}
                or any(not isinstance(note, str) or not note.strip() for note in notes.values())):
            raise ValueError('附件列说明必须对应当前表头并填写非空文字')
        if 'pages' in entry and (not isinstance(entry['pages'], list) or any(not isinstance(part, dict) or not isinstance(part.get('evidence_ref'), dict) for part in entry['pages'])):
            raise ValueError('配置附件分页结构无效，请修订')
        if 'related_queries' in entry and (not isinstance(entry['related_queries'], dict) or any(
                not isinstance(query, dict) or not (
                    isinstance(query.get('pages'), list) and 'batches' not in query
                    or isinstance(query.get('batches'), list) and query['batches'] and 'pages' not in query
                    and all(isinstance(batch, dict) and isinstance(batch.get('pages'), list) for batch in query['batches']))
                for query in entry['related_queries'].values())):
            raise ValueError('配置附件关联查询结构无效，请修订')
        indexed[entry['sheet']] = entry
    for name, page in pages.items():
        if page.get('business_kind') == 'material':
            indexed.setdefault(name, dict(sheet=name, collection_status='incomplete',
                collection_reason='材料登记页不属于系统配置采集'))
    missing = set(pages) - set(indexed)
    if missing:
        raise ValueError('配置附件缺少当前业务页：' + '、'.join(sorted(missing)))
    return indexed


def _field(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value)


def _mapping_valid(value, *, nested=False):
    if _field(value):
        return True
    if not isinstance(value, dict):
        return False
    if set(value) == {'query', 'parent_field', 'target_field'}:
        return not nested and all(_field(item) for item in value.values())
    if set(value) == {'field', 'display'}:
        return bool(_field(value['field']) and value['display'] in {'name', 'id'})
    if set(value) in ({'field', 'type'}, {'field', 'labels'}, {'field', 'type', 'labels'}):
        return bool(_field(value['field'])
                    and value.get('type', 'selection') in ('boolean', 'selection', 'date', 'datetime',
                                                          'many2one', 'many2many', 'one2many')
                    and ('labels' not in value or value.get('type', 'selection') == 'selection')
                    and isinstance(value.get('labels', {}), dict)
                    and all(isinstance(k, str) and isinstance(v, str) for k, v in value.get('labels', {}).items()))
    if set(value) == {'fields', 'separator'}:
        return bool(isinstance(value['fields'], dict) and value['fields']
                    and isinstance(value['separator'], str)
                    and all(isinstance(k, str) and k and _mapping_valid(v, nested=True) for k, v in value['fields'].items()))
    relations = set(value) & {'relation_field', 'reverse_field'}
    if len(relations) != 1:
        return False
    relation, = relations
    required = {'query', relation, 'target_field'}
    return bool(required <= set(value) <= required | {'where', 'separator', 'aggregate'}
                and _field(value['query']) and _field(value[relation])
                and _mapping_valid(value['target_field'], nested=True)
                and isinstance(value.get('separator', '、'), str)
                and value.get('aggregate', 'join') in {'join', 'count'}
                and isinstance(value.get('where', {}), dict)
                and all(_field(k) and isinstance(v, (str, bool, int, float, type(None)))
                        for k, v in value.get('where', {}).items()))


def _mapping_fields(mapping):
    if isinstance(mapping, str):
        return {mapping}
    if 'field' in mapping:
        return {mapping['field']}
    if 'fields' in mapping:
        return set().union(*(_mapping_fields(v) for v in mapping['fields'].values()))
    if 'parent_field' in mapping:
        return {'id', mapping['parent_field'], mapping['target_field']}
    return {'id'} if 'reverse_field' in mapping else {mapping['relation_field']}


def _mapping_queries(mapping):
    if not isinstance(mapping, dict) or 'field' in mapping:
        return set()
    if 'fields' in mapping:
        return set().union(*(_mapping_queries(v) for v in mapping['fields'].values()))
    if 'parent_field' in mapping:
        return {(mapping['query'], None)}
    return {(mapping['query'], mapping.get('reverse_field'))} | _mapping_queries(mapping['target_field'])


def _relation_ids(value):
    if value is False or value is None or value == []:
        return []
    if type(value) is int and value > 0:
        return [value]
    if isinstance(value, list):
        if len(value) == 2 and type(value[0]) is int and isinstance(value[1], str):
            return [value[0]]
        if all(type(item) is int and item > 0 for item in value):
            return list(dict.fromkeys(value))
    raise ValueError('关联字段必须为真实记录ID或ID列表')


class _UnsetText(str):
    """区分原始空值与恰好为“未设置”的真实业务文字，供空列预检使用。"""


_UNSET = _UnsetText('未设置')


def _display_value(value, *, kind=None, labels=None, field=None, warnings=None):
    """仅依据已声明类型和标签展示，不推断业务编码的含义。"""
    if value is None or value == '' or value == []:
        return _UNSET
    if labels is not None and kind is None:
        # 兼容旧布尔映射；其余 labels 声明选择字段，False 是 Odoo 的未设置值。
        if not (type(value) is bool and labels.get('false') == '否'):
            kind = 'selection'
    if value is False and kind in {'date', 'datetime', 'selection', 'many2one', 'many2many', 'one2many'}:
        return _UNSET
    if kind == 'boolean':
        if type(value) is bool or type(value) is int and value in (0, 1):
            return '是' if value else '否'
        raise ValueError('布尔展示必须为真实布尔值或数值0/1')
    if isinstance(value, list) and len(value) == 2 and type(value[0]) is int and isinstance(value[1], str):
        if not value[1].strip():
            raise ValueError('关联记录缺少真实名称')
        return value[1]
    if isinstance(value, (list, dict)):
        raise ValueError('关联ID集合须声明真实关联查询，不能作为业务文字导出')
    if kind in {'many2one', 'many2many', 'one2many'}:
        raise ValueError('名称展示必须来自真实名称或完整关联查询，不得展示ID')
    if type(value) is bool:
        return '是' if value else '否'
    if labels is not None or kind == 'selection':
        key = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)
        label = (labels or {}).get(key, '').strip()
        # 兼容历史声明中已经附加原值的完整标签。
        if label.startswith(key + '（') and label.endswith('）'):
            label = label[len(key) + 1:-1].strip()
        elif label.endswith(f'（{key}）'):
            label = label[:-len(key) - 2].strip()
        if label and re.search(r'[\u3400-\u9fff]', label):
            return f'{label}（{key}）'
        if warnings is not None:
            note = f'{field}：中文含义待核实（原值：{key}）'
            if note not in warnings:
                warnings.append(note)
    return value


def _column_value(entry, column, row, mapping, queries, *, warnings=None, query_gaps=None):
    if (entry.get('sheet'), column) != ('004｜单据页面清单', '适用单据类型'):
        return _mapped_value(row, mapping, queries, warnings=warnings, query_gaps=query_gaps)
    if entry['pages'][0]['evidence_ref']['model'] != 'dy.expense.page.configuration':
        raise ValueError('反查适用单据类型的主查询须读取 dy.expense.page.configuration')
    reverse = {'edit': 'module', 'review': 'review_page_id'}.get(row.get('page_type'))
    if not reverse:
        raise ValueError('缺少可核实的页面类型')
    parts = mapping['fields'].values() if isinstance(mapping, dict) and 'fields' in mapping else [mapping]
    matches = [spec for spec in parts if isinstance(spec, dict) and spec.get('reverse_field') == reverse
               and spec.get('target_field') == 'name' and not spec.get('where')
               and spec.get('aggregate', 'join') == 'join']
    if len(matches) != 1:
        raise ValueError('适用单据类型须按页面类型关联单据类型名称：' + reverse)
    spec = matches[0]
    name = spec['query']
    if name not in (query_gaps or {}) and queries.get((name,)) != 'dy.expense.document.type':
        raise ValueError('反查适用单据类型须读取 dy.expense.document.type')
    return _mapped_value(row, spec, queries, query_gaps=query_gaps, distinct=True)


def _mapped_value(row, mapping, queries, *, warnings=None, query_gaps=None, distinct=False):
    missing = _mapping_fields(mapping) - set(row)
    if missing:
        raise ValueError('系统返回行缺少映射字段：' + '、'.join(sorted(missing)))
    if isinstance(mapping, str):
        return _display_value(row[mapping])
    if 'field' in mapping:
        value = row[mapping['field']]
        if 'display' in mapping:
            if value is False or value is None or value == [] or value == '':
                return _UNSET
            if mapping['display'] == 'id':
                ids = _relation_ids(value)
                return ids[0] if len(ids) == 1 else '、'.join(str(item) for item in ids)
            if isinstance(value, str):
                return value
            return _display_value(value, kind='many2one')
        return _display_value(value, kind=mapping.get('type'), labels=mapping.get('labels'),
                              field=mapping['field'], warnings=warnings)
    if 'fields' in mapping:
        return mapping['separator'].join(label + '：' + str(_mapped_value(
            row, spec, queries, warnings=warnings, query_gaps=query_gaps))
            for label, spec in mapping['fields'].items())
    if 'parent_field' in mapping:
        name, parent = mapping['query'], mapping['parent_field']
        if name in (query_gaps or {}):
            raise ValueError(query_gaps[name])
        if name not in queries:
            raise ValueError('缺少根项关联查询：' + name)
        targets = {item['id']: item for item in queries[name]}
        current = targets.get(row['id'])
        if current is None or any(current.get(key) != row[key] for key in (parent, mapping['target_field'])):
            raise ValueError('根项查询未覆盖主记录或字段不一致')
        seen = set()
        while True:
            if current['id'] in seen:
                raise ValueError('上级关系存在循环')
            seen.add(current['id'])
            if parent not in current:
                raise ValueError('根项查询缺少上级字段')
            ids = _relation_ids(current[parent])
            if not ids:
                return _mapped_value(current, mapping['target_field'], queries, warnings=warnings,
                                     query_gaps=query_gaps)
            if len(ids) != 1 or ids[0] not in targets:
                raise ValueError('根项查询缺少唯一的真实上级记录')
            current = targets[ids[0]]
    name = mapping['query']
    reverse = mapping.get('reverse_field')
    if not reverse:
        ids = _relation_ids(row[mapping['relation_field']])
        if not ids:
            return 0 if mapping.get('aggregate') == 'count' else _UNSET
    if name in (query_gaps or {}):
        raise ValueError(query_gaps[name])
    if name not in queries:
        raise ValueError('缺少字段映射声明的关联查询集合：' + name)
    if reverse:
        if row['id'] not in queries.get((name, reverse), set()):
            raise ValueError('反向关联查询未覆盖主记录：' + name + ' / ' + reverse)
        selected = [item for item in queries[name] if row['id'] in _relation_ids(item[reverse])]
    else:
        targets = {item['id']: item for item in queries[name]}
        if any(identifier not in targets for identifier in ids):
            raise ValueError('关联查询缺少主记录引用的真实ID：' + name + ' / '
                             + mapping['relation_field'] + ' / '
                             + ','.join(str(identifier) for identifier in ids if identifier not in targets))
        selected = [targets[identifier] for identifier in ids]
    conditions = mapping.get('where', {})
    if any(set(conditions) - set(target) for target in selected):
        raise ValueError('关联查询缺少模型声明的筛选字段')
    selected = [target for target in selected if all(type(target[k]) is type(v) and target[k] == v
                                                    for k, v in conditions.items())]
    if mapping.get('aggregate') == 'count':
        return len(selected)
    values = [_mapped_value(target, mapping['target_field'], queries,
                            warnings=warnings, query_gaps=query_gaps) for target in selected]
    if distinct:
        values = list(dict.fromkeys(values))
    if not values:
        return _UNSET
    if len(values) == 1:
        return values[0]
    return mapping.get('separator', '、').join(str(value) for value in values)


def _selection_sources(root, refs, page, state, *, require_cells=True):
    if not isinstance(refs, list) or not refs:
        raise ValueError('名单缺少当前正式来源')
    answers = {item['question_id']: item for item in state['records']}
    texts = []
    for ref in refs:
        if not isinstance(ref, dict) or ref.get('question_id') not in page['question_ids']:
            raise ValueError('名单来源不属于本页题目')
        answer = answers.get(ref['question_id'])
        if not answer:
            raise ValueError('名单来源没有当前正式答案')
        if ref.get('kind') == 'answer':
            quote = ref.get('quote')
            if ref.get('revision') != answer['revision'] or not isinstance(quote, str) or not quote.strip() or quote not in answer['answer']:
                raise ValueError('名单来源与当前正式答案原文或修订不一致')
            texts.append(answer['answer'])
        elif ref.get('kind') == 'attachment':
            attachments = answer.get('attachments', []) + state.get('uploaded_attachments', {}).get(ref['question_id'], [])
            if not any(item.get('reference') == ref.get('reference') and item.get('sha256') == ref.get('sha256') for item in attachments):
                raise ValueError('名单来源附件未绑定当前正式答案')
            path = qa_store._attachment_path(root, ref.get('reference'))
            if hashlib.sha256(path.read_bytes()).hexdigest() != ref.get('sha256'):
                raise ValueError('名单来源附件已发生变化')
            if not require_cells and not ref.get('cell'):
                texts.append('')
                continue
            book = qa_workbook._load(path)
            try:
                if ref.get('sheet') not in book.sheetnames or not isinstance(ref.get('cell'), str) or not re.fullmatch(r'[A-Z]+[1-9][0-9]*', ref['cell']):
                    raise ValueError('名单来源附件单元格无效')
                value = book[ref['sheet']][ref['cell']].value
                if value != ref.get('value') or value is None:
                    raise ValueError('名单来源附件单元格值不一致')
                texts.append(str(value))
            finally:
                book.close()
        else:
            raise ValueError('名单来源类型无效')
    return texts


def _verify_selection(root, selection, page, state, rows):
    if not isinstance(selection, dict):
        raise ValueError('员工和角色必须提供逐项名单来源与匹配结果')
    texts = _selection_sources(root, selection.get('source_refs'), page, state)
    items = selection.get('items')
    if not isinstance(items, list) or not items:
        raise ValueError('员工和角色采集缺少有效名单')
    matched = set()
    for item in items:
        identifier = item.get('identifier', {}) if isinstance(item, dict) else {}
        kind, field, value = identifier.get('type'), identifier.get('field'), identifier.get('value')
        if (kind not in {'code', 'login', 'name'} or not isinstance(field, str)
                or not all(_field(part) for part in field.split('.'))
                or not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip()):
            raise ValueError('名单标识类型或值无效')
        if (kind == 'code' and (field == 'login' or field.endswith('name'))) or (kind == 'login' and field != 'login'):
            raise ValueError('名单标识类型与真实匹配字段不一致，不得伪装名称为编号')
        pattern = r'(?<![A-Za-z0-9_@.-])' + re.escape(str(value)) + r'(?![A-Za-z0-9_@.-])'
        if not any(re.search(pattern, text) for text in texts):
            raise ValueError('名单标识不在当前正式来源原文中')
        alternatives = item.get('alternate_identifiers', [])
        if not isinstance(alternatives, list) or any(not isinstance(other, dict) or other.get('type') not in {'code', 'login', 'name'} for other in alternatives):
            raise ValueError('名单备用标识结构无效')
        if kind == 'name' and any(other['type'] in {'code', 'login'} and other.get('value') not in (None, '', False) for other in alternatives):
            raise ValueError('本项名单已有编号或login，不得降级按名称匹配')
        parts = field.split('.')
        if any(parts[0] not in row for row in rows):
            raise ValueError('系统返回行缺少名单匹配字段')
        def selected_value(row):
            current = row
            for part in parts:
                if isinstance(current, (list, tuple)) and len(current) == 2:
                    current = current[1] if part == 'name' else current[0] if part == 'id' else None
                elif isinstance(current, dict):
                    current = current.get(part)
                else:
                    return None
            return current
        actual = {row['id'] for row in rows if selected_value(row) == value}
        declared = item.get('matched_ids')
        if not isinstance(declared, list) or any(type(i) is not int for i in declared) or len(declared) != len(set(declared)) or set(declared) != actual:
            raise ValueError('名单实际精确匹配记录与matched_ids不一致')
        matched.update(actual)
    if matched != {row['id'] for row in rows}:
        raise ValueError('系统记录集合包含名单之外的记录')



def _verify_scope_sources(root, refs, page, state):
    if not isinstance(refs, list) or not refs:
        raise ValueError('非空项目范围必须提供当前登记范围来源或正式答案附件来源')
    for ref in refs:
        if isinstance(ref, dict) and ref.get('kind') == 'scope':
            if (not state.get('scope_id') or ref.get('scope_id') != state['scope_id']
                    or ref.get('scope') != state.get('scope')):
                raise ValueError('项目范围来源与当前登记范围不一致')
        else:
            scope_page = dict(question_ids=[record['question_id'] for record in state.get('records', [])])
            _selection_sources(root, [ref], scope_page, state)


def _verify_selection_domain(domain, items, scope_domain=None, *, model=None):
    expected = [[item['identifier']['field'], '=', item['identifier']['value']] for item in items]
    wanted = ['|'] * (len(expected) - 1) + expected
    scope_domain = [] if scope_domain is None else scope_domain
    if not isinstance(scope_domain, list):
        raise ValueError('项目范围筛选结构必须为标准domain列表')
    forbidden = {'id', 'name', 'login', 'code'} | {item['identifier']['field'] for item in items}
    forbidden.update(other['field'] for item in items for other in item.get('alternate_identifiers', [])
                     if isinstance(other, dict) and _field(other.get('field')))
    operators = {'=', '!=', '>', '>=', '<', '<=', 'in', 'not in', 'like', 'ilike', '=like', '=ilike', 'child_of', 'parent_of'}
    operands = 0
    for token in reversed(scope_domain):
        if isinstance(token, str) and token in {'&', '|', '!'}:
            arity = 1 if token == '!' else 2
            if operands < arity:
                raise ValueError('项目范围逻辑筛选结构不完整')
            operands -= arity - 1
            continue
        if not isinstance(token, list) or len(token) != 3:
            raise ValueError('项目范围筛选叶子结构无效')
        field, operator, value = token
        if not isinstance(field, str) or not all(_field(part) for part in field.split('.')):
            raise ValueError('项目范围字段结构无效')
        if any(part in forbidden for part in field.split('.')):
            raise ValueError('项目范围不得使用记录ID或名单标识字段再次缩小匹配集合')
        if not isinstance(operator, str) or operator not in operators:
            raise ValueError('项目范围筛选操作符结构无效')
        values = value if isinstance(value, list) else [value]
        if any(item is not None and type(item) not in (str, int, float, bool) for item in values):
            raise ValueError('项目范围筛选值结构无效')
        if operator in {'in', 'not in'} and not isinstance(value, list):
            raise ValueError('项目范围集合操作符结构无效')
        operands += 1
    expected_domain = scope_domain + wanted
    if isinstance(domain, str):
        from .trace import _sanitize_domain
        expected_domain = _sanitize_domain(expected_domain, model)
    if expected_domain is None or domain != expected_domain:
        raise ValueError('员工角色查询筛选必须为声明的项目范围与逐项标识精确并集，不得追加缩小范围条件')


def _verify_no_list(root, entry, page, state):
    selection = entry.get('selection')
    if not isinstance(selection, dict) or selection.get('items') != []:
        raise ValueError('无名单状态必须提供来源和空items，请修订')
    if entry.get('pages'):
        raise ValueError('无名单状态不得附带系统查询分页')
    refs = selection.get('source_refs')
    if not isinstance(refs, list):
        raise ValueError('无名单状态缺少当前来源列表')
    required = set()
    for answer in state['records']:
        qid = answer['question_id']
        if qid not in page['question_ids']:
            continue
        if answer.get('answer', '').strip():
            required.add((qid, 'answer'))
        for attachment in answer.get('attachments', []) + state.get('uploaded_attachments', {}).get(qid, []):
            required.add((qid, attachment['reference']))
    if refs:
        _selection_sources(root, refs, page, state, require_cells=False)
    present = {(ref.get('question_id'), 'answer' if ref.get('kind') == 'answer' else ref.get('reference'))
               for ref in refs if isinstance(ref, dict)}
    if not required <= present:
        raise ValueError('无名单声明未覆盖当前正式答案与有效附件来源')


def _collected_rows(root, entry, page, report, state, *, column_gaps=None, column_warnings=None):
    status = entry['collection_status']
    if status == 'no_list':
        _verify_no_list(root, entry, page, state)
    if status not in {'collected', 'empty'} and not (status == 'scope_unresolved' and entry.get('pages')):
        labels = {'no_list': '未提供名单', 'scope_unresolved': '采集范围未明确', 'query_failed': '系统查询失败', 'incomplete': '采集未完成'}
        return None, labels[status] + '：' + entry['collection_reason'], {}
    parent = entry.get('parent_only')
    child_domains = [] if parent else None
    rows, reason = _verified_rows(root, entry, page, report, state, existence_only=True,
                                 search_domains=child_domains)
    if rows is None:
        return None, reason, {}
    if status != 'scope_unresolved' and (status == 'empty') != (not rows):
        raise ValueError('采集状态与完整真实查询行数不一致，请修订')
    role_parent = page.get('business_kind') == 'role' and parent
    if page.get('business_kind') in {'employee', 'role'} and not role_parent:
        _verify_selection(root, entry.get('selection'), page, state, rows)
        ref = entry['pages'][0].get('search_ref', entry['pages'][0]['evidence_ref'])
        event = next(e for e in TraceStore(root).read(ref['trace_id'])
                     if e.get('event') == 'odoo.read' and e.get('span_id') == ref['span_id'])
        if entry['selection'].get('scope_domain'):
            _verify_scope_sources(root, entry['selection'].get('scope_source_refs'), page, state)
        _verify_selection_domain(event['domain'], entry['selection']['items'],
                                 entry['selection'].get('scope_domain'), model=ref.get('model'))
    related = entry.get('related_queries', {})
    if not isinstance(related, dict):
        raise ValueError('关联查询集合必须为对象')
    queries, query_gaps = {}, {}
    relations = {}
    for name, reverse in set().union(*(_mapping_queries(value) for value in entry['field_mapping'].values())):
        relations.setdefault(name, set())
        if reverse:
            relations[name].add(reverse)
    if role_parent:
        relations.setdefault(parent['query'], set())
    for name, reverse_fields in sorted(relations.items()):
        is_parent_query = bool(parent and name == parent['query'])
        source = related.get(name)
        if not isinstance(source, dict):
            query_gaps[name] = '缺少字段映射声明的关联查询集合：' + name
            continue  # 缺查询只影响使用该关联的列；已提供证据仍须完整核验。
        batches = source.get('batches', [source])
        if not any(batch.get('pages') for batch in batches):
            query_gaps[name] = '关联查询尚未取得分页证据：' + name
            continue
        # 逐级先校验完整原始行摘要，再在映射求值时核对所需字段和每个关联ID。
        synthetic = dict(question_ids=page['question_ids'], columns=[dict(key='id')])
        queries[name] = []
        model, search_domains = None, []
        for batch in batches:
            if not batch.get('pages'):
                continue
            evidence = dict(batch, question_ids=page['question_ids'], mapping_confirmed=True, field_mapping={'id': 'id'})
            values, error = _verified_rows(root, evidence, synthetic, report, state,
                                           existence_only=True, allow_record_read=not is_parent_query,
                                           search_domains=search_domains if reverse_fields else None)
            if values is None:
                return None, '关联查询：' + error, {}
            batch_model = batch['pages'][0]['evidence_ref']['model']
            if model is not None and batch_model != model:
                raise ValueError('同一关联查询的分组必须属于同一真实模型')
            model = batch_model
            if {row['id'] for row in values} & {row['id'] for row in queries[name]}:
                raise ValueError('关联查询分组包含重复ID，请重新取证，不自动去重')
            queries[name].extend(values)
        queries[(name,)] = model
        if any(not batch.get('pages') for batch in batches):
            query_gaps[name] = '关联查询部分分组尚未取得分页证据：' + name
        if (any(isinstance(spec, dict) and spec.get('parent_field') and spec.get('query') == name
                for spec in entry['field_mapping'].values())
                and model != entry['pages'][0]['evidence_ref']['model']):
            query_gaps[name] = '根项查询与主查询模型不一致：' + name
        if len(search_domains) == len(batches):
            for field in reverse_fields:
                covered = set()
                for domain in search_domains:
                    if (len(domain) != 1 or not isinstance(domain[0], list)
                            or domain[0][:2] != [field, 'in'] or len(domain[0]) != 3
                            or not isinstance(domain[0][2], list)
                            or any(type(i) is not int or i <= 0 for i in domain[0][2])):
                        break
                    covered.update(domain[0][2])
                else:
                    try:
                        matches = all(set(_relation_ids(row[field])) & covered for row in queries[name])
                    except (KeyError, ValueError):
                        matches = False
                    if matches:
                        queries[name, field] = covered
    # 任一行无法可靠映射时整列留空，其他列和原始记录保留。
    gaps = column_gaps if column_gaps is not None else {}
    gaps.update(entry.get('unmapped_columns', {}))
    for column, mapping in entry['field_mapping'].items():
        try:
            notes = []
            for row in rows:
                _column_value(entry, column, row, mapping, queries, warnings=notes, query_gaps=query_gaps)
            if notes and column_warnings is not None:
                column_warnings[column] = '；'.join(notes)
        except (ValueError, KeyError, TypeError) as exc:
            gaps[column] = str(exc)
    if parent and parent['query'] not in query_gaps:
        queries[(None, 'child_domains')] = child_domains
    if role_parent:
        source = related.get(parent['query'], {})
        if parent['query'] in query_gaps or len(source.get('batches', [source])) != 1:
            raise ValueError('角色名单必须提供完整的单组父角色查询证据')
        _parent_only_values(parent, rows, queries, {'id': 'id'})
        heads = queries[parent['query']]
        _verify_selection(root, entry.get('selection'), page, state, heads)
        part = source.get('batches', [source])[0]['pages'][0]
        ref = part.get('search_ref', part['evidence_ref'])
        event = next(e for e in TraceStore(root).read(ref['trace_id'])
                     if e.get('event') == 'odoo.read' and e.get('span_id') == ref['span_id'])
        if entry['selection'].get('scope_domain'):
            _verify_scope_sources(root, entry['selection'].get('scope_source_refs'), page, state)
        _verify_selection_domain(event['domain'], entry['selection']['items'],
                                 entry['selection'].get('scope_domain'), model=ref.get('model'))
    return rows, reason, queries


def _verified_rows(workspace, entry, page, report, state, *, existence_only=False, allow_record_read=False,
                   search_domains=None):
    from .qa_basis import configured_environment_info
    if entry.get('mapping_confirmed') is not True:
        return None, '字段映射尚未确认'
    mapping = entry.get('field_mapping')
    unmapped = entry.get('unmapped_columns', {})
    if (not isinstance(mapping, dict) or not isinstance(unmapped, dict)
            or set(mapping) & set(unmapped)
            or (set(mapping) | set(unmapped)) != {c['key'] for c in page['columns']}
            or any(not _mapping_valid(field) for field in mapping.values())
            or any(not isinstance(reason, str) or not reason.strip() for reason in unmapped.values())):
        return None, '字段映射不完整或无法匹配原附件列'
    if set(entry.get('question_ids', [])) != set(page['question_ids']) or not page['question_ids']:
        return None, '附件关联题目尚未确认'
    records = {r['question_id']: r for r in report.get('records', [])}
    identity = configured_environment_info()
    basis = report.get('basis', {})
    if (not identity['configured'] or basis.get('connection_fingerprint') != identity['connection_fingerprint']
            or basis.get('environment') != identity['environment']):
        return None, '实际系统连接身份未确认或已变化'
    pages = entry.get('pages')
    if not isinstance(pages, list) or not pages:
        return None, '缺少完整系统查询证据'
    answers = {r['question_id']: r for r in state['records']}
    result, next_offset, query = [], 0, None
    for index, part in enumerate(pages):
        if not isinstance(part, dict) or not isinstance(part.get('evidence_ref'), dict):
            raise ValueError('系统查询分页必须包含行列表和证据引用对象，请修订')
        rows, ref = part.get('rows'), part.get('evidence_ref', {})
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            return None, '系统查询行格式无效'
        search_ref = part.get('search_ref')
        if search_ref is not None:
            if not isinstance(search_ref, dict) or search_ref.get('model') != ref.get('model'):
                return None, '原生查询和回读模型不一致'
            if rows:
                try:
                    read_events = TraceStore(workspace).read(ref.get('trace_id'))
                except (ValueError, OSError, TypeError):
                    return None, '系统回读追踪不可用'
                reads = [e for e in read_events if e.get('event') == 'odoo.read' and e.get('status') == 'ok'
                         and e.get('tool') == 'dy_odoo_record_read' and e.get('operation') == 'record_read'
                         and e.get('span_id') == ref.get('span_id') and e.get('model') == ref.get('model')]
                if (len(reads) != 1 or not any(e.get('event') == 'tool.end' and e.get('status') == 'ok'
                        and e.get('tool') == 'dy_odoo_record_read' and e.get('span_id') == ref.get('span_id')
                        for e in read_events)):
                    return None, '系统回读失败或成功事件不唯一'
                read = reads[0]
                try:
                    read_digest = rows_digest(rows)
                except (ValueError, TypeError):
                    return None, '系统回读行无法核对摘要'
                if (read.get('requested_count') != len(rows) or read.get('result_count') != len(rows)
                        or read.get('rows_sha256') != read_digest):
                    return None, '系统回读行与真实查询摘要或数量不一致'
            else:
                read = None
            ref = search_ref
        try:
            events = TraceStore(workspace).read(ref.get('trace_id'))
        except (ValueError, OSError, TypeError):
            return None, '系统查询追踪不可用'
        tools = {'dy_odoo_record_search': 'search'} if search_ref is not None else {'dy_odoo_record_search_read': 'search_read'}
        if allow_record_read:
            tools['dy_odoo_record_read'] = 'record_read'
        ended = {(e.get('span_id'), e.get('tool')) for e in events
                 if e.get('event') == 'tool.end' and e.get('status') == 'ok'}
        matches = [e for e in events if e.get('event') == 'odoo.read' and e.get('status') == 'ok'
                   and e.get('span_id') == ref.get('span_id') and e.get('tool') in tools
                   and e.get('operation') == tools[e['tool']] and e.get('model') == ref.get('model')]
        if len(matches) != 1 or (ref.get('span_id'), matches[0]['tool']) not in ended:
            return None, '系统查询失败或成功事件不唯一'
        event = matches[0]
        context = event.get('trace_context', {})
        if search_ref is not None and read is not None:
            if (read.get('trace_context') != context or not _time(read.get('timestamp'))
                    or not _time(event.get('timestamp')) or _time(read['timestamp']) < _time(event['timestamp'])
                    or not _time(records.get(context.get('question_id'), {}).get('verified_at'))
                    or _time(read['timestamp']) > _time(records[context['question_id']]['verified_at'])):
                return None, '系统回读与查询依据或核验时间不一致'
        qid = context.get('question_id')
        answer, record = answers.get(qid), records.get(qid)
        if (qid not in page['question_ids'] or not record or (not answer and not existence_only)
                or context.get('answer_revision') != (answer['revision'] if answer else None)
                or any(context.get(key) != basis.get(key) for key in
                       ('module', 'scope_id', 'environment', 'template_revision', 'answer_version', 'connection_fingerprint'))):
            return None, '系统证据与本次模块、范围、环境或答卷修订不一致'
        prepared = _preparation_time(workspace, report, state) if report.get('preparation_ref') else None
        if report.get('preparation_ref') and (not prepared or not _time(event.get('timestamp')) or _time(event.get('timestamp')) <= prepared):
            return None, '系统查询不属于当前成功准备事件之后的取证'
        observed, confirmed, verified = _time(event.get('timestamp')), (_time(answer.get('confirmed_at')) if answer else _preparation_time(workspace, report, state)), _time(record.get('verified_at'))
        if not observed or not confirmed or not verified or not confirmed < observed <= verified:
            return None, '系统查询时间不在本次答卷确认与核验时间之间'
        for owner in page['question_ids']:
            owner_answer, owner_record = answers.get(owner), records.get(owner)
            owner_confirmed = _time(owner_answer.get('confirmed_at')) if owner_answer else (_preparation_time(workspace, report, state) if existence_only else None)
            owner_verified = _time(owner_record.get('verified_at')) if owner_record else None
            if (not owner_confirmed or not owner_verified or not owner_confirmed < observed <= owner_verified
                    or (search_ref is not None and read is not None and _time(read['timestamp']) > owner_verified)
                    or owner_record.get('answer_revision') != (owner_answer['revision'] if owner_answer else None)):
                return None, '系统证据时间或答卷修订不满足全部关联题目'
        try:
            digest = rows_digest([row.get('id') for row in rows] if search_ref is not None else rows)
        except (ValueError, TypeError):
            return None, '系统查询行无法核对摘要'
        if event.get('rows_sha256') != digest or event.get('result_count') != len(rows):
            return None, '系统返回行与真实查询摘要或数量不一致'
        if event['operation'] == 'record_read':
            # 仅供已知关联ID回读，不用有限ID集合证明主清单完整。
            count = event.get('requested_count')
            if len(pages) != 1 or type(count) is not int or not 1 <= count <= 100 or count != len(rows):
                return None, '关联记录按ID读取不完整或分组结构无效'
            result.extend(rows)
            continue
        limit, offset = event.get('limit'), event.get('offset')
        if type(limit) is not int or limit < 1 or offset != next_offset or len(rows) > limit:
            return None, '系统查询分页不完整或分页顺序错误'
        signature = (event.get('model'), event.get('domain'), event.get('active_test', True), limit)
        if event.get('domain_truncated') or event.get('domain') is None or (query is not None and signature != query):
            return None, '系统查询筛选范围不完整或分页筛选变化'
        query = signature
        if (index < len(pages) - 1 and len(rows) != limit) or (index == len(pages) - 1 and len(rows) >= limit):
            return None, '系统查询分页不完整，未读取末页'
        next_offset += len(rows)
        result.extend(rows)
    ids = [row.get('id') for row in result]
    if any(type(value) is not int or value <= 0 for value in ids) or len(ids) != len(set(ids)):
        return None, '系统查询存在重复行或缺少真实记录标识'
    if search_domains is not None and query is not None and query[2] is False:
        domain = json.loads(query[1])
        if isinstance(domain, list):
            search_domains.append(domain)
    return result, '已核实系统配置' if result else '已核实无配置'


def _query_presence(workspace, report, state):
    """配置存在性使用完整查询证据，不要求先完成业务附件列映射。"""
    entries = report.get('configuration_evidence', [])
    questions = {r['question_id'] for r in report.get('records', [])}
    if not isinstance(entries, list):
        raise ValueError('配置存在性取证必须为列表')
    results = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('question_id') not in questions:
            raise ValueError('配置存在性取证必须关联本轮问题')
        qid = entry['question_id']
        # 仅投影真实标识，行摘要、身份、时间、范围及完整分页仍走同一校验。
        page = dict(question_ids=[qid], columns=[dict(key='id')])
        source = dict(question_ids=[qid], mapping_confirmed=True, field_mapping={'id': 'id'},
                      pages=entry.get('pages'))
        try:
            validate_query_review(workspace, entry, page, report, state)
            rows, reason = _verified_rows(workspace, source, page, report, state, existence_only=True)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            rows, reason = None, str(exc)
        status = '未知' if rows is None else '存在' if rows else '空'
        results.setdefault(qid, []).append(dict(status=status, reason=reason, evidence_refs=[p.get('evidence_ref') for p in entry.get('pages', [])]))
    return results


def validate_query_review(workspace, entry, page, report, state, *, allow_unresolved=False):
    """核对模型声明的范围、权限及引用，不推断公司或共享语义。"""
    from .trace import _sanitize_domain
    review = entry.get('query_review')
    if not isinstance(review, dict):
        raise ValueError('缺少目标范围、菜单模型、主子关系和权限核验说明')
    for key in ('scope_reason', 'access_reason', 'model_reason', 'relations_reason'):
        if not isinstance(review.get(key), str) or not review[key].strip():
            raise ValueError('缺少核验依据：' + key)
    if review.get('scope_status') != 'verified' and not (allow_unresolved and review.get('scope_status') == 'unresolved'):
        raise ValueError('目标公司或适用共享范围未核实：' + review['scope_reason'])
    if review.get('access_status') != 'verified':
        raise ValueError('查询受限或权限未核实：' + review['access_reason'])
    if review.get('scope_status') == 'verified' or review.get('scope_source_refs'):
        _verify_scope_sources(workspace, review.get('scope_source_refs'), page, state)
    domain = review.get('domain')
    if not isinstance(domain, list):
        raise ValueError('缺少模型声明的目标查询domain')
    refs = review.get('evidence_refs')
    if not isinstance(refs, list) or not refs:
        raise ValueError('范围与权限核验缺少真实证据引用')
    for ref in refs:
        if not isinstance(ref, dict):
            raise ValueError('范围与权限证据引用无效')
        events = TraceStore(workspace).read(ref.get('trace_id'))
        completed = {(e.get('span_id'), e.get('tool')) for e in events
                     if e.get('event') == 'tool.end' and e.get('status') == 'ok'}
        if not any(e.get('span_id') == ref.get('span_id') and e.get('status') == 'ok'
                   and e.get('model') == ref.get('model') and e.get('event') == 'odoo.read'
                   and (e.get('span_id'), e.get('tool')) in completed
                   and all(e.get('trace_context', {}).get(key) == report['basis'].get(key)
                           for key in ('module', 'scope_id', 'environment', 'answer_version', 'template_revision', 'connection_fingerprint'))
                   for e in events):
            raise ValueError('范围与权限证据不属于本轮成功读取')
    if not entry.get('pages'):
        raise ValueError('目标范围缺少完整查询分页')
    for part in entry['pages']:
        ref = part.get('search_ref', part['evidence_ref'])
        events = TraceStore(workspace).read(ref['trace_id'])
        matches = [e for e in events if e.get('event') == 'odoo.read' and e.get('span_id') == ref['span_id']]
        if len(matches) != 1 or matches[0].get('domain') != _sanitize_domain(domain, ref['model']):
            raise ValueError('实际查询与声明的目标公司或适用共享范围不一致')


def _configuration_delivery_candidate(pages):
    """所有业务页都完成取证，且有主记录的页能够展示明细，才进入成品复核。"""
    return bool(pages) and all(
        page['status'] in {'ready', 'ready_with_gaps'}
        and (not page['row_count'] or page['exportable_row_count'] > 0)
        and not any(warning['kind'] in {'parent_only', 'expansion'} for warning in page['warnings'])
        for page in pages
    )


def _configuration_presence(workspace, report, state, per_question, evidence_gaps):
    gaps_by_question = {qid: item['reason'] for item in evidence_gaps if not item.get('sheet')
                        for qid in item.get('question_ids', [])}
    evidence = [item for item in report.get('configuration_evidence', [])
                if item['question_id'] not in gaps_by_question]
    queries = _query_presence(workspace, {**report, 'configuration_evidence': evidence}, state)
    for qid, reason in gaps_by_question.items():
        queries[qid] = [dict(status='未知', reason=reason, evidence_refs=[])]
    verified = {}
    for qid, items in per_question.items():
        # 显式目标查询与附件清单可能针对不同配置，以目标查询判定存在性。
        target = queries.get(qid) or items
        observations = items + queries.get(qid, [])
        status = ('存在' if any(item['status'] == '存在' for item in target)
                  else '空' if target and all(item['status'] == '空' for item in target) else '未知')
        reason = '；'.join(dict.fromkeys(item['reason'] for item in target)) or '未关联已核实的系统配置附件'
        verified[qid] = dict(status=status, reason=reason, sheets=[item['sheet'] for item in items],
                             observations=observations,
                             evidence_refs=[ref for item in observations for ref in item.get('evidence_refs', [])])
    return verified


def _projection_presence(projection):
    parent_gap = any(w['kind'] == 'parent_only' for w in projection['warnings'])
    return ('未知' if projection['rows'] is None or not projection['scope_verified']
              else '存在' if projection['rows'] or projection.get('parent_values')
              else '未知' if parent_gap else '空')


def preflight_evidence(workspace, report, state):
    """复用保存时的证据与映射核验；未映射列由模型复核，不推断业务结论。"""
    pages = []
    try:
        errors = delivery_evidence_blockers(workspace, report, state, page_results=pages)
        candidate = _configuration_delivery_candidate(pages)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        candidate = False
        errors = [dict(path='configuration_attachments', reason=str(exc))]
    unmapped = []
    entries = report.get('configuration_attachments')
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get('unmapped_columns'), dict):
            continue
        unmapped.extend(dict(sheet=entry.get('sheet'), column=column, reason=reason)
                        for column, reason in entry['unmapped_columns'].items())
    warnings = [dict(sheet=page['sheet'], **warning) for page in pages for warning in page['warnings']]
    for warning in warnings:
        if warning.get('kind') == 'mapping' and warning.get('column'):
            item = {key: warning[key] for key in ('sheet', 'column', 'reason')}
            if item not in unmapped:
                unmapped.append(item)
    per_question = {q['question_id']: [] for q in state['questions']}
    for page in pages:
        for qid in page['question_ids']:
            per_question[qid].append(dict(sheet=page['sheet'], status=page.get('presence', '未知'),
                reason=page.get('presence_reason') or page['reason'], evidence_refs=page.get('evidence_refs', [])))
    try:
        verified = _configuration_presence(workspace, report, state, per_question, errors)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        errors.append(dict(path='configuration_evidence', reason=str(exc)))
        verified = {}
    return dict(configuration_delivery_candidate=candidate, valid=not errors, errors=errors,
                warnings=warnings, unmapped_columns=unmapped,
                exportable_row_count=sum(page['exportable_row_count'] for page in pages), pages=pages,
                verified_configuration=verified)


def _collection_projection(workspace, entry, page, report, state):
    """预检和附件共用同一范围核验、整列缺口与业务值投影。"""
    gaps, display_notes = {}, {}
    rows, reason, queries = _collected_rows(workspace, entry, page, report, state,
                                           column_gaps=gaps, column_warnings=display_notes)
    projection = dict(rows=rows, reason=reason, values=[], parent_values=[], column_gaps=gaps,
                      warnings=[], scope_verified=False)
    if rows is None:
        return projection
    validate_query_review(workspace, entry, page, report, state, allow_unresolved=True)
    review = entry['query_review']
    scope_verified = review['scope_status'] == 'verified' and entry['collection_status'] != 'scope_unresolved'
    projection['scope_verified'] = scope_verified
    if not scope_verified:
        warning = '系统现状、适用性待核实：' + review['scope_reason']
        projection['warnings'].append(dict(kind='scope', reason=warning))
        projection['reason'] = warning
    projection['warnings'].extend(dict(kind='mapping', column=column, reason=reason)
                                  for column, reason in gaps.items())
    projection['warnings'].extend(dict(kind='display', column=column, reason=reason)
                                  for column, reason in display_notes.items())
    mappings = {column: mapping for column, mapping in entry['field_mapping'].items() if column not in gaps}
    expanded = entry.get('expand_relations', [])
    if expanded:
        if any(isinstance(mapping, dict) and mapping.get('relation_field') in expanded and column in gaps
               for column, mapping in entry['field_mapping'].items()):
            raise ValueError('展开关联缺少完整映射或查询证据')
        projected_rows = []
        for row in rows:
            identifiers = [_relation_ids(row[field]) for field in expanded]
            for field, values in zip(expanded, identifiers):
                if not values:
                    projection['warnings'].append(dict(kind='display', column=field,
                        reason='部分配置头未设置该关联，已保留配置头并将关联值留空'))
            choices = [values or [None] for values in identifiers]
            for combination in product(*choices):
                projected_rows.append(dict(row, **{
                    field: [value] if value is not None else False
                    for field, value in zip(expanded, combination)}))
    else:
        projected_rows = rows
    # 导航链接属于模板结构，不能单独构成业务数据行。
    business_keys = {column['key'] for column in page['columns'] if column.get('header') != '返回调研清单'}
    if rows and not business_keys.intersection(mappings):
        projection['warnings'].append(dict(kind='mapping_empty',
            reason=f'已核实主查询 {len(rows)} 条记录，但全部业务列缺少可用映射，无法形成业务数据行'))
    else:
        projection['values'] = [{column: _column_value(entry, column, row, mapping, queries)
                                 for column, mapping in mappings.items()} for row in projected_rows]
    if parent := entry.get('parent_only'):
        try:
            head_mappings = {key: spec['target_field'] for key, spec in mappings.items()
                             if key in business_keys and isinstance(spec, dict)
                             and spec.get('query') == parent['query']
                             and spec.get('relation_field') == parent['relation_field']
                             and not {'where', 'aggregate'} & spec.keys()}
            projection['parent_values'] = _parent_only_values(parent, rows, queries, head_mappings)
            if not rows and projection['parent_values'] and scope_verified:
                projection['reason'] = '已核实存在配置头，其明细查询结果为零'
        except (ValueError, KeyError, TypeError) as exc:
            warning = '无明细配置头未单列：' + str(exc)
            projection['warnings'].append(dict(kind='parent_only', reason=warning))
            if not rows and scope_verified:
                projection['reason'] = '明细查询结果为零；' + warning
    return projection


def _parent_only_values(parent, rows, queries, mappings):
    """只将已读父记录和完整子表查询中确认的零明细分开投影。"""
    name, field = parent['query'], parent['relation_field']
    parents = queries.get(name)
    domains = queries.get((None, 'child_domains'), [])
    if parents is None or len(domains) != 1:
        raise ValueError('缺少父记录或包含停用数据的完整子表查询')
    ids = {head['id'] for head in parents}
    domain = domains[0]
    clauses = [term for term in domain if isinstance(term, list) and term[:2] == [field, 'in']]
    if (len(domain) != 1 or len(clauses) != 1 or len(clauses[0]) != 3
            or not isinstance(clauses[0][2], list)
            or any(type(i) is not int for i in clauses[0][2]) or set(clauses[0][2]) != ids):
        raise ValueError('子表查询必须仅按全部父 ID 筛选')
    linked = [_relation_ids(row[field]) for row in rows]
    if any(len(refs) != 1 or refs[0] not in ids for refs in linked):
        raise ValueError('明细父 ID 不属于已核实的父记录集合')
    with_details = {refs[0] for refs in linked}
    unmatched = [head for head in parents if head['id'] not in with_details]
    if unmatched and not mappings:
        raise ValueError('缺少可展示的头字段映射')
    return [{key: _mapped_value(head, spec, queries) for key, spec in mappings.items()} for head in unmatched]


_RECOVERY_ACTIONS = {
    'declaration': '按 attachment_guidance 补齐采集页，修正重复页、状态及输入结构，再预检。',
    'collection': '依据原始列指引定位主模型与关联字段，先查最小字段，再补齐字段和分页；记录实际失败及影响范围。',
    'no_list': '核对当前正式员工或角色名单及来源；有名单则按名单采集，无名单须提供当前依据。',
    'scope_access': '核对模型、实际domain与读取权限证据；适用范围待确认时声明 unresolved 并保留范围原因，无公司字段不强加公司条件。',
    'evidence_mapping': '核对真实查询身份、原始行摘要、分页及记录ID；映射缺口逐列留空并披露，不能修改原始返回行或将真实性失败降级为列警告。',
    'column_notes': '核对空列原始值与映射；确实为空时填写 column_notes，未读取字段应补查，不能写成系统为空。',
}


def delivery_evidence_blockers(workspace, report, state, *, page_results=None):
    """正式保存前列出所有页及配置存在性查询的具体阻塞。"""
    template = load_template(report['basis']['module'])
    book = qa_workbook._load(state['path']) if state.get('path') else qa_workbook._source_workbook(state['module'])
    try:
        pages = _business_pages(book, template)
    finally:
        book.close()
    try:
        entries = _collection_entries(report.get('configuration_attachments'), pages)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        if page_results is not None:
            page_results.extend(dict(sheet=name, question_ids=page['question_ids'],
                collection_status=None, status='blocked', row_count=None, exportable_row_count=0,
                scope_verified=False, warnings=[], stage='declaration',
                reason=str(exc), next_action=_RECOVERY_ACTIONS['declaration'])
                for name, page in pages.items() if page['question_ids'])
        raise
    blockers = []
    for name, page in pages.items():
        if not page['question_ids']:
            continue  # 材料登记不属于系统配置存在性，原说明保留。
        entry = entries[name]
        status = entry['collection_status']
        result = dict(sheet=name, question_ids=page['question_ids'], collection_status=status,
                      status='blocked', row_count=None, exportable_row_count=0,
                      scope_verified=False, warnings=[])
        stage = 'collection'
        try:
            if status == 'no_list':
                stage = 'no_list'
                _verify_no_list(workspace, entry, page, state)
                result['presence_reason'] = '未提供名单：' + entry['collection_reason']
            else:
                if status not in {'collected', 'empty'} and not (status == 'scope_unresolved' and entry.get('pages')):
                    raise ValueError(entry['collection_reason'])
                stage = 'scope_access'
                validate_query_review(workspace, entry, page, report, state, allow_unresolved=True)
                stage = 'evidence_mapping'
                projection = _collection_projection(workspace, entry, page, report, state)
                rows, reason = projection['rows'], projection['reason']
                if rows is None:
                    raise ValueError(reason)
                stage = 'column_notes'
                for column in entry['field_mapping']:
                    if column in projection['column_gaps']:
                        continue
                    if (projection['values'] and all(row[column] is _UNSET for row in projection['values'])
                            and not entry.get('column_notes', {}).get(column)):
                        raise ValueError('空列缺少可核验说明：' + column)
                result.update(presence=_projection_presence(projection), presence_reason=reason,
                    row_count=len(rows), exportable_row_count=len(projection['values']),
                    scope_verified=projection['scope_verified'], warnings=projection['warnings'],
                    scope_reason=entry['query_review']['scope_reason'], query_domain=entry['query_review']['domain'],
                    evidence_refs=[part['evidence_ref'] for part in entry['pages']])
                if 'parent_only' in entry:
                    result['parent_only_count'] = len(projection['parent_values'])
            result.update(status='ready_with_gaps' if result['warnings'] else 'ready',
                          stage='verified', reason=entry['collection_reason'],
                          next_action='复核原始指引与未映射列；技术预检通过不代表业务验收通过。')
        except (ValueError, KeyError, TypeError, OSError) as exc:
            result.update(stage=stage, reason=str(exc), next_action=_RECOVERY_ACTIONS[stage])
            blockers.append(dict(sheet=name, question_ids=page['question_ids'], reason=str(exc),
                                 stage=stage, next_action=_RECOVERY_ACTIONS[stage]))
        if page_results is not None:
            page_results.append(result)
    for entry in report.get('configuration_evidence', []):
        qid = entry.get('question_id')
        try:
            validate_query_review(workspace, entry, dict(question_ids=[qid]), report, state)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            blockers.append(dict(question_ids=[qid], reason=str(exc)))
    return blockers


def _remark(question_id, result, reason, items):
    """保留题级事实；附件取证缺口显式标明范围，不混作题级结论。"""
    text = (reason or '').strip()
    text = re.sub(r'^' + re.escape(result) + r'\s*[:：；，]\s*', '', text, count=1)
    facts = list(dict.fromkeys(part.strip() for part in re.split(r'[；\n]+', text) if part.strip()))
    unknown = {}
    for item in items:
        if item.get('unmapped_columns'):
            unknown.setdefault('附件未映射列留空', []).append(item['sheet'])
        if item['status'] == '未知':
            if result in {'通过', '无需配置'} and item['reason'] == '尚未取得并核实完整系统配置':
                continue
            unknown.setdefault(item['reason'], []).append(item['sheet'])
    for explanation, sheets in unknown.items():
        # 全部关联页同因未核实，无须逐页重复；部分范围保留原工作表名。
        detail = explanation if len(sheets) == len(items) else '、'.join(sheets) + '：' + explanation
        if detail.rstrip('。') not in {fact.rstrip('。') for fact in facts}:
            facts.append('附件取证：' + detail)
    remark = ''
    for fact in facts:
        if remark and not remark.endswith(('。', '！', '？')):
            remark += '；'
        remark += fact
    return remark


def _inspection_cell(cell):
    font = copy(cell.font)
    font.name, font.scheme, font.charset = '微软雅黑', None, 134
    cell.font = font
    alignment = copy(cell.alignment)
    alignment.wrap_text = True
    cell.alignment = alignment


def build_appendices(workspace, module, report, directory, stem, *, multiple=False, evidence_gaps=None,
                     question_results=None, _state=None):
    """在暂存目录构建 A/B；待发布登记交由外层发布事务处理。"""
    root, directory = qa_store._workspace(workspace), Path(directory)
    template = load_template(module)
    basis = report.get('basis', {})
    if basis.get('module', module) != module:
        raise ValueError('附录模块与报告依据不一致')
    blank = ('scope_id' in basis and 'answer_version' in basis and basis['scope_id'] is None and basis['answer_version'] is None)
    state = _state if _state is not None else qa_store.read_inspection_qa(
        root, module, basis.get('scope_id'), scope=report.get('scope') if blank else None)
    if state['scope_mode'] == 'multiple':
        raise ValueError('多个业务范围必须分别构建附录，请指定范围')
    if any(key in basis and basis[key] != state[key] for key in ('scope_id', 'template_revision', 'answer_version')):
        raise ValueError('附录范围或答卷版本与报告依据不一致')
    if not state['answer_version'] and report.get('scope'):
        state = {**state, 'scope': qa_store.normalize_scope(report['scope'])}
    directory.mkdir(parents=True, exist_ok=True)
    label = {'expense': '费用', 'general-ledger': '总账'}[module] if multiple else ''
    names = dict(research_workbook=f'{stem}_附录A_{label}调研清单.xlsx',
                 configuration_workbook=f'{stem}_附录B_{label}配置检查清单.xlsx')
    a, b = directory / names['research_workbook'], directory / names['configuration_workbook']
    pending = []
    if state['answer_version']:
        shutil.copyfile(state['path'], a)
    else:
        export_id = uuid.uuid4().hex
        metadata = qa_store._metadata(root, template, state['scope_id'], None, export_id, 0)
        baseline = qa_workbook.build_workbook(a, template, [], metadata)
        qa_workbook.verify_snapshot(a, template, [], metadata)
        registry = qa_store._base(root, module) / 'exports' / (export_id + '.json')
        registration = dict(metadata=metadata, baseline=baseline, scope=state['scope'], revisions={}, completeness={})
        pending.append(dict(path=str(registry.relative_to(root)), content=qa_store._json(qa_store._envelope(registration))))
    book = qa_workbook._load(a)
    source_book = None
    try:
        registration = qa_store._project_export(book, a, template, state) if state['answer_version'] else None
        if registration:
            registry = qa_store._base(root, module) / 'exports' / (registration['metadata']['export_id'] + '.json')
            pending.append(dict(path=str(registry.relative_to(root)), content=qa_store._json(qa_store._envelope(registration))))
        pages = _business_pages(book, template)
        _rename_main(book)
        main = book.worksheets[0]
        rows = qa_workbook.question_rows(main, template['layout']['header_row'], template)
        width = main.max_column
        for cell in main[template['layout']['header_row']]:
            if cell.value == '状态':
                cell.value = '调研状态'
        for offset, header in enumerate(('检查结果', '配置项统计状态', '备注', '配置采集说明'), 1):
            cell = main.cell(template['layout']['header_row'], width + offset, header)
            cell._style = copy(main.cell(template['layout']['header_row'], width)._style)
            _inspection_cell(cell)
            main.column_dimensions[get_column_letter(width + offset)].width = 18 if offset in {1, 2} else 65
        records = {r['question_id']: r for r in report.get('records', [])}
        by_sheet = _collection_entries(report.get('configuration_attachments'), pages)
        per_question = {qid: [] for qid in rows}
        gaps_by_sheet = {item['sheet']: item['reason'] for item in (evidence_gaps or []) if item.get('sheet')}
        for name, page in pages.items():
            sheet = book[name]
            navigation_column = next((column['column'] for column in page['columns']
                                      if column['header'] == '返回调研清单'), None)
            navigation_link = (copy(sheet.cell(page['header_row'], navigation_column).hyperlink)
                               if navigation_column else None)
            _clear_page(sheet, page)
            if name in gaps_by_sheet:
                projection = dict(rows=None, values=[], reason=gaps_by_sheet[name],
                                  column_gaps={}, warnings=[], scope_verified=False)
            else:
                projection = _collection_projection(root, by_sheet[name], page, report, state)
            values, reason = projection['values'], projection['reason']
            status = _projection_presence(projection)
            unmapped = projection['column_gaps'] if projection['rows'] is not None else {}
            for qid in page['question_ids']:
                per_question[qid].append(dict(status=status, reason=reason, sheet=name, unmapped_columns=unmapped,
                    warnings=projection['warnings'], scope_verified=projection['scope_verified'],
                    row_count=len(projection['rows']) if projection['rows'] is not None else None,
                    exportable_row_count=len(values),
                    collection_status=by_sheet[name]['collection_status'], collection_reason=by_sheet[name]['collection_reason'],
                    evidence_refs=[p.get('evidence_ref') for p in by_sheet.get(name, {}).get('pages', [])]))
            for column in page['columns']:
                if column['header'] == '返回调研清单':
                    sheet.cell(page['header_row'], column['column']).hyperlink = (
                        navigation_link or '#' + quote_sheetname(main.title) + '!A1')
                note = '\n'.join(dict.fromkeys(note for note in
                    [by_sheet[name].get('column_notes', {}).get(column['key']), unmapped.get(column['key'])]
                    + [warning['reason'] for warning in projection['warnings']
                       if warning.get('kind') == 'display' and warning.get('column') == column['key']] if note))
                if note:
                    sheet.cell(page['header_row'], column['column']).comment = Comment(note.strip(), '巡检')
            first = min(c['column'] for c in page['columns'])
            for warning in projection['warnings']:
                if warning.get('column'):
                    continue
                cell = sheet.cell(page['header_row'], first)
                note = (cell.comment.text + '\n') if cell.comment else ''
                cell.comment = Comment(note + warning['reason'], '巡检')
            if values:
                for row, values_row in enumerate(values, page['header_row'] + 1):
                    for column in page['columns']:
                        if column['key'] not in values_row:
                            continue
                        value = values_row[column['key']]
                        if isinstance(value, (dict, list)):
                            value = json.dumps(value, ensure_ascii=False)
                        cell = qa_workbook._text_cell(sheet, row, column['column'], value)
                        _inspection_cell(cell)
                        alignment = copy(cell.alignment)
                        alignment.vertical = 'top'
                        cell.alignment = alignment
                    # 按列宽及显式换行估算可读行高，避免旧模板默认行高遮住关联明细。
                    lines = 1
                    for column in page['columns']:
                        cell = sheet.cell(row, column['column'])
                        column_width = max(1, (sheet.column_dimensions[cell.column_letter].width or 13) - 2)
                        wrapped = sum(max(1, math.ceil(sum(2 if unicodedata.east_asian_width(ch) in 'WF' else 1
                            for ch in part) / column_width)) for part in str(cell.value or '').split('\n'))
                        lines = max(lines, wrapped)
                    sheet.row_dimensions[row].height = min(409, max(18, lines * 15))
            elif page['business_kind'] == 'employee':
                if source_book is None:
                    source_book = qa_workbook._source_workbook(module)
                _restore_empty_list_grid(sheet, source_book[name], page)
            if not values:
                first = min(c['column'] for c in page['columns'])
                cell = sheet.cell(page['header_row'], first)
                note = (cell.comment.text + '\n') if cell.comment else ''
                cell.comment = Comment(note + by_sheet[name]['collection_status'] + '：'
                    + by_sheet[name]['collection_reason'] + '；' + reason, '巡检')
            first_col = min(c['column'] for c in page['columns'])
            last_col = max(c['column'] for c in page['columns'])
            region = f'{get_column_letter(first_col)}{page["header_row"]}:{get_column_letter(last_col)}{sheet.max_row}'
            sheet.auto_filter.ref = region
            if parent_values := projection.get('parent_values'):
                row = sheet.max_row + (1 if page['business_kind'] == 'role' else 2)
                for row, parent_row in enumerate(parent_values, row):
                    _inspection_cell(qa_workbook._text_cell(sheet, row, first_col, '0 条明细'))
                    for column in page['columns']:
                        if column['column'] != first_col and column['key'] in parent_row:
                            _inspection_cell(qa_workbook._text_cell(
                                sheet, row, column['column'], parent_row[column['key']]))
            sheet.print_area = f'{get_column_letter(first_col)}{page["header_row"]}:{get_column_letter(last_col)}{sheet.max_row}'
            sheet.print_title_rows = f'{page["header_row"]}:{page["header_row"]}'
            sheet.freeze_panes = f'A{page["header_row"] + 1}'
        verified = _configuration_presence(root, report, state, per_question, evidence_gaps or [])
        if question_results is None:
            question_results = report_summary.build_entry(
                state, report, {}, dict(names, verified_configuration=verified))['question_results']
        if set(question_results) != set(rows):
            raise ValueError('配置项统计状态未覆盖附录全部问题')
        for qid, items in per_question.items():
            if len(verified[qid]['observations']) > len(items) and verified[qid]['status'] in {'存在', '空'}:
                items = [dict(item, reason='业务附件列映射尚未核实')
                         if item['reason'] in {'尚未取得并核实完整系统配置', '采集未完成：尚未取得并核实完整系统配置'} else item for item in items]
            record = records.get(qid, {})
            statistic = question_results[qid]
            result, category = statistic['result'], statistic['category']
            if result not in report_summary.RESULTS or category not in report_summary.CONFIGURATION_CLASSES:
                raise ValueError(f'题级检查结果或配置项统计状态无效：{qid}')
            _inspection_cell(qa_workbook._text_cell(main, rows[qid], width + 1, result))
            _inspection_cell(qa_workbook._text_cell(main, rows[qid], width + 2, category))
            remark = _remark(qid, result, record.get('reason'), items)
            _inspection_cell(qa_workbook._text_cell(main, rows[qid], width + 3, remark))
            # 展示模型提交的采集原因与列缺口，不据此改写题级结果。
            explanations = []
            for item in items:
                details = list(dict.fromkeys([item['collection_reason'], item['reason']]))
                details.extend(f'{column}：{reason}' for column, reason in item['unmapped_columns'].items())
                details.extend(warning['reason'] for warning in item.get('warnings', [])
                               if warning.get('kind') != 'mapping' and warning['reason'] not in details)
                explanations.append(item['sheet'] + '：' + '；'.join(details))
            if statistic['presence'] == '未知':
                reason = statistic.get('presence_reason') or verified[qid].get('reason')
                explanations.append('配置存在性待核实：' + reason)
            explanation = '\n'.join(explanations)
            cell = qa_workbook._text_cell(main, rows[qid], width + 4, explanation)
            _inspection_cell(cell)
            if remark or explanation:
                lines = max(sum(max(1, math.ceil(sum(2 if unicodedata.east_asian_width(ch) in 'WF' else 1
                    for ch in part) / 63)) for part in text.split('\n')) for text in (remark, explanation))
                main.row_dimensions[rows[qid]].height = min(409, max(
                    main.row_dimensions[rows[qid]].height or 18, lines * 15))
        main.print_area = f'A1:{get_column_letter(width + 4)}{main.max_row}'
        if qa_workbook.META_SHEET in book:
            del book[qa_workbook.META_SHEET]
        for name in (qa_workbook.LINKS_SHEET, qa_workbook.ATTACHMENTS_SHEET):
            if name in book:
                sheet = book[name]
                if sheet.max_row > 1:
                    sheet.delete_rows(2, sheet.max_row - 1)
                sheet.sheet_state = 'veryHidden'
        metadata = dict(format=INSPECTION_FORMAT, module=module, research_workbook=a.name,
            scope_id=state['scope_id'], scope=state['scope'], answer_version=state['answer_version'],
            template_revision=state['template_revision'], version_label=state['version_label'],
            research_sha256=hashlib.sha256(a.read_bytes()).hexdigest())
        meta = book.create_sheet(INSPECTION_SHEET)
        meta['A1'] = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
        meta.sheet_state = 'veryHidden'
        book.save(b)
    finally:
        book.close()
        if source_book is not None:
            source_book.close()
    return dict(names, pending_registrations=pending, verified_configuration=verified,
        **{key: state[key] for key in ('module', 'scope_id', 'scope', 'answer_version', 'template_revision',
                                      'version_label', 'version_number', 'version_created_at')})
