"""工作区范围内、逐问题并发校验的不可变 QA 版本存储。"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import unicodedata
import uuid
from contextvars import ContextVar
from time import perf_counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from openpyxl.utils.cell import range_boundaries, get_column_letter

from . import qa_workbook
from .qa_templates import MODULE_LABELS, load_template
from .storage import atomic_write, record_lock
from .trace import redact, workspace_id_for


_ID = re.compile(r'^[a-f0-9]{16}$')
_VERSION = re.compile(r'^[a-f0-9]{32}$')
_PERSONAL = re.compile(r'(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
_stage_observer = ContextVar('qa_stage_observer', default=None)


@contextmanager
def observe_stages(observer):
    token = _stage_observer.set(observer)
    try:
        yield
    finally:
        _stage_observer.reset(token)


def _stage_done(stage, started, status='ok'):
    observer = _stage_observer.get()
    if observer is not None:
        observer(stage, round((perf_counter() - started) * 1000, 3), status)


def _timed(stage, operation, *args, **kwargs):
    started, status = perf_counter(), 'ok'
    try:
        return operation(*args, **kwargs)
    except Exception:
        status = 'error'
        raise
    finally:
        _stage_done(stage, started, status)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _digest_json(value):
    return _digest(_json(value).encode())


def _safe_text(value, field):
    if not isinstance(value, str):
        raise ValueError(f'{field} 必须是文本')
    if redact(value) != value or _PERSONAL.search(value):
        raise ValueError(f'{field} 包含敏感值，请先脱敏')
    if any(ord(char) < 32 and char not in '\n\r\t' for char in value):
        raise ValueError(f'{field} 包含非法控制字符')
    return value


def _workspace(workspace):
    root = Path(workspace).absolute()
    if not root.is_dir():
        raise ValueError('工作区必须是已有目录')
    return root.resolve()


def _path(root, *parts):
    path = root.joinpath(*parts)
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise ValueError('路径超出当前工作区') from exc
    if '..' in relative.parts:
        raise ValueError('路径不得越界')
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('工作区材料和存储路径不得包含符号链接')
    if not path.resolve().is_relative_to(root):
        raise ValueError('路径超出当前工作区')
    return path


def _base(root, module):
    return _path(root, '.dy_superpowers', 'modules', module, 'qa')


@contextmanager
def publication_lock(workspace, module, cancel_check=None):
    """与 QA 确认共用模块发布锁；调用方在锁内核对依据并发布交付物。"""
    load_template(module)
    root = _workspace(workspace)
    base = _base(root, module)
    base.mkdir(parents=True, exist_ok=True)
    guard = _path(root, str(base.relative_to(root)), 'publish')
    _path(root, str(base.relative_to(root)), 'publish.lock')
    if cancel_check is None:
        with record_lock(guard):
            yield
    else:
        with record_lock(guard, cancel_check=cancel_check):
            yield


class SaveCancelled(Exception):
    """保存批次在正式版本发布前收到取消请求。"""


def normalize_scope(scope):
    """与保存时相同的范围文本规范化，供读取时比较。"""
    return _scope_text(scope)


def _scope_text(scope):
    text = _safe_text(scope, '适用范围')
    text = re.sub(r'\s*/\s*', '/', unicodedata.normalize('NFKC', text).strip())
    if not text or len(text) > 500:
        raise ValueError('适用范围不能为空或超过500字')
    return text


def _scope_id(value):
    if value is not None and (not isinstance(value, str) or not _ID.fullmatch(value)):
        raise ValueError('范围标识无效')
    return value


def _scope_dir(root, module, sid, revision):
    return _path(root, '.dy_superpowers', 'modules', module, 'qa', 'scopes', sid, revision)


def _next_version_number(root, module, sid, revision, current):
    """仅以已发布指针计数，未发布快照不消耗跨模板修订序号。"""
    numbers = [current.get('version_number') or 0] if current else []
    scope = _path(root, '.dy_superpowers', 'modules', module, 'qa', 'scopes', sid)
    if scope.exists():
        for pointer in scope.glob('*/current.json'):
            if current and pointer.parent.name == revision:
                continue
            memory, _, _ = _snapshot_files(root, {'module': module, 'revision': pointer.parent.name}, sid)
            value = memory.get('version_number', 0)
            if type(value) is int and value > 0:
                numbers.append(value)
    return max(numbers, default=0) + 1


def _read_json(path):
    # 返回工作区内的相对定位，不把缺失、编码和解析错误混称为文件损坏。
    parts = path.parts
    location = str(Path(*parts[parts.index('.dy_superpowers'):])) if '.dy_superpowers' in parts else path.name
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise ValueError(f'QA 版本或登记文件缺失：{location}；请核对原工作区的版本与导出登记') from exc
    except OSError as exc:
        raise ValueError(f'QA 版本或登记文件无法读取：{location}（{type(exc).__name__}）') from exc
    except UnicodeError as exc:
        raise ValueError(f'QA 版本或登记文件编码错误：{location}；需要 UTF-8 编码') from exc
    except ValueError as exc:
        raise ValueError(f'QA 版本或登记文件 JSON 损坏：{location}') from exc


def _envelope(value):
    return {'data': value, 'sha256': _digest_json(value)}


def _write_envelope(path, value):
    atomic_write(path, _json(_envelope(value)))


def _open_envelope(path):
    wrapped = _read_json(path)
    if not isinstance(wrapped, dict) or set(wrapped) != {'data', 'sha256'} or wrapped['sha256'] != _digest_json(wrapped['data']):
        raise ValueError('QA 登记摘要校验失败')
    return wrapped['data']


def _version_label(number, created_at=None):
    """历史编号原样保留，新版本按上海时区展示首次保存时间。"""
    if number is None:
        return None
    label = f'V{number:03d}'
    if created_at is not None:
        instant = datetime.fromisoformat(created_at)
        if instant.tzinfo is None:
            raise ValueError('答卷版本保存时间须包含时区')
        label += instant.astimezone(ZoneInfo('Asia/Shanghai')).strftime('_%Y%m%d_%H%M%S')
    return label


def _metadata(root, template, sid, version, export_id, version_number=None, version_created_at=None):
    metadata = {'format': 'dy-template-qa-v1', 'workspace_id': workspace_id_for(root),
            'module': template['module'], 'template_revision': template['revision'],
            'scope_id': sid, 'base_version': version, 'export_id': export_id}
    if version_number is not None:
        metadata.update(version_number=version_number, version_label=_version_label(version_number, version_created_at))
    if version_created_at is not None:
        metadata['version_created_at'] = version_created_at
    return metadata


def _file_digest(path):
    try:
        return _digest(path.read_bytes())
    except OSError as exc:
        raise ValueError('QA 版本文件缺失或无法读取') from exc


def _snapshot_files(root, template, sid, pointer=None, version=None, staged_dir=None):
    """核对已发布文件身份和摘要；控制查询不进行工作簿语义重建。"""
    directory = _scope_dir(root, template['module'], sid, template['revision'])
    if version is None:
        pointer = _read_json(_path(root, str(directory.relative_to(root)), 'current.json'))
        version = pointer.get('answer_version')
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError('QA 当前版本标识损坏')
    version_dir = staged_dir or _path(root, str(directory.relative_to(root)), 'versions', version)
    manifest_path = _path(root, str(version_dir.relative_to(root)), 'manifest.json')
    if pointer is not None and pointer.get('manifest_sha256') != _file_digest(manifest_path):
        raise ValueError('QA 当前清单摘要不一致')
    manifest = _open_envelope(manifest_path)
    required_files = {'memory.json', 'memory.md', 'answers.xlsx'}
    if not required_files <= set(manifest.get('hashes', {})):
        raise ValueError('QA 版本清单缺少必要文件')
    for name in manifest['hashes']:
        file = _path(root, str(version_dir.relative_to(root)), name)
        if not file.is_file() or manifest.get('hashes', {}).get(name) != _file_digest(file):
            raise ValueError('QA 版本文件摘要不一致')
    memory = _read_json(version_dir / 'memory.json')
    if template.get('completion_rules_version') == 1 and (memory.get('completion_rules_version') != 1
            or any('completion' not in record for record in memory.get('records', []))):
        raise ValueError('不支持旧答卷，请使用最新版模板重新填答')
    if (memory.get('answer_version') != version or memory.get('module') != template['module']
            or memory.get('template_revision') != template['revision'] or memory.get('scope_id') != sid):
        raise ValueError('QA 版本身份不一致')
    number = memory.get('version_number')
    if number is not None and (type(number) is not int or number < 1):
        raise ValueError('答卷版本编号无效')
    expected_meta = _metadata(root, template, sid, version, 'version-' + version, number, memory.get('version_created_at'))
    if manifest.get('metadata') != expected_meta:
        raise ValueError('QA 版本元数据不一致')
    return memory, version_dir, manifest


def _snapshot(root, template, sid, pointer=None, version=None, staged_dir=None, allow_conflicts=False):
    memory, version_dir, manifest = _snapshot_files(root, template, sid, pointer, version, staged_dir)
    expected_meta = manifest['metadata']
    attachment_snapshot = None
    if 'attachment-snapshot.json' in manifest['hashes']:
        attachment_snapshot = _read_json(version_dir / 'attachment-snapshot.json')
        if (memory.get('attachment_snapshot_sha256') != _file_digest(version_dir / 'attachment-snapshot.json')
                or memory.get('workbook_sha256') != _file_digest(version_dir / 'answers.xlsx')
                or memory.get('attachment_bindings') != attachment_snapshot['bindings']):
            raise ValueError('附件快照与记忆摘要不一致')
    conflicts = [] if allow_conflicts else None
    baseline = qa_workbook.verify_snapshot(version_dir / 'answers.xlsx', template, memory['records'], expected_meta,
                                          registered_baseline=manifest.get('baseline'), attachment_snapshot=attachment_snapshot,
                                          answer_conflicts=conflicts)
    if baseline != manifest.get('baseline') or manifest.get('revisions') != {record['question_id']: record['revision'] for record in memory['records']} or manifest.get('completeness') != {record['question_id']: record['research_complete'] for record in memory['records']}:
        raise ValueError('QA 工作簿登记与记忆不一致')
    if conflicts:
        for conflict in conflicts:
            if conflict['workbook_answer'] is not None:
                _safe_text(conflict['workbook_answer'], '答卷候选答案')
        manifest = {**manifest, 'answer_conflicts': conflicts}
    return memory, version_dir, manifest


def _states(root, template, verify_workbook=True, allow_conflicts=False):
    directory = _path(root, str(_base(root, template['module']).relative_to(root)), 'scopes')
    states = []
    if directory.exists():
        for child in sorted(directory.iterdir()):
            _scope_id(child.name)
            current = _path(root, str(child.relative_to(root)), template['revision'], 'current.json')
            if current.exists():
                reader = _snapshot if verify_workbook else _snapshot_files
                options = {'allow_conflicts': True} if verify_workbook and allow_conflicts else {}
                states.append(reader(root, template, child.name, **options))
    return states


def _progress(records, total):
    confirmed = len(records)
    answered = sum(bool(record['research_complete']) for record in records)
    return {'total': total, 'answered': answered, 'percentage': round(answered / total * 100, 2),
            'confirmed_count': confirmed, 'confirmed_percentage': round(confirmed / total * 100, 2),
            'partial_count': confirmed - answered, 'unknown_count': 0, 'unanswered_count': total - confirmed,
            'route': 'interactive' if answered / total >= .7 else 'excel',
            'progress_summary': f'已确认回答 {confirmed}/{total}；完整完成 {answered}/{total}；部分完成 {confirmed - answered}/{total}；未回答 {total - confirmed}/{total}'}


def _attachment_drift(root, records):
    changes = []
    for record in records:
        for attachment in record['attachments']:
            try:
                file = _attachment_path(root, attachment['reference'])
                actual = _file_digest(file)
            except (ValueError, OSError):
                actual = None
            if actual != attachment['sha256']:
                changes.append({'question_id': record['question_id'], 'reference': attachment['reference'],
                                'expected_sha256': attachment['sha256'], 'actual_sha256': actual,
                                'can_write_confirmed': False})
    return changes


def read_qa(workspace, module, scope_id=None, question_ids=None):
    """纯读取：未知或多范围不拼接答案，不创建任何目录。"""
    template = load_template(module)
    root = _workspace(workspace)
    sid = _scope_id(scope_id)
    questions = template['questions']
    if question_ids is not None:
        if not isinstance(question_ids, list) or any(q not in {point['question_id'] for point in questions} for q in question_ids):
            raise ValueError('问题标识不存在')
        questions = [q for q in questions if q['question_id'] in question_ids]
    states = _states(root, template, allow_conflicts=True)
    return _read_result(root, template, states, sid, questions, question_ids)


def _read_result(root, template, states, sid, questions=None, question_ids=None):
    """仅复用同次锁内已校验的快照，保持公开读取结果结构一致。"""
    module = template['module']
    questions = template['questions'] if questions is None else questions
    from .qa_recovery import read_states
    drift = {memory['scope_id']: _attachment_drift(root, memory['records']) for memory, _, _ in states}
    states, recovery = read_states(root, template, states)
    states = [(_completion_view(template, memory, directory), directory, manifest)
              for memory, directory, manifest in states]
    scopes = [{'scope_id': memory['scope_id'], 'scope': memory['scope'], 'answer_version': memory['answer_version'],
               'version_number': memory.get('version_number'),
               'attachment_integrity': not drift[memory['scope_id']],
               'version_created_at': memory.get('version_created_at'),
               'version_label': _version_label(memory.get('version_number'), memory.get('version_created_at')),
               **_progress(memory['records'], len(template['questions']))} for memory, _, _ in states]
    selected = next((state for state in states if state[0]['scope_id'] == sid), None) if sid else (states[0] if len(states) == 1 else None)
    if sid and selected is None:
        raise ValueError('范围不存在，请使用读取返回的范围标识')
    memory, directory = selected[:2] if selected else ({'records': [], 'answer_version': None, 'scope_id': sid, 'scope': None}, None)
    changes = drift[memory['scope_id']] if selected else [
        {**change, 'scope_id': scope_id} for scope_id, changes in drift.items() for change in changes]
    result = {'module': module, 'template_revision': template['revision'], 'questions': questions,
              'records': [r for r in memory['records'] if question_ids is None or r['question_id'] in question_ids],
              'answer_version': memory['answer_version'], 'scope_id': memory['scope_id'], 'scope': memory['scope'],
              'migration_candidates': memory.get('migration_candidates', []),
              'migration': memory.get('migration'),
              'version_number': memory.get('version_number'),
              'version_created_at': memory.get('version_created_at'),
              'attachment_bindings': memory.get('attachment_bindings', []),
              'uploaded_attachments': _uploaded_attachments(root, memory, directory),
              'attachment_snapshot_sha256': memory.get('attachment_snapshot_sha256'),
              'workbook_sha256': memory.get('workbook_sha256'),
              'version_label': _version_label(memory.get('version_number'), memory.get('version_created_at')),
              'scope_mode': 'selected' if selected else ('multiple' if len(states) > 1 else 'unscoped'),
              'scopes': scopes, 'scope_progress': scopes,
              'path': str(directory / 'answers.xlsx') if directory else None,
              'attachment_integrity': not changes, 'attachment_changes': changes, **_progress(memory['records'], len(template['questions']))}
    if selected:
        result['progress_summary'] = f"范围：{memory['scope']}；正式答卷：{result['version_label'] or memory['answer_version']}；" + result['progress_summary']
    elif len(scopes) > 1:
        result['progress_summary'] = '多个业务范围分别统计，请选择范围；' + '；'.join(
            f"{scope['scope']}（{scope['version_label'] or scope['answer_version']}）：已确认 {scope['confirmed_count']}/{scope['total']}，完整完成 {scope['answered']}/{scope['total']}"
            for scope in scopes)
    affected = [c for c in recovery if not sid or c['scope_id'] == sid]
    result.update(recovery_status='required' if affected else 'none', answer_conflicts=affected,
                  can_write_confirmed=not affected)
    if affected:
        result.update(next_action='resolve_answer_conflicts', route='recovery',
                      progress_summary='需处理冲突；' + result['progress_summary'])
    return result


def _completion_view(template, memory, directory):
    """从已校验的正式快照重算只读完成状态，不改答案或版本登记。"""
    if memory.get('completion_rules_version') != 1 or not memory['records']:
        return memory
    pages = []
    if memory.get('attachment_bindings'):
        snapshot = _read_json(directory / 'attachment-snapshot.json')
        sheets = {sheet['name']: sheet for sheet in snapshot['sheets']}
        for binding in memory['attachment_bindings']:
            rows = sheets[binding['sheet']]['rows']
            left, top, right, bottom = range_boundaries(binding['data_region'])
            headers = rows[max(1, top - 1) - 1] if rows else []
            def cells(row):
                return [row[col - 1] if left <= col <= len(row) else None
                        for col in range(1, right + 1)]
            pages.append(dict(question_ids=binding['question_ids'], sheet=binding['sheet'],
                template_sheet=binding.get('template_sheet', binding['sheet']),
                headers=cells(headers), rows=[cells(row) for row in rows[top - 1:bottom]]))
    projected = _evaluate_candidates(template, {r['question_id']: r for r in memory['records']}, pages)
    return {**memory, 'records': list(projected.values())}


def _replay_result(root, template, sid, version, states=()):
    """按收据回读原批次版本，不移动当前指针或推测空提交的后续结果。"""
    if version is None:
        result = _read_result(root, template, [], None)
    else:
        saved = _snapshot(root, template, sid, version=version)
        selected_states = [state for state in states if state[0]['scope_id'] != sid] + [saved]
        result = _read_result(root, template, selected_states, sid)
    return {**result, 'stored': False, 'idempotent': True}


def _uploaded_attachments(root, memory, directory):
    """从已校验版本投影只读附件要求，供巡检与配置复用，不改变存储答案。"""
    if not memory.get('attachment_bindings'):
        return {}
    snapshot = _read_json(directory / 'attachment-snapshot.json')
    pages = {page['name']: page for page in snapshot['sheets']}
    projected = {}
    for binding in memory['attachment_bindings']:
        page = pages[binding['sheet']]
        left, top, right, bottom = range_boundaries(binding['data_region'])
        headers = page['rows'][top - 2] if top >= 2 and top - 2 < len(page['rows']) else []
        fields = [str(headers[col - 1]) if col <= len(headers) and headers[col - 1] is not None else f'列{get_column_letter(col)}'
                  for col in range(left, right + 1)]
        physical_headers = [None] * (left - 1) + fields
        fields = [field if fields.count(field) == 1 else f'{field}（{get_column_letter(left + index)}列）'
                  for index, field in enumerate(fields)]
        rows = [{field: values[col - 1] if col <= len(values) else None
                 for col, field in zip(range(left, right + 1), fields)}
                for values in page['rows'][top - 1:bottom]]
        for qid in binding['question_ids']:
            bound = projected.setdefault(qid, {'reference': str((directory / 'answers.xlsx').relative_to(root)),
                'sha256': memory['workbook_sha256'], 'requirements': [], 'details': [], 'origin': 'uploaded_snapshot'})
            bound['requirements'].append(f'按已确认上传工作表“{binding["sheet"]}”逐项核对')
            bound['details'].append({'sheet': binding['sheet'], 'headers': physical_headers, 'rows': rows})
    return {qid: [bound] for qid, bound in projected.items()}


def _attachment_path(root, reference):
    if not isinstance(reference, str) or not reference or Path(reference).is_absolute() or '..' in Path(reference).parts:
        raise ValueError('附件必须引用当前工作区内的相对路径')
    file = _path(root, reference)
    if not file.is_file():
        raise ValueError('附件引用不存在')
    return file


def _attachment_details(values, template, question):
    if not isinstance(values, list):
        raise ValueError('附件 details 必须是列表')
    pages = {page['name']: page['headers'] for page in template['attachments']}
    result, seen = [], set()
    for detail in values:
        if not isinstance(detail, dict) or set(detail) != {'sheet', 'rows'}:
            raise ValueError('附件明细须提供 sheet 和 rows')
        sheet = detail['sheet']
        if not isinstance(sheet, str) or sheet not in question['attachment_names'] or sheet in seen:
            raise ValueError('附件明细只能使用本问题绑定的模板页且不可重复')
        seen.add(sheet)
        if not isinstance(detail['rows'], list):
            raise ValueError('附件明细 rows 必须是列表')
        rows = []
        for row in detail['rows']:
            if not isinstance(row, dict) or not row or set(row) - set(pages[sheet]):
                raise ValueError('附件明细包含未知模板字段或空行')
            normalized = {}
            for field, value in row.items():
                if not (value is None or type(value) in (str, int, float, bool)) or (type(value) is float and not math.isfinite(value)):
                    raise ValueError('附件明细字段必须为有限 JSON 标量，日期时间请使用 ISO 文本')
                if isinstance(value, str):
                    value = _safe_text(value, '附件明细字段')
                    if len(value) > 20000:
                        raise ValueError('附件明细字段超过长度限制')
                normalized[field] = value
            rows.append(normalized)
        result.append({'sheet': sheet, 'rows': rows})
    return result


def _attachments(root, values, template, question, *, verify_files=True):
    if not isinstance(values, list):
        raise ValueError('attachments 必须是列表')
    result, seen = [], set()
    for value in values:
        if not isinstance(value, dict) or not {'reference', 'sha256', 'requirements'} <= set(value) or set(value) - {'reference', 'sha256', 'requirements', 'details'}:
            raise ValueError('附件必须提供引用、摘要和脱敏要求')
        reference = value['reference']
        # 服务生成材料的文件名是内容摘要，其中数字段不是个人信息；其正文仍逐字段脱敏。
        generated = isinstance(reference, str) and re.fullmatch(
            r'\.dy_superpowers/research-materials/' + re.escape(template['module']) + r'/[a-f0-9]{64}\.json', reference)
        _safe_text(reference.rsplit('/', 1)[0] if generated else reference, '附件引用')
        if not reference or Path(reference).is_absolute() or '..' in Path(reference).parts:
            raise ValueError('附件必须引用当前工作区内的相对路径')
        digest = value['sha256']
        if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ValueError('附件摘要格式无效')
        binding = (reference, digest)
        if binding in seen:
            raise ValueError('同问题附件绑定重复，请合并要求与明细后保存')
        seen.add(binding)
        if verify_files and digest != _file_digest(_attachment_path(root, reference)):
            raise ValueError('附件摘要与真实材料不一致')
        if not isinstance(value['requirements'], list) or not value['requirements']:
            raise ValueError('附件需要已确认的结构化要求')
        requirements = [_safe_text(text, '附件要求').strip() for text in value['requirements']]
        if not all(requirements):
            raise ValueError('附件要求不能为空')
        normalized = {'reference': value['reference'], 'sha256': digest, 'requirements': requirements}
        if 'details' in value:
            normalized['details'] = _attachment_details(value['details'], template, question)
        result.append(normalized)
    return result


def _validate_answers(root, template, answers, *, verify_attachments=True):
    if not isinstance(answers, list):
        raise ValueError('answers 必须是列表')
    seen = set()
    validated = []
    for item in answers:
        if not isinstance(item, dict) or not {'question_id', 'answer', 'research_complete', 'expected_revision'} <= set(item) or set(item) - {'question_id', 'answer', 'research_complete', 'expected_revision', 'attachments', 'completion_review', 'completion_basis', 'pending'}:
            raise ValueError('答案字段无效或缺少逐问题版本')
        qid = item['question_id']
        if qid not in {q['question_id'] for q in template['questions']} or qid in seen:
            raise ValueError('问题不存在或同批重复')
        seen.add(qid)
        if type(item['research_complete']) is not bool:
            raise ValueError('research_complete 必须是布尔值')
        if item['expected_revision'] is not None and not isinstance(item['expected_revision'], str):
            raise ValueError('expected_revision 必须是读取值或 null')
        value = {**item, 'answer': _safe_text(item['answer'], '答案').strip()}
        if 'completion_basis' in item:
            value['completion_basis'] = _safe_text(item['completion_basis'], '完成依据')
        if 'pending' in item:
            if not isinstance(item['pending'], list):
                raise ValueError('待补内容须为列表')
            value['pending'] = [_safe_text(text, '待补内容') for text in item['pending']]
        if 'completion_review' in item:
            value['completion_review'] = _validate_completion_review(item['completion_review'])
        if len(value['answer']) > 20000:
            raise ValueError('答案超过长度限制')
        if 'attachments' in item:
            value['attachments'] = _attachments(root, item['attachments'], template, next(q for q in template['questions'] if q['question_id'] == qid), verify_files=verify_attachments)
        validated.append(value)
    return validated


def _validate_completion_review(review):
    if not isinstance(review, dict) or set(review) - {'condition', 'condition_basis', 'companies', 'company_basis', 'conflicts'}:
        raise ValueError('完成核对字段无效')
    if review.get('condition') is not None and type(review['condition']) is not bool:
        raise ValueError('附件适用条件须为布尔值或 null')
    for field in ('condition_basis', 'company_basis'):
        if field in review:
            _safe_text(review[field], '条件依据')
    for field in ('companies', 'conflicts'):
        values = review.get(field)
        if values is None and field == 'companies':
            continue
        if field in review:
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError('公司范围与冲突须为非空文本列表')
            for text in values:
                _safe_text(text, '完成核对')
    return review


def _completion_pages(template, uploaded_sheets):
    """只从已绑定的上传工作簿投影物理单元格，模板示例不视为材料。"""
    pages = []
    for entry in uploaded_sheets:
        path = Path(entry['workbook_path'])
        if entry.get('workbook_sha256') and _file_digest(path) != entry['workbook_sha256']:
            raise ValueError('上传工作簿摘要变化，拒绝核对')
        book = qa_workbook._load(path)
        try:
            sheet = book[entry['source_sheet']]
            left, top, right, bottom = range_boundaries(entry['data_region'])
            headers = [sheet.cell(max(1, top - 1), col).value if col >= left else None
                       for col in range(1, right + 1)]
            pages.append({'question_ids': entry['question_ids'], 'sheet': entry['sheet'],
                'template_sheet': entry.get('template_sheet', entry['source_sheet']), 'headers': headers,
                'rows': [[sheet.cell(row, col).value if col >= left else None
                          for col in range(1, right + 1)] for row in range(top, bottom + 1)]})
        finally:
            book.close()
    return pages


def _merge_candidates(prior, values):
    merged = {qid: dict(record) for qid, record in prior.items()}
    for value in values:
        qid = value['question_id']
        old = prior.get(qid)
        if not value['answer'] and 'attachments' not in value:
            continue
        if not value['answer'] and old is None:
            raise ValueError('尚无已确认答案，不能只提交附件')
        record = dict(old) if old else {'question_id': qid, 'attachments': []}
        if value['answer']:
            same_answer = old and old['answer'] == value['answer']
            record.update(answer=value['answer'], answer_complete=value['research_complete'])
            for field, default in (('pending', []), ('completion_basis', ''), ('completion_review', {})):
                record[field] = value.get(field, record.get(field, default) if same_answer else default)
        if 'attachments' in value:
            record['attachments'] = value['attachments']
        record['research_complete'] = record.get('answer_complete', record.get('research_complete', False))
        merged[qid] = record
    return merged


def _evaluate_candidates(template, merged, pages):
    from .qa_completion import evaluate
    candidates = [{**record, 'research_complete': record.get('answer_complete', record['research_complete'])}
                  for record in merged.values()]
    results = evaluate(template, candidates, pages)
    return {record['question_id']: {**record, 'research_complete': result['complete'], 'completion': result}
            for record, result in zip(merged.values(), results, strict=True)}


def _current_uploads(current):
    return [{**entry, 'workbook_path': str(current[1] / 'answers.xlsx'), 'source_sheet': entry['sheet'],
             'workbook_sha256': current[2]['hashes']['answers.xlsx']}
            for entry in current[0].get('attachment_bindings', [])] if current else []


def _reuse_identical_uploads(existing, proposed):
    keys = ('sheet', 'data_region', 'source_sha256', 'template_sheet')
    return [next((old for old in existing if all(old.get(key) == entry.get(key) for key in keys)
                  and set(old['question_ids']) == set(entry['question_ids'])), entry) for entry in proposed]


def _markdown(memory):
    lines = [f'# {memory["module"]} 调研确认记忆', f'范围：{memory["scope"]}',
             f'模板修订：{memory["template_revision"]}', f'答案版本：{memory["answer_version"]}',
             f"答卷编号：{_version_label(memory['version_number'], memory.get('version_created_at'))}" if memory.get('version_number') else '答卷编号：历史未编号', '']
    for record in memory['records']:
        lines.extend([f'## {record["question_id"]}', record['answer'],
                      f'调研状态：{"已完成" if record["research_complete"] else "部分完成"}',
                      f'确认人：{record["confirmed_by"]}；确认时间：{record["confirmed_at"]}', ''])
        for attachment in record['attachments']:
            lines.extend([f'- 附件：{attachment["reference"]}（{attachment["sha256"]}）',
                          *[f'  - {text}' for text in attachment['requirements']]])
    return '\n'.join(lines) + '\n'


def _bind_upload(template, current, existing, imported, bindings, version_number, *, candidate_targets=None):
    """只确定上传页的目标名称与绑定，不接受模型提供单元格内容。"""
    book = qa_workbook._source_workbook(template['module'])
    names = set(book.sheetnames) | {entry['sheet'] for entry in existing}
    reserved = {book.worksheets[0].title, qa_workbook.META_SHEET, qa_workbook.LINKS_SHEET,
                qa_workbook.ATTACHMENTS_SHEET, qa_workbook.MATERIALS_SHEET}
    book.close()
    items = {item['attachment_id']: item for item in imported['candidates']['attachments']}
    result = list(existing)
    if candidate_targets is None:
        candidate_targets = set()
    for binding in bindings:
        if binding['action'] == 'reject':
            raise ValueError('附件已拒绝，请移除冲突绑定后重新确认')
        item = items[binding['attachment_id']]
        title = item['sheet']
        if title.casefold() in {name.casefold() for name in reserved}:
            raise ValueError('附件不得覆盖答卷或系统工作表')
        if binding['action'] in ('append', 'new_sheet'):
            suffix = f'_V{version_number:03d}'
            title = title[:31 - len(suffix)] + suffix
            serial = 2
            while title.casefold() in {name.casefold() for name in names}:
                suffix = f'_V{version_number:03d}_{serial}'
                title = item['sheet'][:31 - len(suffix)] + suffix
                serial += 1
        elif title.casefold() in candidate_targets:
            raise ValueError('同一目标页存在多个替换候选，请明确保留哪份上传或改为新增工作表')
        elif title.casefold() in {name.casefold() for name in names}:
            if binding['action'] != 'replace' or title not in names:
                raise ValueError('附件工作表同名冲突，请选择覆盖或新增工作表')
            result = [entry for entry in result if entry['sheet'] != title]
        names.add(title)
        candidate_targets.add(title.casefold())
        result.append({'attachment_id': item['attachment_id'], 'question_ids': binding['question_ids'],
                       'sheet': title, 'source_sheet': item['sheet'], 'data_region': item['data_region'],
                       'template_sheet': item['sheet'] if item['sheet'] in {p['name'] for p in template['attachments']} else None,
                       'source_sha256': imported['manifest']['source_sha256'],
                       'import_id': imported['manifest']['import_id'], 'workbook_path': str(imported['workbook_path']),
                       'workbook_sha256': imported['manifest']['hashes'][imported['manifest']['workbook_file']]})
    return result


def _publish_version(root, template, memory, uploaded_sheets, sources, *, save_control=None, check_cancel=None):
    """在调用方持有发布锁时，完整验证暂存版本后原子切换指针。"""
    module, sid, version = memory['module'], memory['scope_id'], memory['answer_version']
    directory = _scope_dir(root, module, sid, template['revision'])
    final_dir = _path(root, str(directory.relative_to(root)), 'versions', version)
    version_dir = _path(root, str(directory.relative_to(root)), 'pending', version)
    published = False
    try:
        version_dir.mkdir(parents=True)
        ordered = memory['records']
        bindings = [{key: value for key, value in entry.items()
                    if key not in ('workbook_path', 'source_sheet', 'workbook_sha256')} for entry in uploaded_sheets]
        metadata = _metadata(root, template, sid, version, 'version-' + version,
                             memory['version_number'], memory['version_created_at'])
        baseline = _timed('workbook', qa_workbook.build_workbook, version_dir / 'answers.xlsx',
                         template, ordered, metadata, uploaded_sheets=uploaded_sheets)
        snapshot = {'bindings': bindings,
                    'sheets': [page for page in baseline if page['name'] in {entry['sheet'] for entry in bindings}],
                    'mapping': next(page for page in baseline if page['name'] == qa_workbook.ATTACHMENTS_SHEET),
                    'sheet_order': [page['name'] for page in baseline]}
        atomic_write(version_dir / 'attachment-snapshot.json', _json(snapshot))
        atomic_write(version_dir / 'source-manifest.json', _json(sources))
        memory.update(attachment_bindings=bindings,
            attachment_snapshot_sha256=_file_digest(version_dir / 'attachment-snapshot.json'),
            workbook_sha256=_file_digest(version_dir / 'answers.xlsx'),
            legacy_attachments=[{'question_id': record['question_id'], 'reference': bound['reference'], 'origin': 'legacy_model'}
                                for record in ordered for bound in record['attachments'] if 'details' in bound])
        atomic_write(version_dir / 'memory.json', _json(memory))
        atomic_write(version_dir / 'memory.md', _markdown(memory))
        if check_cancel:
            check_cancel()
        manifest = {'metadata': metadata, 'baseline': baseline, 'scope': memory['scope'],
                    'revisions': {r['question_id']: r['revision'] for r in ordered},
                    'completeness': {r['question_id']: r['research_complete'] for r in ordered},
                    'hashes': {name: _file_digest(version_dir / name) for name in
                               ('memory.json', 'memory.md', 'answers.xlsx', 'attachment-snapshot.json', 'source-manifest.json')}}
        atomic_write(version_dir / 'manifest.json', _json(_envelope(manifest)))
        verified = _timed('verify', _snapshot, root, template, sid, version=version, staged_dir=version_dir)
        final_dir.parent.mkdir(parents=True, exist_ok=True)
        version_dir.rename(final_dir)
        version_dir = final_dir
        pointer = {'answer_version': version, 'manifest_sha256': _file_digest(version_dir / 'manifest.json')}
        if save_control:
            from . import qa_save_control
            control_module, control_key, attempt_id = save_control
            with qa_save_control.publishing(root, control_module, control_key, attempt_id) as (save_state, state_write):
                _timed('publish', atomic_write, directory / 'current.json', _json(pointer))
                published = True
                save_state.update(status='saved', answer_version=version, scope_id=sid)
                state_write()
        else:
            _timed('publish', atomic_write, directory / 'current.json', _json(pointer))
            published = True
        return verified[0], final_dir, verified[2]
    except BaseException:
        if not published:
            shutil.rmtree(version_dir, ignore_errors=True)
        raise


def commit_qa(workspace, module, *, scope, scope_id=None, template_revision, answers, batch_id, confirmed, confirmed_by='未提供', save_control=None,
              import_id=None, attachment_bindings=None, confirmation_digest=None, recovery=None,
              expected_completion_context=None, expected_completion=None, uploads=None, upload_confirmation_digest=None):
    """完整校验后发布一版；仅同问题修订冲突会阻止并发合并。"""
    if confirmed is not True:
        raise ValueError('保存 QA 需要明确确认')
    template = load_template(module)
    if template_revision != template['revision']:
        raise ValueError('模板修订不匹配')
    root = _workspace(workspace)
    scope = _scope_text(scope)
    confirmed_by = _safe_text(confirmed_by, '确认人').strip() or '未提供'
    sid = _scope_id(scope_id) or _digest(scope.encode())[:16]
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError('批次标识不能为空')
    _safe_text(batch_id, '批次标识')
    if save_control:
        from . import qa_save_control
        control_module, control_key, attempt_id = save_control
        check_cancel = lambda: qa_save_control.check_cancel(root, control_module, control_key, attempt_id)
        check_cancel()
    else:
        check_cancel = None
    values = _validate_answers(root, template, answers, verify_attachments=False)
    payload = {'scope_id': sid, 'scope': scope, 'template_revision': template_revision,
               'answers': values, 'confirmed_by': confirmed_by}
    if import_id is not None:
        payload.update(import_id=import_id, attachment_bindings=attachment_bindings, confirmation_digest=confirmation_digest)
    elif attachment_bindings is not None or confirmation_digest is not None:
        raise ValueError('附件绑定与确认摘要必须引用上传 import_id')
    if uploads is not None:
        if import_id is not None:
            raise ValueError('单次上传与批量上传不能混用')
        payload.update(uploads=uploads, upload_confirmation_digest=upload_confirmation_digest)
    payload_hash = _digest_json(payload)
    if save_control:
        qa_save_control.bind_payload(root, control_module, control_key, attempt_id, payload_hash)
    base = _base(root, module)
    lock_started = perf_counter()
    with publication_lock(root, module, cancel_check=check_cancel):
        _stage_done('lock_wait', lock_started)
        if check_cancel:
            check_cancel()
        states = _timed('read', _states, root, template, allow_conflicts=recovery is not None)
        current = next((state for state in states if state[0]['scope_id'] == sid), None)
        if current and current[0]['scope'] != scope:
            raise ValueError('范围文本与范围标识不匹配')
        if scope_id and current is None:
            raise ValueError('范围标识不存在，请沿用已登记范围')
        batch_key = _digest(batch_id.encode())
        for memory, _, _ in states:
            receipt = memory.get('batches', {}).get(batch_key)
            if receipt is not None and receipt['payload_hash'] != payload_hash:
                raise ValueError('同一批次标识不能提交不同内容')
        for memory, _, _ in states:
            import_receipt = memory.get('imports', {}).get(import_id) if import_id else None
            if import_receipt is not None:
                if import_receipt['payload_hash'] != payload_hash:
                    raise ValueError('同一上传导入不能提交不同确认内容')
                saved = _snapshot(root, template, sid, version=import_receipt['answer_version'])
                receipt_path = _path(root, str(base.relative_to(root)), 'batches', batch_key + '.json')
                receipt_path.parent.mkdir(parents=True, exist_ok=True)
                if receipt_path.exists() and _open_envelope(receipt_path)['payload_hash'] != payload_hash:
                    raise ValueError('同一批次标识不能提交不同内容')
                atomic_write(receipt_path, _json(_envelope({'payload_hash': payload_hash, 'scope_id': sid,
                                                           'answer_version': saved[0]['answer_version']})))
                selected_states = [state for state in states if state[0]['scope_id'] != sid] + [saved]
                return {**_read_result(root, template, selected_states, sid), 'stored': False, 'idempotent': True}
            receipt = memory.get('batches', {}).get(batch_key)
            if receipt is not None:
                if receipt['payload_hash'] != payload_hash:
                    raise ValueError('同一批次标识不能提交不同内容')
                return _replay_result(root, template, sid, receipt.get('answer_version', memory['answer_version']), states)
        if recovery is not None:
            from .qa_recovery import validate_current
            validate_current(root, template, current, recovery, values)
        # 无业务变化的批次只登记收据，不制造答案版本。
        batch_path = _path(root, str(base.relative_to(root)), 'batches', batch_key + '.json')
        if batch_path.exists():
            batch = _open_envelope(batch_path)
            if batch['payload_hash'] != payload_hash:
                raise ValueError('同一批次标识不能提交不同内容')
            return _replay_result(root, template, sid, batch['answer_version'], states)
        if expected_completion_context is not None:
            actual_context = {'scope_id': current[0]['scope_id'] if current else None,
                              'answer_version': current[0]['answer_version'] if current else None}
            if actual_context != expected_completion_context:
                raise ValueError('确认卡片的完成依据已变化，请重新读取并确认')
        # 收据匹配前仅规范并检查请求安全；新批次才重新验证材料现状。
        if check_cancel:
            check_cancel()
        values = _timed('attachments', _validate_answers, root, template, values)
        prior = {r['question_id']: r for r in current[0]['records']} if current else {}
        for value in values:
            old_attachments = prior.get(value['question_id'], {}).get('attachments', [])
            for bound in value.get('attachments', []):
                if 'details' in bound and not any(bound == old for old in old_attachments):
                    raise ValueError('附件 details 为只读兼容字段，新附件内容必须来自用户上传快照')
        uploaded_sheets = _current_uploads(current)
        imported = None
        imported_batch = []
        if uploads:
            from . import qa_imports
            preview = qa_imports.prepare_batch(root, module, uploads, scope=scope, scope_id=scope_id, answers=answers)
            if preview['confirmation_digest'] != upload_confirmation_digest:
                raise ValueError('批量上传确认摘要已变化，请重新展示确认卡片')
            uploaded_sheets = preview['uploaded_sheets']
            imported_batch = preview['loaded_imports']
        if import_id:
            from . import qa_imports
            card = qa_imports.prepare_confirmation(root, import_id, attachment_bindings,
                scope=scope, scope_id=scope_id, answers=answers)
            if card['module'] != module or card['confirmation_digest'] != confirmation_digest:
                raise ValueError('上传确认摘要或模块不一致，请重新展示确认卡片')
            imported = qa_imports.load_import(root, import_id)
            uploaded_sheets = _bind_upload(template, current, uploaded_sheets, imported, attachment_bindings,
                                           _next_version_number(root, module, sid, template_revision, current[0] if current else None))
            uploaded_sheets = _reuse_identical_uploads(_current_uploads(current), uploaded_sheets)
        for value in values:
            if not value['answer'] and 'attachments' not in value:
                continue
            if not value['answer'] and value['question_id'] not in prior:
                raise ValueError(f'问题 {value["question_id"]} 尚无已确认答案，不能只提交附件；请同时提供答案')
            expected = prior.get(value['question_id'], {}).get('revision')
            if value['expected_revision'] != expected:
                raise ValueError(f'问题 {value["question_id"]} 修订冲突，请重新读取并确认')
        merged = _merge_candidates(prior, values)
        now = datetime.now(timezone.utc).isoformat()
        bindings = [{key: value for key, value in entry.items() if key not in ('workbook_path', 'source_sheet', 'workbook_sha256')}
                    for entry in uploaded_sheets]
        for qid in {qid for entry in bindings for qid in entry['question_ids']}:
            if qid not in merged:
                raise ValueError('附件绑定的问题尚无已确认答案，请同时提交答案')
        merged = _evaluate_candidates(template, merged, _completion_pages(template, uploaded_sheets))
        if expected_completion is not None and any(merged[item['question_id']]['completion'] != item
                                                   for item in expected_completion):
            raise ValueError('完成判定与确认卡片不一致，请重新确认')
        submitted_ids = {value['question_id'] for value in values}
        for qid, record in list(merged.items()):
            old = prior.get(qid)
            if (old and qid not in submitted_ids and not import_id and not uploads
                    and old.get('completion') != record['completion']):
                raise ValueError('范围变化影响其他题目的完成状态，请一并展示、确认并提交受影响答案')
            selected = [entry for entry in bindings if qid in entry['question_ids']]
            old_selected = [entry for entry in (current[0].get('attachment_bindings', []) if current else [])
                            if qid in entry['question_ids']]
            core = {key: field for key, field in record.items() if key not in ('revision', 'confirmed_at', 'confirmed_by')}
            old_core = {key: field for key, field in (old or {}).items() if key not in ('revision', 'confirmed_at', 'confirmed_by')}
            if core != old_core or selected != old_selected:
                merged[qid] = {**core, 'confirmed_by': confirmed_by, 'confirmed_at': now,
                    'revision': _digest_json({'previous': old['revision'] if old else None,
                                              'answer': core, 'uploads': selected})}
        changed = (merged != prior or bindings != (current[0].get('attachment_bindings', []) if current else [])
                   or recovery is not None)
        if changed:
            version = uuid.uuid4().hex
            version_number = _next_version_number(root, module, sid, template_revision, current[0] if current else None)
            ordered = [merged[q['question_id']] for q in template['questions'] if q['question_id'] in merged]
            memory = {'module': module, 'template_revision': template_revision, 'scope': scope, 'scope_id': sid,
                      'completion_rules_version': template['completion_rules_version'],
                      'answer_version': version, 'version_number': version_number, 'version_created_at': now,
                      'version_label': _version_label(version_number, now), 'records': ordered,
                      'batches': {**(current[0].get('batches', {}) if current else {}),
                                  batch_key: {'batch_id': batch_id, 'payload_hash': payload_hash, 'answer_version': version}}}
            memory['imports'] = dict(current[0].get('imports', {})) if current else {}
            if current and 'migration' in current[0]:
                memory['migration'] = current[0]['migration']
                memory['migration_candidates'] = [candidate for candidate in current[0].get('migration_candidates', [])
                    if candidate.get('target_question_id', candidate['record']['question_id'])
                    not in {value['question_id'] for value in values if value['answer']}]
            sources = _read_json(current[1] / 'source-manifest.json') if current and (current[1] / 'source-manifest.json').exists() else {}
            for source in ([imported] if imported else []) + imported_batch:
                source_id = source['manifest']['import_id']
                memory['imports'][source_id] = {'payload_hash': payload_hash,
                    'confirmation_digest': confirmation_digest if source is imported else upload_confirmation_digest,
                    'answer_version': version}
                sources[source_id] = source['manifest']
            verified = _publish_version(root, template, memory, uploaded_sheets, sources,
                                        save_control=save_control, check_cancel=check_cancel)
            if imported:
                # 正式版本已包含工作表快照；清理失败不改变已发布的事务结果。
                shutil.rmtree(imported['directory'], ignore_errors=True)
        else:
            batch_path.parent.mkdir(parents=True, exist_ok=True)
            receipt = _json(_envelope({'payload_hash': payload_hash, 'scope_id': sid,
                'answer_version': current[0]['answer_version'] if current else None}))
            if save_control:
                with qa_save_control.publishing(root, control_module, control_key, attempt_id) as (save_state, save_state_write):
                    _timed('publish', atomic_write, batch_path, receipt)
                    save_state.update(status='saved', scope_id=sid,
                        answer_version=current[0]['answer_version'] if current else None)
                    save_state_write()
            else:
                _timed('publish', atomic_write, batch_path, receipt)
        if changed:
            states = [state for state in states if state[0]['scope_id'] != sid] + [verified]
            result = _read_result(root, template, states, sid)
        else:
            result = _read_result(root, template, states, sid if current else None)
        return {**result, 'stored': changed, 'idempotent': False}


def _project_export(book, path, template, state):
    """只更新导出副本的导航和完成状态，有变化时返回独立登记。"""
    changed = qa_workbook._repair_navigation_links(book, template)
    main = book.worksheets[0]
    rows = qa_workbook.question_rows(main, template['layout']['header_row'], template)
    for record in state['records']:
        status = '已完成' if record['research_complete'] else '部分完成'
        cell = main.cell(rows[record['question_id']], qa_workbook.status_column(template))
        if cell.value != status:
            cell.value = status
            changed = True
    if not changed:
        return None
    # 导出投影单独登记；原正式答卷与其快照继续保持不可变。
    metadata = json.loads(book[qa_workbook.META_SHEET]['A1'].value)
    metadata['export_id'] = uuid.uuid4().hex
    book[qa_workbook.META_SHEET]['A1'] = json.dumps(metadata, ensure_ascii=False, sort_keys=True)
    book.save(path)
    return dict(metadata=metadata, baseline=qa_workbook.describe(book), scope=state['scope'],
        revisions={record['question_id']: record['revision'] for record in state['records']},
        completeness={record['question_id']: record['research_complete'] for record in state['records']})


def export_qa(workspace, module, *, scope_id=None, confirmed):
    """授权后创建新下载文件；每个范围分别导出，文件名永不覆盖。"""
    if confirmed is not True:
        raise ValueError('导出答卷需要明确确认')
    root = _workspace(workspace)
    template = load_template(module)
    state = read_qa(root, module, scope_id)
    if state['scope_mode'] == 'multiple':
        return {'module': module, 'scope_mode': 'multiple', 'files': [export_qa(root, module, scope_id=s['scope_id'], confirmed=True) for s in state['scopes']]}
    selected_scope_id = state['scope_id']
    base = _base(root, module)
    with publication_lock(root, module):
        state = read_qa(root, module, selected_scope_id)
        if state['scope_mode'] != 'multiple':
            directory = _path(root, '.dy_superpowers', 'research', module)
            directory.mkdir(parents=True, exist_ok=True)
            label = state['version_label'] or ('V000' if state['answer_version'] is None else '历史未编号')
            download_date = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d')
            title = f'{MODULE_LABELS[module]}调研清单' if module in MODULE_LABELS else template["title"]
            prefix = f'{title}_{download_date}_'
            pattern = re.compile(re.escape(prefix) + r'([0-9]+)\.xlsx')
            # 模块发布锁内共用日序号；跨版本、跨范围下载均不覆盖已有文件。
            serial = 1 + max((int(match.group(1)) for entry in directory.iterdir()
                              if (match := pattern.fullmatch(entry.name))), default=0)
            path = _path(root, str(directory.relative_to(root)), f'{prefix}{serial:03d}.xlsx')
            export_id = uuid.uuid4().hex
            registry = None
            try:
                if state['answer_version']:
                    # 从已发布版本复制，仅在导航或只读状态有变化时登记导出投影。
                    shutil.copyfile(state['path'], path)
                    book = qa_workbook._load(path)
                    try:
                        registration = _project_export(book, path, template, state)
                    finally:
                        book.close()
                    if registration:
                        export_id = registration['metadata']['export_id']
                else:
                    metadata = _metadata(root, template, state['scope_id'], state['answer_version'], export_id, 0)
                    baseline = qa_workbook.build_workbook(path, template, state['records'], metadata)
                    qa_workbook.verify_snapshot(path, template, state['records'], metadata)
                    registration = {'metadata': metadata, 'baseline': baseline,
                                    'scope': state['scope'], 'revisions': {r['question_id']: r['revision'] for r in state['records']},
                                    'completeness': {r['question_id']: r['research_complete'] for r in state['records']}}
                if registration:
                    registry = _path(root, str(base.relative_to(root)), 'exports', export_id + '.json')
                    registry.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write(registry, _json(_envelope(registration)))
            except Exception:
                # 仅清理本次新建的下载与登记，正式快照及既有下载保持不变。
                path.unlink(missing_ok=True)
                if registry is not None:
                    registry.unlink(missing_ok=True)
                raise
            return {'module': module, 'path': str(path), 'template_revision': template['revision'],
                    'version_created_at': state['version_created_at'],
                    'version_number': state['version_number'], 'version_label': label,
                    'scope_id': state['scope_id'], 'scope': state['scope'], 'answer_version': state['answer_version'], 'question_count': len(template['questions'])}
    return {'module': module, 'scope_mode': 'multiple',
            'files': [export_qa(root, module, scope_id=entry['scope_id'], confirmed=True) for entry in state['scopes']]}


def parse_qa_workbook(workspace, path):
    """工作区内登记过的答卷可复制回填，解析永不确认或写档案。"""
    root = _workspace(workspace)
    candidate = Path(path)
    file = _path(root, str(candidate.relative_to(root)) if candidate.is_absolute() and candidate.is_relative_to(root) else str(candidate))
    if not file.is_file():
        raise ValueError('答卷必须是当前工作区内已有文件')
    book, metadata = qa_workbook.metadata_from(file)
    try:
        from .qa_templates import load_template_revision, question_mapping
        try:
            latest = load_template(metadata['module'])
            template = load_template_revision(metadata['module'], metadata.get('template_revision'))
        except (KeyError, TypeError) as exc:
            raise ValueError('未知答卷模板') from exc
        if metadata.get('format') != 'dy-template-qa-v1' or metadata.get('workspace_id') != workspace_id_for(root):
            raise ValueError('答卷模板或工作区元数据不匹配')
        sid = _scope_id(metadata.get('scope_id'))
        export_id = metadata.get('export_id')
        if isinstance(export_id, str) and export_id.startswith('version-'):
            version = metadata.get('base_version')
            if not sid or export_id != 'version-' + str(version):
                raise ValueError('版本答卷元数据无效')
            _, _, registration = _snapshot(root, template, sid, version=version)
        elif isinstance(export_id, str) and _VERSION.fullmatch(export_id):
            registry = _path(root, str(_base(root, template['module']).relative_to(root)), 'exports', export_id + '.json')
            registration = _open_envelope(registry)
        else:
            raise ValueError('答卷未登记')
        if registration['metadata'] != metadata:
            raise ValueError('答卷元数据被伪造或修改')
        answers, changes = qa_workbook.extract_candidates(book, template, registration)
        for answer in answers:
            _safe_text(answer['answer'], '答卷答案')
        for change in changes:
            if isinstance(change['value'], str):
                _safe_text(change['value'], '附件候选')
        pending = []
        if template['revision'] != latest['revision']:
            from .qa_imports import _migrated_revisions
            state = read_qa(root, latest['module'], sid)
            question_map = question_mapping(template, latest)
            revisions, conflicts = _migrated_revisions(state['records'], registration['revisions'], question_map)
            old_questions = {q['question_id']: q for q in template['questions']}
            projected = []
            for answer in answers:
                source_qid = answer['question_id']
                target_qid = question_map.get(source_qid)
                if target_qid is None:
                    pending.append({**answer, 'original_question': old_questions[source_qid],
                                    'reason': '题目业务规约变化，须重新确认'})
                    continue
                projected.append({**answer, 'question_id': target_qid,
                                  'expected_revision': revisions.get(target_qid)})
            answers = projected
        else:
            conflicts = []
    finally:
        book.close()
    return {'module': template['module'], 'template_revision': latest['revision'], 'scope_id': sid,
            'scope': registration.get('scope'), 'base_version': metadata['base_version'], 'answers': answers, 'attachment_changes': changes,
            'can_write_confirmed': False,
            'migration': {'source_revision': template['revision'], 'target_revision': latest['revision'],
                          'pending': pending, 'conflicts': conflicts}}


def check_inspection_revision(workspace, module, scope_id=None, *, scope=None):
    """发现仅有旧模板答卷的范围，避免将其显示为无答卷。"""
    root = _workspace(workspace)
    template = load_template(module)
    scopes = _path(root, str(_base(root, module).relative_to(root)), 'scopes')
    sid = _scope_id(scope_id) or (_digest(normalize_scope(scope).encode())[:16] if scope is not None else None)
    directories = [scopes / sid] if sid else sorted(scopes.iterdir()) if scopes.exists() else []
    if not sid and any((directory / template['revision'] / 'current.json').exists() for directory in directories):
        return
    for directory in directories:
        if directory.is_dir() and not (directory / template['revision'] / 'current.json').exists():
            if any(directory.glob('*/current.json')):
                raise ValueError('业务范围只有旧模板的正式答卷，当前模板答卷尚未建立')


def read_inspection_qa(workspace, module, scope_id=None, *, scope=None):
    """巡检允许明确的新业务范围；不得将其他范围的答案投影为空白范围。"""
    check_inspection_revision(workspace, module, scope_id, scope=scope)
    state = read_qa(workspace, module, scope_id)
    if scope_id is not None or scope is None:
        return state
    text = normalize_scope(scope)
    if any(normalize_scope(item['scope']) == text for item in state['scopes']):
        raise ValueError('同一业务范围已有正式答卷，当前依据已变化，必须沿用已登记scope_id和答案版本')
    root = _workspace(workspace)
    blank = _read_result(root, load_template(module), [], None)
    return {**blank, 'scope': text}
