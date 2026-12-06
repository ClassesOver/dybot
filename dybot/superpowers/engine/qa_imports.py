"""用户上传附件的不可变导入快照、关联候选和确认卡片。"""

import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

from . import qa_store, qa_workbook
from .qa_completion import data_rows, _has_navigation_column
from .qa_templates import (load_template, load_template_revision, template_modules,
                           template_revisions, question_mapping, _business_question)
from .storage import atomic_write, record_lock


_RESERVED = {qa_workbook.META_SHEET, qa_workbook.LINKS_SHEET, qa_workbook.MATERIALS_SHEET, '_dy_attachments'}
_QUESTION_ID = re.compile(r'(?<![A-Za-z0-9-])(?:DY-[A-Z]+-\d+(?:-\d+)?|GL-\d+-\d+(?:-\d+)?)(?![A-Za-z0-9-])')
MAX_IMPORT_FILE_BYTES = 16 * 1024 * 1024


def _directory(root, import_id):
    if not isinstance(import_id, str) or not re.fullmatch(r'[a-f0-9]{32}', import_id):
        raise ValueError('导入标识无效')
    return qa_store._path(root, '.dy_superpowers', 'research-imports', import_id)


def _current(root, module, scope_id, *, scope=None):
    state = qa_store.read_inspection_qa(root, module, scope_id, scope=scope if scope_id is None else None)
    if state['scope_mode'] == 'multiple':
        raise ValueError('存在多个调研范围，请指定 scope_id')
    return state


def _module(book, module):
    if module:
        return load_template(module)
    if qa_workbook.META_SHEET in book.sheetnames:
        try:
            return load_template(json.loads(book[qa_workbook.META_SHEET]['A1'].value)['module'])
        except (KeyError, TypeError, ValueError):
            pass
    values = {str(cell.value) for row in book.worksheets[0] for cell in row if cell.value}
    matches = [name for name in template_modules()
               if any(question['question_id'] in values for question in load_template(name)['questions'])]
    if len(matches) != 1:
        raise ValueError('无法确定调研模块，请指定 module')
    return load_template(matches[0])


def _headers(sheet, template):
    for row in sheet.iter_rows():
        values = [str(cell.value) if cell.value is not None else '' for cell in row]
        for page in template['attachments']:
            if all(header in values for header in page['headers']):
                return row[0].row, values
    for row in sheet.iter_rows():
        if any(cell.value is not None for cell in row):
            return row[0].row, [str(cell.value) if cell.value is not None else '' for cell in row]
    return 1, []


def _candidates(sheet, headers, template, context, answered):
    values = [str(cell.value) for row in sheet for cell in row if cell.value is not None]
    text = '\n'.join([sheet.title, *values])
    words = set(values)
    # 题号按边界匹配，避免 DY-EXP-01-1 与 DY-EXP-01-10 混淆。
    identifiers = set(_QUESTION_ID.findall(text))
    answered = set(answered) | set(context.get('answered_question_ids', []))
    group = context.get('question_group') or context.get('current_group')
    mentions = context.get('mentions', [])
    if isinstance(mentions, str):
        mentions = [mentions]
    ranked = []
    for question in template['questions']:
        qid = question['question_id']
        reasons, fields, scores = [], [], []
        def match(score, reason, field):
            scores.append(score)
            reasons.append(reason)
            fields.append(field)
        if qid in identifiers:
            match(1, '文件含固定题号', qid)
        if question['check_order'] in identifiers:
            match(2, '文件含检查编号', question['check_order'])
        for name in question['attachment_names']:
            if name == sheet.title or name in words:
                match(2, '文件含附件编号或模板附件名称', name)
        if qid in answered:
            match(3, '当前会话已回答此问题', qid)
        if group and group in (question['check_order'], question['config_item']):
            match(4, '属于当前问题组', str(group))
        page_headers = {header for page in template['attachments']
                        if page['name'] in question['attachment_names'] for header in page['headers']}
        overlap = sorted((set(headers) & page_headers) - {'序号', '备注', '备用字段1', '备用字段2', '备用字段3'})
        if overlap:
            match(5, '匹配模板表头', '、'.join(overlap))
        if question['config_item'] in text:
            match(5, '匹配配置项', question['config_item'])
        apps = re.findall(r'[a-z][a-z0-9]*(?:_[a-z0-9]+)+', question['question'])
        for app in apps:
            if app in text:
                match(5, '匹配应用名称', app)
        for mention in mentions:
            if isinstance(mention, str) and mention and mention in question['question']:
                match(6, '用户当前会话提及', mention)
        if not scores:
            continue
        score = min(scores)
        ranked.append({'question_id': qid, 'question': question['question'], 'match_reasons': reasons,
                       'match_fields': fields, 'confidence': 'high' if score <= 2 else 'medium' if score <= 4 else 'low',
                       'conflicts': [], 'missing_information': [], '_rank': score})
    ranked.sort(key=lambda item: item['_rank'])
    for item in ranked:
        item.pop('_rank')
        if len(ranked) > 1:
            item['conflicts'].append('存在多个候选问题，须由用户选择')
    return ranked


def load_import(workspace, import_id):
    """读取并验证工作区快照，不访问原始外部路径。"""
    root = qa_store._workspace(workspace)
    directory = _directory(root, import_id)
    manifest = qa_store._open_envelope(qa_store._path(root, str(directory.relative_to(root)), 'manifest.json'))
    if manifest.get('import_id') != import_id:
        raise ValueError('导入快照身份不一致')
    for filename, expected in manifest['hashes'].items():
        path = qa_store._path(root, str(directory.relative_to(root)), filename)
        if qa_store._file_digest(path) != expected:
            raise ValueError('导入快照摘要不一致')
    source = qa_store._path(root, str(directory.relative_to(root)), manifest['source_file'])
    if qa_store._file_digest(source) != manifest['source_sha256']:
        raise ValueError('上传文件摘要不一致')
    normalized = qa_store._read_json(directory / 'normalized.json')
    candidates = qa_store._read_json(directory / 'candidates.json')
    for item in candidates['attachments']:
        if _has_navigation_column(item):
            rows = normalized['sheets'][item['sheet_index']]['rows'][item['header_row']:]
            rows = data_rows({'headers': item['headers'], 'rows': rows}, {})
            item.update(row_count=len(rows), preview=rows[:5])
    return {'manifest': manifest, 'normalized': normalized,
            'candidates': candidates, 'directory': directory,
            'source_path': source, 'workbook_path': directory / manifest['workbook_file']}


class ImportRegistrationError(ValueError):
    """历史导入的登记无法验证。"""


def _source_template(root, book, template, mode):
    """有登记时验证历史登记，无登记时按唯一业务结构识别。"""
    if qa_workbook.META_SHEET in book.sheetnames:
        try:
            metadata = json.loads(book[qa_workbook.META_SHEET]['A1'].value)
        except (ValueError, TypeError) as exc:
            raise ValueError('答卷登记元数据损坏') from exc
        if not isinstance(metadata, dict):
            raise ValueError('答卷登记元数据格式无效')
        if (metadata.get('format') != 'dy-template-qa-v1'
                or metadata.get('workspace_id') != qa_store.workspace_id_for(root)
                or metadata.get('module') != template['module']):
            raise ValueError('答卷登记或工作区身份不匹配')
        source = load_template_revision(template['module'], metadata.get('template_revision'))
        sid, export_id = qa_store._scope_id(metadata.get('scope_id')), metadata.get('export_id')
        if isinstance(export_id, str) and export_id.startswith('version-'):
            version = metadata.get('base_version')
            if not sid or export_id != 'version-' + str(version):
                raise ValueError('历史版本答卷登记无效')
            _, _, registration = qa_store._snapshot(root, source, sid, version=version)
        elif isinstance(export_id, str) and qa_store._VERSION.fullmatch(export_id):
            registry = qa_store._path(root, str(qa_store._base(root, template['module']).relative_to(root)),
                                      'exports', export_id + '.json')
            registration = qa_store._open_envelope(registry)
        else:
            raise ValueError('答卷未登记')
        if registration['metadata'] != metadata:
            raise ValueError('答卷登记元数据被修改')
        qa_workbook.extract_candidates(book, source, registration)
        return source, 'verified', sid, registration['revisions']
    if mode != 'full_workbook':
        return template, 'unregistered', None, None
    matches = []
    for revision in template_revisions(template['module']):
        candidate = load_template_revision(template['module'], revision)
        try:
            rows = qa_workbook.question_rows(book.worksheets[0], candidate['layout']['header_row'], candidate)
            if '调研问题编号' in candidate['layout']['headers']:
                text_col = candidate['layout']['headers'].index('调研问题') + 1
                headers = candidate['layout']['headers']
                guide_header = '答案填写指引' if '答案填写指引' in headers else '填写指引'
                guide_col = headers.index(guide_header) + 1
                if any(book.worksheets[0].cell(rows[q['question_id']], text_col).value != q['question']
                       or (book.worksheets[0].cell(rows[q['question_id']], guide_col).value or '') != q['extraction_guide']
                       for q in candidate['questions']):
                    continue
            # 无登记文件不能只凭题号和题文认定版本；核对该定义的全部只读业务列。
            headers = candidate['layout']['headers']
            editable = {'答案', '状态', '本轮补充或修订', '调研状态'}
            if any(book.worksheets[0].cell(rows[q['question_id']], col).value
                   != candidate['layout']['rows'][q['row'] - 1][col - 1]
                   for q in candidate['questions'] for col, header in enumerate(headers, 1)
                   if header not in editable):
                continue
            for page in candidate['attachments']:
                if page['name'] in book.sheetnames:
                    qa_workbook.attachment_columns(book[page['name']], page['headers'])
        except (ValueError, KeyError, IndexError):
            continue
        matches.append(candidate)
    profiles = {qa_store._digest_json([_business_question(candidate, question) for question in candidate['questions']])
                for candidate in matches}
    if len(profiles) != 1:
        raise ValueError('未知或歧义答卷结构，无法唯一匹配已知历史模板')
    # 指纹变更不会改变可填写结构；无登记时选择相同业务结构的最新定义。
    return matches[0], 'unregistered', None, None


def _migrated_revisions(records, baseline, question_map=None):
    """只有同一来源问题和旧修订的继承证据，才能转换乐观锁引用。"""
    current = {record['question_id']: record for record in records}
    mapping = question_map if question_map is not None else {qid: qid for qid in set(baseline) | set(current)}
    source_ids = {target: source for source, target in mapping.items()}
    revisions, conflicts = {}, []
    for qid in sorted(set(source_ids) | set(current)):
        source_qid = source_ids.get(qid)
        previous = baseline.get(source_qid)
        record = current.get(qid)
        provenance = record.get('migration', {}) if record else {}
        proven = (previous is not None and provenance.get('source_revision') == previous
                  and provenance.get('source_question_id', qid) == source_qid
                  and provenance.get('target_question_id', qid) == qid)
        if record and ((record['revision'] == previous and source_qid == qid) or proven):
            revisions[qid] = record['revision']
        else:
            revisions[qid] = previous
            if record is not None or previous is not None:
                conflicts.append(qid)
    return revisions, conflicts


def import_upload(workspace, path, *, module=None, scope_id=None, mode='full_workbook', session_id=None, context=None,
                  _source_filename=None, _migration_baseline=None, _source_import_id=None, _source_template_revision=None):
    """复制上传文件并返回只读候选；原始文件与语义快照同时留存。"""
    if mode not in ('full_workbook', 'attachment_only'):
        raise ValueError('导入模式无效')
    root = qa_store._workspace(workspace)
    if isinstance(path, str) and '\x00' in path:
        raise ValueError('导入路径无效')
    source = Path(path)
    if not source.is_absolute():
        source = qa_store._path(root, str(source))
    elif source.is_symlink():
        raise ValueError('导入文件不得为符号链接')
    suffix = source.suffix.lower()
    if suffix not in ('.xlsx', '.csv') or (suffix == '.csv' and mode != 'attachment_only'):
        raise ValueError('完整答卷须为 XLSX，独立附件支持 XLSX 或 CSV')
    if not source.is_file():
        raise ValueError('导入文件不存在')
    if source.stat().st_size > MAX_IMPORT_FILE_BYTES:
        raise ValueError('导入文件超过 16 MiB 上限')
    raw = source.read_bytes()
    filename = _source_filename or source.name
    if suffix == '.csv':
        book = Workbook()
        sheet = book.active
        sheet.title = re.sub(r'[\[\]:*?/\\]', '_', Path(filename).stem)[:31] or '清单'
        try:
            content = raw.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = raw.decode('gb18030')
        for row, values in enumerate(csv.reader(io.StringIO(content)), 1):
            for col, value in enumerate(values, 1):
                qa_workbook._text_cell(sheet, row, col, value)
    else:
        book = qa_workbook._load(io.BytesIO(raw))
    try:
        from .report_appendices import reject_inspection_workbook
        reject_inspection_workbook(book)
        template = _module(book, module)
        try:
            source_template, registration, registered_scope, registered_revisions = _source_template(root, book, template, mode)
        except (ValueError, OSError) as exc:
            if _source_import_id is None:
                raise
            raise ImportRegistrationError(str(exc)) from exc
        if scope_id is not None and registered_scope is not None and scope_id != registered_scope:
            raise ValueError('上传答卷登记范围与所选范围不一致')
        blank_scope = None
        if registration == 'verified' and registered_scope is None and qa_workbook.META_SHEET in book:
            metadata = json.loads(book[qa_workbook.META_SHEET]['A1'].value)
            if metadata.get('base_version') is None:
                registry = qa_store._base(root, template['module']) / 'exports' / (metadata['export_id'] + '.json')
                blank_scope = qa_store._open_envelope(registry).get('scope')
        state = _current(root, template['module'], scope_id or registered_scope, scope=blank_scope)
        revisions = {record['question_id']: record['revision'] for record in state['records']}
        revision_conflicts = []
        baseline = _migration_baseline if _migration_baseline is not None else registered_revisions
        mapping_template = (load_template_revision(template['module'], _source_template_revision)
                            if _source_template_revision else source_template)
        question_map = question_mapping(source_template, template)
        if baseline is not None:
            baseline_map = question_mapping(mapping_template, template)
            revisions, revision_conflicts = _migrated_revisions(state['records'], baseline, baseline_map)
        context = context or {}
        identity = {'source_sha256': qa_store._digest(raw), 'module': template['module'],
                    'template_revision': template['revision'], 'scope_id': state['scope_id'],
                    'base_version': state['answer_version'], 'mode': mode, 'session_id': session_id,
                    'context': context, 'source_filename': filename}
        if _source_import_id is not None:
            identity['source_import_id'] = _source_import_id
        import_id = qa_store._digest_json(identity)[:32]
        directory = _directory(root, import_id)
        answers, pending = [], []
        if mode == 'full_workbook':
            rows = qa_workbook.question_rows(book.worksheets[0], source_template['layout']['header_row'], source_template)
            original_questions = {q['question_id']: q for q in source_template['questions']}
            current_answers = {record['question_id']: record for record in state['records']}
            answer_col = qa_workbook.answer_column(source_template)
            header_row = source_template['layout']['header_row']
            candidate_col = next((col for col in range(1, book.worksheets[0].max_column + 1)
                                  if book.worksheets[0].cell(header_row, col).value == '本轮补充或修订'), None)
            for qid, row in rows.items():
                cell = book.worksheets[0].cell(row, candidate_col or answer_col)
                if candidate_col and cell.value is None:
                    cell = book.worksheets[0].cell(row, answer_col)
                if cell.data_type == 'f':
                    raise ValueError('答卷答案不接受公式，请填写明确文本')
                if cell.value is not None and str(cell.value).strip():
                    target_qid = question_map.get(qid)
                    answer_text = str(cell.value).strip()
                    current = current_answers.get(target_qid)
                    unchanged = current and current.get('answer') == answer_text
                    answer = {'question_id': target_qid or qid, 'answer': answer_text,
                              'research_complete': bool(current.get('research_complete')) if unchanged else False,
                              'expected_revision': revisions.get(target_qid)}
                    if target_qid:
                        answers.append(answer)
                    else:
                        pending.append({**answer, 'question': original_questions[qid]['question'],
                                        'original_question': original_questions[qid],
                                        'reason': '题意、指引、配置含义或附件要求变化，须重新确认'})
        sheets = qa_workbook.describe(book)
        attachments, candidates = [], []
        for index, sheet in enumerate(book.worksheets):
            if (mode == 'full_workbook' and index == 0) or sheet.title in _RESERVED:
                continue
            header_row, headers = _headers(sheet, template)
            matches = _candidates(sheet, headers, template, context, [answer['question_id'] for answer in answers])
            attachment_id = qa_store._digest_json({'import_id': import_id, 'sheet': sheet.title})[:32]
            rows = sheets[index]['rows'][header_row:]
            page = {'headers': headers, 'rows': rows}
            if _has_navigation_column(page):
                rows = data_rows(page, {})
            preview = rows[:5]
            data_region = f'A{header_row + 1}:{get_column_letter(sheet.max_column)}{max(header_row + 1, sheet.max_row)}'
            conflicts = []
            identifiers = set(_QUESTION_ID.findall(
                '\n'.join(str(cell.value) for row in sheet for cell in row if cell.value is not None)))
            known = {q['question_id'] for q in template['questions']} | {q['check_order'] for q in template['questions']}
            unknown = sorted(identifiers - known)
            if unknown:
                conflicts.append('包含当前模块之外或未知题号：' + '、'.join(unknown))
            if sheet.title in {page['name'] for page in template['attachments']}:
                conflicts.append('与模板附件页同名，须确认覆盖或新增工作表')
            duplicate_headers = {header for header in headers if header and headers.count(header) > 1}
            if duplicate_headers:
                conflicts.append('存在重复表头：' + '、'.join(sorted(duplicate_headers)))
            item = {'attachment_id': attachment_id, 'filename': filename, 'sheet': sheet.title,
                    'sheet_index': index, 'headers': headers, 'header_row': header_row,
                    'row_count': len(rows), 'data_region': data_region,
                    'preview': preview, 'candidate_question_ids': [match['question_id'] for match in matches],
                    'match_reasons': matches[0]['match_reasons'] if matches else [],
                    'confidence': matches[0]['confidence'] if matches else 'low', 'conflicts': conflicts,
                    'missing_information': [] if matches else ['尚未关联问题，须由用户选择']}
            attachments.append(item)
            candidates.extend({'attachment_id': attachment_id, **match} for match in matches)
        content_groups = {}
        for item in attachments:
            content_groups.setdefault(qa_store._digest_json(sheets[item['sheet_index']]['rows']), []).append(item)
        for group in content_groups.values():
            if len(group) > 1:
                for item in group:
                    item['conflicts'].append('附件内容重复：' + '、'.join(other['sheet'] for other in group if other is not item))
        result = {'import_id': import_id, 'module': template['module'], 'template_revision': template['revision'],
                  'scope_id': state['scope_id'], 'scope': state['scope'], 'base_version': state['answer_version'],
                  'answers': answers, 'attachments': attachments, 'candidate_bindings': candidates,
                  'can_write_confirmed': False, 'source_sha256': identity['source_sha256'],
                  'migration': {'source_revision': source_template['revision'], 'target_revision': template['revision'],
                                'registration': registration, 'question_id_map': question_map,
                                'pending': pending, 'conflicts': revision_conflicts}}
        directory.parent.mkdir(parents=True, exist_ok=True)
        guard = qa_store._path(root, str(directory.parent.relative_to(root)), import_id + '.guard')
        with record_lock(guard):
            if (directory / 'manifest.json').exists():
                return load_import(root, import_id)['candidates']
            directory.mkdir(exist_ok=True)
            source_file = 'source' + suffix
            destination = qa_store._path(root, str(directory.relative_to(root)), source_file)
            destination.write_bytes(raw)
            if suffix == '.csv':
                book.save(qa_store._path(root, str(directory.relative_to(root)), 'source.xlsx'))
                # Excel 对空值等会归一化，后续校验使用实际持久化工作簿。
                normalized_book = load_workbook(directory / 'source.xlsx')
                try:
                    sheets = qa_workbook.describe(normalized_book)
                finally:
                    normalized_book.close()
            normalized = {'answers': answers, 'sheets': sheets}
            atomic_write(directory / 'normalized.json', qa_store._json(normalized))
            atomic_write(directory / 'candidates.json', qa_store._json(result))
            files = {source_file, 'source.xlsx', 'normalized.json', 'candidates.json'}
            by_sheet = {item['sheet']: item for item in attachments}
            manifest = {**identity, 'import_id': import_id, 'source_file': source_file, 'workbook_file': 'source.xlsx',
                        'file_type': suffix[1:], 'file_size': len(raw), 'revisions': revisions,
                        'imported_at': datetime.now(timezone.utc).isoformat(),
                        'sheets': [{'name': page['name'], 'index': index,
                                    'snapshot_sha256': qa_store._digest_json(page),
                                    'headers': by_sheet.get(page['name'], {}).get('headers', []),
                                    'data_region': by_sheet.get(page['name'], {}).get('data_region'),
                                    'values_sha256': qa_store._digest_json(page['rows']), 'styles_sha256': qa_store._digest_json(page['styles']),
                                    'merges': page['merges'], 'hyperlinks': page['hyperlinks']}
                                   for index, page in enumerate(sheets)],
                        'hashes': {name: qa_store._file_digest(directory / name) for name in files}}
            atomic_write(directory / 'manifest.json', qa_store._json(qa_store._envelope(manifest)))
        return result
    finally:
        book.close()


def migrate_import(workspace, import_id):
    """从原始快照重新导入，旧标识与旧确认摘要不授予新版确认能力。"""
    loaded = load_import(workspace, import_id)
    manifest = loaded['manifest']
    template = load_template(manifest['module'])
    if manifest['template_revision'] == template['revision']:
        return loaded['candidates']
    load_template_revision(manifest['module'], manifest['template_revision'])
    result = import_upload(workspace, loaded['source_path'], module=manifest['module'],
        scope_id=manifest['scope_id'], mode=manifest['mode'], session_id=manifest.get('session_id'),
        context=manifest.get('context'), _source_filename=manifest['source_filename'],
        _migration_baseline=manifest['revisions'], _source_import_id=import_id,
        _source_template_revision=manifest['template_revision'])
    by_sheet = {(entry['sheet_index'], entry['sheet']): entry['attachment_id'] for entry in result['attachments']}
    mapping = {entry['attachment_id']: by_sheet[(entry['sheet_index'], entry['sheet'])]
               for entry in loaded['candidates']['attachments'] if (entry['sheet_index'], entry['sheet']) in by_sheet}
    return {**result, 'migration': {**result.get('migration', {}), 'source_revision': manifest['template_revision'],
                                  'source_import_id': import_id,
                                  'attachment_id_map': mapping}}


def prepare_confirmation(workspace, import_id, attachment_bindings, *, scope, scope_id, answers):
    """生成锁定当前答卷修订及用户选择的确认摘要，不写正式记忆。"""
    loaded = load_import(workspace, import_id)
    manifest = loaded['manifest']
    template = load_template(manifest['module'])
    if template['revision'] != manifest['template_revision']:
        raise ValueError('模板修订已变化，请重新导入')
    state = _current(qa_store._workspace(workspace), manifest['module'], scope_id, scope=scope if manifest.get('base_version') is None else None)
    normalized_scope = qa_store.normalize_scope(scope)
    if state['scope'] is not None and normalized_scope != state['scope']:
        raise ValueError('确认范围与当前范围不一致')
    if state['scope_id'] != manifest['scope_id'] or state['answer_version'] != manifest['base_version']:
        raise ValueError('当前答卷版本或范围已变化，请重新导入并确认')
    if not isinstance(attachment_bindings, list):
        raise ValueError('附件绑定必须为列表')
    values = qa_store._validate_answers(qa_store._workspace(workspace), template, answers, verify_attachments=False)
    if not attachment_bindings and not any(answer['answer'] for answer in values):
        raise ValueError('未绑定附件且没有答案，只能暂存导入候选')
    attachments = {item['attachment_id']: item for item in loaded['candidates']['attachments']}
    question_ids = {question['question_id'] for question in template['questions']}
    seen, cards = set(), []
    for binding in attachment_bindings:
        if not isinstance(binding, dict) or set(binding) != {'attachment_id', 'question_ids', 'action'}:
            raise ValueError('附件绑定须提供 attachment_id、question_ids 和 action')
        attachment_id = binding['attachment_id']
        if attachment_id not in attachments or attachment_id in seen:
            raise ValueError('附件标识未知或重复')
        seen.add(attachment_id)
        ids = binding['question_ids']
        if not isinstance(ids, list) or not ids or any(qid not in question_ids for qid in ids) or len(set(ids)) != len(ids):
            raise ValueError('必须选择有效且不重复的问题')
        if binding['action'] not in ('replace', 'append', 'new_sheet', 'reject'):
            raise ValueError('附件工作表冲突策略无效')
        item = attachments[attachment_id]
        cards.append({**item, **binding, 'will_replace': binding['action'] == 'replace',
                      'will_add_sheet': binding['action'] in ('append', 'new_sheet'),
                      'candidates': [candidate for candidate in loaded['candidates']['candidate_bindings']
                                     if candidate['attachment_id'] == attachment_id]})
    root = qa_store._workspace(workspace)
    memory = qa_store._read_json(Path(state['path']).with_name('memory.json')) if state['path'] else None
    existing = memory.get('attachment_bindings', []) if memory else []
    sid = state['scope_id'] or qa_store._digest(normalized_scope.encode())[:16]
    number = qa_store._next_version_number(root, manifest['module'], sid, template['revision'], memory)
    resolved = qa_store._bind_upload(template, None, existing, loaded, attachment_bindings, number)
    prior = {record['question_id']: record for record in state['records']}
    # 已有页也从当前不可变版本读取，而非从模板中的示例读取。
    resolved = [{**entry, **({'workbook_path': state['path'], 'source_sheet': entry['sheet'],
                 'workbook_sha256': state['workbook_sha256']} if 'workbook_path' not in entry else {})}
                for entry in resolved]
    targets = {entry['attachment_id']: entry['sheet'] for entry in resolved}
    resolved = qa_store._reuse_identical_uploads(qa_store._current_uploads(
        (memory, Path(state['path']).parent, {'hashes': {'answers.xlsx': state['workbook_sha256']}}))
        if memory else [], resolved)
    evaluated = qa_store._evaluate_candidates(template, qa_store._merge_candidates(prior, values),
                                               qa_store._completion_pages(template, resolved))
    completion = [record['completion'] for record in evaluated.values()]
    completion_changes = [{'question_id': qid, 'before': prior[qid]['research_complete'],
        'after': record['research_complete'], 'gaps': record['completion']['gaps']}
        for qid, record in evaluated.items() if qid in prior
        and prior[qid]['research_complete'] != record['research_complete']]
    base_book = qa_workbook._load(state['path']) if state['path'] else qa_workbook._source_workbook(manifest['module'])
    existing_names = set(base_book.sheetnames)
    base_book.close()
    for card in cards:
        card['target_sheet'] = targets[card['attachment_id']]
        card['will_replace'] = card['target_sheet'] in existing_names
        card['will_add_sheet'] = not card['will_replace']
    payload = {'import_id': import_id, 'manifest_sha256': qa_store._file_digest(loaded['directory'] / 'manifest.json'),
               'module': manifest['module'], 'template_revision': manifest['template_revision'],
               'scope': normalized_scope, 'scope_id': state['scope_id'], 'base_version': state['answer_version'],
               'revisions': manifest['revisions'], 'answers': answers, 'attachment_bindings': attachment_bindings,
               'version_number': number, 'target_sheets': targets,
               'completion': completion, 'completion_changes': completion_changes}
    return {**payload, 'confirmation_digest': qa_store._digest_json(payload), 'can_write_confirmed': False,
            'confirmation_card': {'filename': manifest['source_filename'], 'source_sha256': manifest['source_sha256'],
                                  'attachments': cards, 'answers': answers, 'scope': normalized_scope,
                                  'base_version': state['answer_version'], 'completion': completion,
                                  'completion_changes': completion_changes}}


def prepare_batch(workspace, module, uploads, *, scope, scope_id, answers):
    """统一校验多次上传，合并物理工作表后只计算一次完成状态。"""
    root = qa_store._workspace(workspace)
    template = load_template(module)
    state = _current(root, module, scope_id, scope=scope if scope_id is None else None)
    memory = qa_store._read_json(Path(state['path']).with_name('memory.json')) if state['path'] else None
    existing = qa_store._current_uploads((memory, Path(state['path']).parent,
        {'hashes': {'answers.xlsx': state['workbook_sha256']}})) if memory else []
    number = qa_store._next_version_number(root, module,
        state['scope_id'] or qa_store._digest(qa_store.normalize_scope(scope).encode())[:16],
        template['revision'], memory)
    resolved, cards, manifests, loaded_items = list(existing), [], [], []
    seen_imports, candidate_targets = set(), set()
    if not isinstance(uploads, list):
        raise ValueError('上传候选须为列表')
    for entry in uploads:
        if not isinstance(entry, dict) or set(entry) != {'import_id', 'attachment_bindings'}:
            raise ValueError('上传候选须提供 import_id 和 attachment_bindings')
        import_id = entry['import_id']
        if import_id in seen_imports:
            raise ValueError('上传候选标识重复')
        seen_imports.add(import_id)
        preview = prepare_confirmation(root, import_id, entry['attachment_bindings'],
            scope=scope, scope_id=scope_id, answers=answers)
        if preview['module'] != module:
            raise ValueError('上传候选模块不一致')
        loaded = load_import(root, import_id)
        resolved = qa_store._bind_upload(template, None, resolved, loaded, entry['attachment_bindings'], number,
                                         candidate_targets=candidate_targets)
        cards.append({'import_id': import_id, **{key: value for key, value in preview['confirmation_card'].items()
            if key in ('filename', 'source_sha256', 'attachments', 'scope', 'base_version')}})
        manifests.append({'import_id': import_id, 'manifest_sha256': preview['manifest_sha256']})
        loaded_items.append(loaded)
    targets = {(entry['import_id'], entry['attachment_id']): entry['sheet'] for entry in resolved}
    resolved = qa_store._reuse_identical_uploads(existing, resolved)
    for card in cards:
        for attachment in card['attachments']:
            attachment['target_sheet'] = targets[(card['import_id'], attachment['attachment_id'])]
    prior = {record['question_id']: record for record in state['records']}
    values = qa_store._validate_answers(root, template, answers, verify_attachments=False)
    evaluated = qa_store._evaluate_candidates(template, qa_store._merge_candidates(prior, values),
        qa_store._completion_pages(template, resolved))
    for entry in resolved:
        if any(qid not in evaluated for qid in entry['question_ids']):
            raise ValueError('附件绑定的问题尚无已确认答案，请同时提交答案')
    completion = [record['completion'] for record in evaluated.values()]
    context = {'scope_id': state['scope_id'], 'answer_version': state['answer_version']}
    payload = dict(module=module, template_revision=template['revision'], scope=scope,
        uploads=uploads, manifests=manifests, answers=values, completion_context=context,
        version_number=number, completion=completion,
        targets=[{'import_id': entry['import_id'], 'attachment_id': entry['attachment_id'],
                  'sheet': entry['sheet']} for entry in resolved])
    return dict(confirmation_digest=qa_store._digest_json(payload), completion_context=context,
        completion=completion, evaluated=evaluated, uploaded_sheets=resolved,
        confirmation_cards=cards, loaded_imports=loaded_items)
