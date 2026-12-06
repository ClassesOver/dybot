"""经校验后自动保存的工作区巡检报告。"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import hashlib
import shutil
from contextlib import ExitStack
from zoneinfo import ZoneInfo
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .qa_store import publication_lock
from .qa_templates import MODULE_LABELS
from .trace import TraceStore

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_REPORT_ID = re.compile(r"^[^\W_][\w.-]{0,249}$", re.UNICODE)
REPORT_FORMAT = "dy-inspection-report-v25"
OLD_REPORT_ERROR = "旧版报告不受支持，请重新执行巡检生成 V2.5 报告"


def _business_refs(refs: list) -> str:
    labels = []
    for ref in refs:
        kind = ref.get('kind')
        if kind == 'answer':
            label = '已确认调研答案'
        elif kind == 'odoo':
            label = '当前系统只读核验（详见核验方式与原因）'
        else:
            name = Path(ref.get('reference', '')).name
            label = ('人工签认材料：' if kind == 'manual' else '材料：') + name
        if label not in labels:
            labels.append(label)
    return '；'.join(labels) or '尚无核验材料'


def _write_new_file(path: Path, content: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except FileExistsError as exc:
        raise ValueError("报告编号已存在；历史报告不会被覆盖") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def report_path(workspace: str | Path, module: str, report_id: str) -> Path:
    if not _IDENTIFIER.fullmatch(module) or not _REPORT_ID.fullmatch(report_id):
        raise ValueError("模块或报告编号格式不合法")
    workspace_path = Path(workspace).resolve()
    memory_root = workspace_path / ".dy_superpowers"
    reports_root = memory_root / "reports"
    module_dir = reports_root / module
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T\d{12}Z-[0-9a-f]{6}", report_id)
    report_dir = module_dir / f"{match[1]}-{match[2]}-{match[3]}" if match else module_dir
    if any(path.is_symlink() for path in (memory_root, reports_root, module_dir, report_dir)):
        raise ValueError("巡检报告目录不允许使用符号链接")
    if not module_dir.resolve().is_relative_to(memory_root.resolve()):
        raise ValueError("巡检报告必须保存在当前工作区")
    return report_dir / f"{report_id}.md"


def _write_new_bytes(path: Path, data: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    except FileExistsError as exc:
        raise ValueError("报告编号已存在；历史报告不会被覆盖") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _report_root(workspace):
    from .qa_store import _workspace, _path
    root = _workspace(workspace)
    return root, _path(root, '.dy_superpowers', 'reports')


def _publish_directory(source, destination):
    if destination.exists():
        raise ValueError('报告编号已存在；历史报告不会被覆盖')
    source.rename(destination)


def _validate_entries(workspace, items, *, states=None):
    from .inspection import validate_inspection
    result = []
    for index, report in enumerate(items):
        validation = validate_inspection(workspace, report, _state=states[index] if states is not None else None,
                                         _include_entry=states is not None)
        if not validation['valid']:
            raise ValueError('巡检报告依据或版本校验失败：' + json.dumps(validation['errors'], ensure_ascii=False))
        if not validation['report_preflight']['valid']:
            raise ValueError('巡检报告正文预检失败：' + json.dumps(validation['report_preflight']['errors'], ensure_ascii=False))
        result.append(validation)
    return result


def _verify_pdf(path):
    from pypdf import PdfReader
    try:
        if not path.is_file() or path.is_symlink() or not path.read_bytes().startswith(b'%PDF'):
            raise ValueError('PDF 产物缺失或格式无效')
        if len(PdfReader(path).pages) < 1:
            raise ValueError('PDF 产物没有页面')
    except Exception as exc:
        raise ValueError('PDF 产物无法重新读取校验') from exc


def _verify_staged(stage, word, pdf, appendices, hashes):
    from docx import Document
    from . import qa_workbook
    from .report_appendices import INSPECTION_SHEET, INSPECTION_FORMAT
    try:
        if word.is_symlink() or not word.is_file():
            raise ValueError('Word 产物缺失')
        Document(word)
        _verify_pdf(pdf)
        for name, digest in hashes.items():
            path = stage / name
            if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('附录产物在转换中被修改')
        for appendix in appendices:
            a = stage / appendix['research_workbook']
            b = stage / appendix['configuration_workbook']
            research, metadata = qa_workbook.metadata_from(a)
            try:
                if (metadata.get('module') != appendix['module']
                        or metadata.get('scope_id') != appendix['scope_id']
                        or metadata.get('base_version') != appendix['answer_version']
                        or metadata.get('template_revision') != appendix['template_revision']):
                    raise ValueError('附录A登记与巡检依据不一致')
                if appendix['pending_registrations']:
                    registration = json.loads(appendix['pending_registrations'][0]['content'])['data']
                    if registration['metadata'] != metadata or registration['baseline'] != qa_workbook.describe(research):
                        raise ValueError('附录A与待发布登记不一致')
            finally:
                research.close()
            configuration = qa_workbook._load(b)
            try:
                inspected = json.loads(configuration[INSPECTION_SHEET]['A1'].value)
                if (configuration.worksheets[0].title != '巡检清单'
                        or qa_workbook.META_SHEET in configuration
                        or inspected.get('format') != INSPECTION_FORMAT
                        or inspected.get('research_workbook') != a.name
                        or inspected.get('research_sha256') != hashes[a.name]
                        or any(inspected.get(key) != appendix[key] for key in
                               ('module', 'scope_id', 'scope', 'answer_version', 'template_revision', 'version_label'))):
                    raise ValueError('附录B与附录A或巡检依据不一致')
            finally:
                configuration.close()
    except Exception as exc:
        raise ValueError('交付产物或附录重新校验失败：' + str(exc)) from exc


def save_delivery(workspace, report_list, *, project_name=None, document_narrative=None, trace_id=None, store=None):
    """生成完整暂存交付物，在发布锁内复核依据并一次发布。"""
    from . import qa_store, report_word, report_summary
    from .report_appendices import build_appendices
    from .storage import record_lock
    from .inspection import _aggregate
    if project_name is None:
        project_name = os.environ.get('FEISHU_CODEX_BOT_NAME')
        if not project_name or not project_name.strip():
            raise ValueError('未读取到项目名称默认值 FEISHU_CODEX_BOT_NAME，请检查飞书宿主名称注入及 MCP 环境透传')
    if (not isinstance(project_name, str) or not project_name.strip()
            or len(project_name) > 100 or any(c in project_name for c in '/\\:*?"<>|')
            or project_name.strip() in {'.', '..'} or any(ord(c) < 32 for c in project_name)):
        raise ValueError('项目名称不能为空或包含路径及非法文件名字符')
    if not isinstance(report_list, list) or not report_list or any(not isinstance(r, dict) for r in report_list):
        raise ValueError('巡检报告必须为非空对象列表')
    items = copy.deepcopy(report_list)
    if any(not isinstance(r.get('basis'), dict) for r in items):
        raise ValueError('报告依据basis必须是对象')
    modules = [r.get('basis', {}).get('module') for r in items]
    if any(m not in MODULE_LABELS for m in modules) or len(set(modules)) != len(modules):
        raise ValueError('报告模块未知或重复')
    if len({r.get('basis', {}).get('environment') for r in items}) != 1:
        raise ValueError('汇总报告各模块必须使用同一环境')
    module_owners = {}
    bot_id = os.environ.get('FEISHU_CODEX_BOT_ID')
    if bot_id:
        from .tools.issue_tracking import resolve_module_owners
        module_owners = resolve_module_owners(
            workspace, bot_id, modules,
            trace_id or ('module-owner-' + secrets.token_hex(8)),
            store if store is not None else TraceStore(workspace))
    # 快照只在本次保存中复用，不跨调用缓存；发布前仍重新读取并完整校验。
    states = [qa_store.read_inspection_qa(workspace, module, report['basis'].get('scope_id'),
              scope=report.get('scope') if report['basis'].get('answer_version') is None else None)
              for report, module in zip(items, modules)]
    validations = _validate_entries(Path(workspace), items, states=states)
    blockers, evidence_preflight = [], []
    for module, validation in zip(modules, validations):
        preflight = validation['evidence_preflight']
        evidence_preflight.append(dict(module=module, label=MODULE_LABELS[module], **preflight))
        blockers.extend(dict(module=MODULE_LABELS[module], **item) for item in preflight['errors'])
    root, base = _report_root(workspace)
    base.mkdir(parents=True, exist_ok=True)
    owner = modules[0] if len(modules) == 1 else 'system'
    label = MODULE_LABELS[owner] + '模块' if owner != 'system' else '系统模块'
    now = datetime.now(ZoneInfo('Asia/Shanghai'))
    date_dir = qa_store._path(root, '.dy_superpowers', 'reports', owner, now.strftime('%Y-%m-%d'))
    date_dir.mkdir(parents=True, exist_ok=True)
    # 同一命名范围串行生成以保留序号与失败重试规则，其他模块/项目可独立转换。
    generation_key = hashlib.sha256(project_name.strip().encode('utf-8')).hexdigest()
    with record_lock(date_dir / ('.generation-' + generation_key)):
        stem = report_word.next_report_stem(date_dir, project_name.strip(), label, now)
        stage = Path(tempfile.mkdtemp(prefix='.staging-', dir=base))
        registrations = []
        try:
            entries, module_results, pending, appendices, appendix_hashes = [], [], [], [], {}
            for report, validation, module, state in zip(items, validations, modules, states):
                module_gaps = [item for item in blockers if item['module'] == MODULE_LABELS[module]]
                entry = validation['report_preflight'].pop('entry')
                appendix = build_appendices(root, module, report, stage, stem, multiple=len(modules) > 1,
                                            evidence_gaps=module_gaps, question_results=entry['question_results'],
                                            _state=state)
                appendices.append(appendix)
                for key in ('research_workbook', 'configuration_workbook'):
                    artifact = stage / appendix[key]
                    appendix_hashes[artifact.name] = hashlib.sha256(artifact.read_bytes()).hexdigest()
                entry.update(scope=appendix['scope'], answer_filename=appendix['research_workbook'],
                             configuration_filename=appendix['configuration_workbook'],
                             module_owner=module_owners.get(module, ''), evidence_gaps=module_gaps)
                entries.append(entry)
                pending.extend(appendix['pending_registrations'])
                module_results.append({key: appendix[key] for key in
                    ('module', 'scope_id', 'scope', 'answer_version', 'template_revision', 'version_label', 'version_number', 'version_created_at')})
                module_results[-1].update(research_xlsx_path=appendix['research_workbook'],
                                          configuration_xlsx_path=appendix['configuration_workbook'],
                                          module_owner=module_owners.get(module, ''))
            document_content = report_summary.document_narrative(entries, document_narrative)
            word = stage / (stem + '.docx')
            report_word.render_word(word, project=project_name.strip(), report_id=stem, entries=entries,
                                    generated_at=now.strftime('%Y-%m-%d %H:%M:%S'), document_narrative=document_content)
            pdf = report_word.convert_word(word, stage)
            pdf = Path(pdf)
            if pdf.parent != stage or pdf.name != stem + '.pdf':
                raise ValueError('PDF 产物路径与本次交付不一致')
            _verify_staged(stage, word, pdf, appendices, appendix_hashes)
            snapshot = dict(format=REPORT_FORMAT, evidence_gaps=blockers, evidence_preflight=evidence_preflight,
                document_narrative=document_content, project=project_name.strip(), report_id=stem,
                generated_at=now.isoformat(), entries=[dict(report=r, validation=v) for r,v in zip(items,validations)])
            summary = dict(format=REPORT_FORMAT, evidence_gaps=blockers, evidence_preflight=evidence_preflight,
                document_narrative=document_content, project=project_name.strip(), report_id=stem, generated_at=now.isoformat(), entries=entries)
            (stage / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
            snapshot['hashes'] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in stage.iterdir() if p.is_file()}
            (stage / 'snapshot.json').write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
            destination = date_dir / stem
            with ExitStack() as stack:
                stack.enter_context(record_lock(base / 'publish'))
                for module in sorted(modules):
                    stack.enter_context(publication_lock(root, module))
                _validate_entries(root, items)
                _verify_staged(stage, word, pdf, appendices, appendix_hashes)
                for registration in pending:
                    path = qa_store._path(root, registration['path'])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _write_new_file(path, registration['content'])
                    registrations.append(path)
                _publish_directory(stage, destination)
            for module_result in module_results:
                for key in ('research_xlsx_path', 'configuration_xlsx_path'):
                    module_result[key] = str((destination / module_result[key]).relative_to(root))
            path = destination / word.name
            result = dict(saved=True, evidence_gaps=blockers, evidence_preflight=evidence_preflight,
                module=owner, report_id=stem, path=str(path.relative_to(root)),
                word_path=str(path.relative_to(root)), pdf_path=str((destination / Path(pdf).name).relative_to(root)),
                modules=module_results, gate=_aggregate([v['gate'] for v in validations]),
                validated_at=validations[0]['validated_at'])
            candidates = [result['word_path'], result['pdf_path']]
            for module_result, preflight in zip(module_results, evidence_preflight):
                candidates.append(module_result['research_xlsx_path'])
                if preflight['configuration_delivery_candidate']:
                    candidates.append(module_result['configuration_xlsx_path'])
            result['delivery_candidate_paths'] = candidates
            if len(module_results) == 1:
                result.update({key: module_results[0][key] for key in ('research_xlsx_path', 'configuration_xlsx_path')})
            return result
        except Exception:
            for path in registrations:
                path.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)


def save_report(workspace, module, report, validation, *, project_name=None):
    if validation.get('valid') is not True or report.get('basis', {}).get('module') != module:
        raise ValueError('巡检报告校验未通过，不能保存')
    result = save_delivery(workspace, [report], project_name=project_name)
    return result['report_id'], Path(workspace) / result['path'], Path(workspace) / result['pdf_path']


def _delivery_directory(workspace, module, report_id):
    from .qa_store import _path
    root, base = _report_root(workspace)
    if (module not in {*MODULE_LABELS, 'system'} or not isinstance(report_id, str) or not report_id
            or len(report_id) > 250 or any(c in report_id for c in '/\\:')
            or any(ord(c) < 32 for c in report_id) or report_id in {'.', '..'}):
        raise ValueError('模块或报告编号格式不合法')
    module_dir = _path(root, str(base.relative_to(root)), module)
    matches = []
    if module_dir.exists():
        for day in module_dir.iterdir():
            if not day.is_symlink() and day.is_dir() and re.fullmatch(r'\d{4}-\d{2}-\d{2}', day.name):
                candidate = _path(root, str(day.relative_to(root)), report_id)
                if candidate.is_dir():
                    matches.append(candidate)
    if len(matches) > 1:
        raise ValueError('报告编号不唯一')
    return root, matches[0] if matches else None


def _pdf_registry(root, directory):
    from .qa_store import _path
    key = hashlib.sha256(str(directory.relative_to(root)).encode()).hexdigest()
    return _path(root, '.dy_superpowers', 'reports', '.pdf-exports', key)


def _registered_pdf(root, directory, filename, digest):
    from .qa_store import _open_envelope, _path
    registry = _pdf_registry(root, directory)
    if not registry.exists():
        return False
    snapshot_digest = hashlib.sha256((directory / 'snapshot.json').read_bytes()).hexdigest()
    for entry in registry.iterdir():
        if entry.is_symlink() or entry.suffix != '.json':
            continue
        registration = _open_envelope(_path(root, str(entry.relative_to(root))))
        if (registration.get('snapshot_sha256') == snapshot_digest and registration.get('filename') == filename
                and registration.get('sha256') == digest):
            return True
    return False


def _load_delivery(directory, *, allow_missing_pdf=False):
    from .qa_store import _path
    root = directory.parents[4]
    try:
        snapshot_path = _path(root, str(directory.relative_to(root)), 'snapshot.json')
        summary_path = _path(root, str(directory.relative_to(root)), 'summary.json')
        if not snapshot_path.is_file():
            raise ValueError(OLD_REPORT_ERROR)
        snapshot = json.loads(snapshot_path.read_text(encoding='utf-8'))
        if snapshot.get('format') != REPORT_FORMAT:
            raise ValueError(OLD_REPORT_ERROR)
        for name, digest in snapshot['hashes'].items():
            path = _path(root, str(directory.relative_to(root)), name)
            if name.endswith('.pdf'):
                if path.exists():
                    _verify_pdf(path)
                    current_digest = hashlib.sha256(path.read_bytes()).hexdigest()
                    if current_digest != digest and not _registered_pdf(root, directory, name, current_digest):
                        raise ValueError('PDF 摘要与首次交付及重导登记均不一致')
                elif not allow_missing_pdf:
                    raise ValueError('报告 PDF 缺失')
                continue
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError('报告产物摘要不一致')
        summary = json.loads(summary_path.read_text(encoding='utf-8'))
        if summary.get('format') != REPORT_FORMAT:
            raise ValueError(OLD_REPORT_ERROR)
        return snapshot, summary
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError('报告文件缺失或登记损坏') from exc


def read_report(workspace, module, report_id):
    """回读业务摘要和逐题原因；内部关联标识留在快照中。"""
    _, directory = _delivery_directory(workspace, module, report_id)
    if directory is None:
        raise ValueError(OLD_REPORT_ERROR if report_path(workspace, module, report_id).is_file()
                         else '未找到指定巡检报告')
    snapshot, summary = _load_delivery(directory, allow_missing_pdf=True)
    lines = [summary['project'] + '巡检报告', '巡检时间：' + summary['generated_at']]
    for key, label in [('progress', '当前主要进展'), ('research_summary', '调研现状小结'),
                       ('inspection_summary', '配置现状小结'), ('risk_summary', '风险小结'), ('priority_actions', '优先事项')]:
        lines.append(label + '：' + summary['document_narrative'][key])
    for gap in summary.get('evidence_gaps', []):
        lines.append('取证缺口：' + gap['module'] + '／' + gap.get('sheet', '、'.join(gap.get('question_ids', []))) + '：' + gap['reason'])
    for entry, saved in zip(summary['entries'], snapshot['entries']):
        lines.extend([entry['label'] + '模块', '业务范围：' + str(entry['scope']),
                      entry['summary'], entry['inspection_summary'],
                      '调研待办：' + entry['research_todo']['summary'],
                      '配置待办：' + entry['configuration_todo']['summary'],
                      '附录A：' + entry['answer_filename'], '附录B：' + entry['configuration_filename']])
        for item in entry.get('configuration_groups', []):
            if item['presence'] == '未知':
                reasons = '；'.join(dict.fromkeys(o['reason'] for o in item['evidence'] if o['status'] == '未知'))
                lines.append('取证缺口：' + item['config_id'] + '：' + reasons)
        lines.append(f"模板覆盖：{len(saved['report']['records'])}/{len(entry['question_results'])}")
        for question in entry['question_results'].values():
            lines.append(question['question'] + '：' + question['result'] + '；原因：' + question['reason'])
        for record in saved['report']['records']:
            for requirement in record.get('requirements', []):
                lines.append('业务要求：' + requirement.get('text', '') + '；结果：' + requirement.get('result', record['result']))
                lines.append('答案/附件依据：' + _business_refs(requirement.get('source_refs', [])))
                lines.append('核验材料：' + _business_refs(requirement.get('evidence_refs', [])))
                if requirement.get('gap'):
                    lines.append('差异：' + str(requirement['gap']))
    return '\n'.join(lines) + '\n'


def export_report_pdf(workspace, module, report_id):
    """从历史 Word 副本重导出，不改原 Word，不覆盖已有 PDF。"""
    from . import report_word
    from .storage import record_lock
    root, directory = _delivery_directory(workspace, module, report_id)
    if directory is None:
        raise ValueError(OLD_REPORT_ERROR if report_path(workspace, module, report_id).is_file()
                         else '未找到指定巡检报告')
    snapshot, _ = _load_delivery(directory, allow_missing_pdf=True)
    items = [entry['report'] for entry in snapshot['entries']]
    _validate_entries(root, items)
    word = directory / (report_id + '.docx')
    pdf = word.with_suffix('.pdf')
    with tempfile.TemporaryDirectory(prefix='.reexport-', dir=directory.parent) as temporary:
        temporary = Path(temporary)
        source = temporary / word.name
        data = None
        if not pdf.is_file():
            shutil.copyfile(word, source)
            converted = report_word.convert_word(source, temporary)
            data = Path(converted).read_bytes()
            _verify_pdf(Path(converted))
        with record_lock(directory.parent.parent.parent / 'publish'):
            with ExitStack() as stack:
                for item_module in sorted(item['basis']['module'] for item in items):
                    stack.enter_context(publication_lock(root, item_module))
                _validate_entries(root, items)
                _load_delivery(directory, allow_missing_pdf=True)
                if pdf.is_file():
                    return pdf, False
                if data is None:
                    shutil.copyfile(word, source)
                    converted = report_word.convert_word(source, temporary)
                    data = Path(converted).read_bytes()
                    _verify_pdf(Path(converted))
                from .qa_store import _json, _envelope
                registry = _pdf_registry(root, directory)
                registry.mkdir(parents=True, exist_ok=True)
                registration = registry / (secrets.token_hex(16) + '.json')
                _write_new_file(registration, _json(_envelope(dict(filename=pdf.name,
                    sha256=hashlib.sha256(data).hexdigest(),
                    snapshot_sha256=hashlib.sha256((directory / 'snapshot.json').read_bytes()).hexdigest(),
                    created_at=datetime.now(timezone.utc).isoformat()))))
                try:
                    _write_new_bytes(pdf, data)
                except Exception:
                    registration.unlink(missing_ok=True)
                    raise
                return pdf, True
