"""入口层将当前工作区已发布历史答卷迁入最新模板；底层读取保持只读。"""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import uuid
from copy import deepcopy

from . import qa_store as qa
from .qa_templates import load_template, load_template_revision, question_mapping, attachment_mapping, template_modules


# HTTP 请求按项目成员授权设置此值；独立运行的迁移沿用原有行为。
migration_write_allowed = ContextVar('migration_write_allowed', default=True)


def _identity(state):
    memory, _, manifest = state
    return dict(template_revision=memory['template_revision'], answer_version=memory['answer_version'],
                manifest_sha256=qa._digest(qa._json(manifest).encode()))


def _same_answer(left, right):
    fields = ('answer', 'attachments', 'answer_complete', 'completion_review', 'pending', 'completion_basis')
    return all(left.get(key) == right.get(key) for key in fields)


def _same_materials(left_state, left_record, right_state, right_record):
    if not _same_answer(left_record, right_record):
        return False
    def material(state, record):
        qid = record['question_id']
        bindings = [entry for entry in state[0].get('attachment_bindings', []) if qid in entry['question_ids']]
        snapshot = qa._read_json(state[1] / 'attachment-snapshot.json') if bindings else {}
        pages = {page['name']: page for page in snapshot.get('sheets', [])}
        return [dict(binding={key: value for key, value in entry.items()
                              if key not in ('attachment_id', 'import_id', 'question_ids')},
                     page=pages.get(entry['sheet'])) for entry in bindings]
    return material(left_state, left_record) == material(right_state, right_record)


def _latest(states):
    """只使用跨修订严格递增且唯一的编号证明先后；未编号不猜测。"""
    if len(states) == 1:
        return states[0]
    numbers = [state[0].get('version_number') for state in states]
    if all(type(number) is int for number in numbers) and len(set(numbers)) == len(numbers):
        return max(states, key=lambda state: state[0]['version_number'])
    return None


def _migrate_scope(root, template, sid):
    scope_dir = qa._path(root, str(qa._base(root, template['module']).relative_to(root)), 'scopes', sid)
    history = []
    for pointer in sorted(scope_dir.glob('*/current.json')):
        if pointer.parent.name == template['revision']:
            continue
        old_template = load_template_revision(template['module'], pointer.parent.name)
        state = qa._snapshot(root, old_template, sid)
        history.append((old_template, state))
    if not history:
        return None
    current_path = qa._scope_dir(root, template['module'], sid, template['revision']) / 'current.json'
    current = qa._snapshot(root, template, sid) if current_path.exists() else None
    identities = [_identity(state) for _, state in history]
    processed = current[0].get('migration', {}).get('sources', []) if current else []
    fresh = [(old, state) for old, state in history if _identity(state) not in processed]
    if not fresh:
        pending = len(current[0].get('migration_candidates', [])) if current else 0
        if pending:
            return dict(module=template['module'], scope_id=sid, source_revisions=[],
                target_revision=template['revision'], inherited_count=0, pending_count=pending,
                answer_version=current[0]['answer_version'])
        return None
    labels = {state[0]['scope'] for _, state in history}
    if current:
        labels.add(current[0]['scope'])
    if len(labels) != 1 or qa._digest(qa.normalize_scope(next(iter(labels))).encode())[:16] != sid:
        raise ValueError('历史答卷业务范围身份不一致')
    prior = {record['question_id']: record for record in current[0]['records']} if current else {}
    merged, candidates = dict(prior), list(current[0].get('migration_candidates', [])) if current else []
    grouped, question_maps, page_maps = {}, {}, {}
    for old, state in fresh:
        question_maps[old['revision']] = question_mapping(old, template)
        page_maps[old['revision']] = attachment_mapping(old, template)
        for record in state[0]['records']:
            target = question_maps[old['revision']].get(record['question_id'])
            # 未映射题不与恰好复用相同题号的新题混组。
            key = target if target else (old['revision'], record['question_id'])
            grouped.setdefault(key, []).append((old, state, record))
    inherited, uploads = {}, qa._current_uploads(current)
    used_pages = {entry['sheet']: None for entry in uploads}
    now = datetime.now(timezone.utc).isoformat()
    for key, values in grouped.items():
        qid = key if isinstance(key, str) else None
        winner = _latest([value[1] for value in values])
        chosen = next((value for value in values if value[1] is winner), None)
        if chosen is None and all(_same_materials(values[0][1], values[0][2], value[1], value[2]) for value in values):
            chosen = values[0]
        if chosen and qid:
            old, state, record = chosen
            source_qid = record['question_id']
            pages = page_maps[old['revision']]
            bindings = [entry for entry in qa._current_uploads(state) if source_qid in entry['question_ids']]
            old_page_names = {page['name'] for page in old['attachments']}
            unsafe = any((entry.get('template_sheet', entry['sheet']) in old_page_names
                          and entry.get('template_sheet', entry['sheet']) not in pages)
                         or (pages.get(entry['sheet'], entry['sheet']) in used_pages
                             and used_pages[pages.get(entry['sheet'], entry['sheet'])] is not state)
                         for entry in bindings)
            if qid not in prior and not unsafe:
                provenance = dict(source_revision=record['revision'], source_template_revision=old['revision'],
                    source_question_id=source_qid, target_question_id=qid,
                    source_answer_version=state[0]['answer_version'], migrated_at=now, reason='业务含义一致，继承已确认答案')
                projected = deepcopy(record)
                for bound in projected.get('attachments', []):
                    for page in bound.get('details', []):
                        page['sheet'] = pages.get(page['sheet'], page['sheet'])
                merged[qid] = {**projected, 'question_id': qid, 'migration': provenance,
                    'revision': qa._digest(qa._json(dict(source=record['revision'], target=template['revision'],
                                                       source_question_id=source_qid, target_question_id=qid)).encode())}
                inherited[qid] = state
                for entry in bindings:
                    used_pages[pages.get(entry['sheet'], entry['sheet'])] = state
            elif unsafe or not _same_materials(current, prior[qid], state, record):
                chosen = None
        else:
            chosen = None
        if chosen is None:
            for old, state, record in values:
                source_qid = record['question_id']
                question = next(q for q in old['questions'] if q['question_id'] == source_qid)
                reason = ('题意或业务要求变化，需重新确认' if qid is None
                          else '已有新版答案、附件冲突或历史先后无法证明，需选择确认')
                candidates.append(dict(question=question, record=record, source=_identity(state), reason=reason,
                    source_question_id=source_qid, target_question_id=qid,
                    attachment_bindings=[entry for entry in state[0].get('attachment_bindings', []) if source_qid in entry['question_ids']],
                    source_workbook=str(state[1] / 'answers.xlsx')))
    for old, state in fresh:
        mapping, pages = question_maps[old['revision']], page_maps[old['revision']]
        for entry in qa._current_uploads(state):
            ids = [mapping[qid] for qid in entry['question_ids']
                   if qid in mapping and inherited.get(mapping[qid]) is state]
            if ids:
                uploads.append({**entry, 'question_ids': ids, 'sheet': pages.get(entry['sheet'], entry['sheet']),
                    'template_sheet': pages.get(entry.get('template_sheet', entry['sheet']),
                                               entry.get('template_sheet', entry['sheet']))})
    evaluated = qa._evaluate_candidates(template, merged, qa._completion_pages(template, uploads))
    version = uuid.uuid4().hex
    number = qa._next_version_number(root, template['module'], sid, template['revision'], current[0] if current else None)
    migration = dict(sources=[*processed, *[identity for identity in identities if identity not in processed]],
        target_revision=template['revision'], migrated_at=now, inherited_count=len(inherited), pending_count=len(candidates))
    memory = dict(module=template['module'], template_revision=template['revision'], scope=next(iter(labels)), scope_id=sid,
        completion_rules_version=template['completion_rules_version'], answer_version=version, version_number=number,
        version_created_at=now, version_label=qa._version_label(number, now),
        records=[evaluated[q['question_id']] for q in template['questions'] if q['question_id'] in evaluated],
        batches=current[0].get('batches', {}) if current else {}, imports=current[0].get('imports', {}) if current else {},
        migration=migration, migration_candidates=candidates)
    sources = {}
    for state in ([current] if current else []) + [state for _, state in fresh]:
        path = state[1] / 'source-manifest.json'
        if path.exists():
            sources.update(qa._read_json(path))
    qa._publish_version(root, template, memory, uploads, sources)
    return dict(module=template['module'], scope_id=sid, source_revisions=[old['revision'] for old, _ in fresh],
        target_revision=template['revision'], inherited_count=len(inherited), pending_count=len(candidates), answer_version=version)


def ensure_migrated(workspace, module=None):
    """各入口在获取草稿锁前调用；每模块独立诊断，空工作区不创建数据。"""
    root = qa._workspace(workspace)
    modules = (module,) if module else template_modules()
    summaries, reasons, drafts, imports, import_errors = [], [], [], [], []
    if not migration_write_allowed.get():
        for name in modules:
            try:
                qa.check_inspection_revision(root, name)
            except ValueError as exc:
                reasons.append(dict(module=name, reason=str(exc)))
        return dict(migration_status='blocked' if reasons else 'skipped_read_only',
                    migration_summary=[], draft_migrations=[], import_migrations=[],
                    import_migration_errors=[], blocking_reasons=reasons, legacy_markdown_sources=[])
    for name in modules:
        template = load_template(name)
        directory = qa._path(root, str(qa._base(root, name).relative_to(root)), 'scopes')
        try:
            if directory.exists() and any(directory.glob('*/*/current.json')):
                with qa.publication_lock(root, name):
                    for child in sorted(directory.iterdir()):
                        if child.is_symlink() or not child.is_dir():
                            continue
                        qa._scope_id(child.name)
                        summary = _migrate_scope(root, template, child.name)
                        if summary:
                            summaries.append(summary)
            from . import qa_imports
            import_dir = qa._path(root, '.dy_superpowers', 'research-imports')
            if import_dir.exists():
                used_imports = set()
                # 发布后的来源快照继续保留；仅迁未保存上传，不把旧收据复制进新版。
                if directory.exists() and any(directory.glob('*/*/current.json')):
                    with qa.publication_lock(root, name):
                        for pointer in sorted(directory.glob('*/*/current.json')):
                            old_template = load_template_revision(name, pointer.parent.name)
                            memory, version_dir, _ = qa._snapshot_files(root, old_template, pointer.parent.parent.name)
                            used_imports.update(memory.get('imports', {}))
                            source_path = version_dir / 'source-manifest.json'
                            if source_path.exists():
                                sources = qa._read_json(source_path)
                                used_imports.update(sources)
                                used_imports.update(entry['source_import_id'] for entry in sources.values()
                                                    if entry.get('source_import_id'))
                for folder in sorted(import_dir.iterdir()):
                    if folder.is_symlink() or not folder.is_dir() or not qa._VERSION.fullmatch(folder.name):
                        continue
                    if folder.name in used_imports:
                        continue
                    loaded = qa_imports.load_import(root, folder.name)
                    manifest = loaded['manifest']
                    if manifest['module'] != name or manifest['template_revision'] == template['revision']:
                        continue
                    try:
                        rebuilt = qa_imports.migrate_import(root, folder.name)
                    except qa_imports.ImportRegistrationError as exc:
                        import_errors.append(dict(module=name, import_id=folder.name, reason=str(exc)))
                        continue
                    imports.append(dict(module=name, source_import_id=folder.name, import_id=rebuilt['import_id'],
                        source_revision=manifest['template_revision'], target_revision=template['revision'],
                        pending_count=len({answer['question_id'] for answer in
                            [*rebuilt.get('answers', []), *rebuilt.get('migration', {}).get('pending', [])]})
                            + len(rebuilt.get('attachments', [])),
                        conflicts=rebuilt.get('migration', {}).get('conflicts', [])))
            # 不嵌套发布锁和草稿锁，与已有保存顺序一致。
            from .qa_drafts import migrate_drafts
            result = migrate_drafts(root, name)
            if result.get('migrated_drafts') or result.get('pending_count'):
                drafts.append(result)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            reasons.append(dict(module=name, reason=str(exc)))
    legacy = []
    modules_dir = qa._path(root, '.dy_superpowers', 'modules')
    if modules_dir.exists() and not modules_dir.is_symlink():
        for name in modules:
            module_dir = modules_dir / name
            if module_dir.is_symlink() or not module_dir.is_dir():
                continue
            for path in module_dir.glob('*.md'):
                if not path.is_symlink() and path.is_file():
                    legacy.append(str(path.relative_to(root)))
    pending = (sum(summary['pending_count'] for summary in summaries)
               + sum(item.get('pending_count', 0) for item in drafts + imports) + len(import_errors))
    status = 'blocked' if reasons else 'pending_confirmation' if pending else 'migrated' if summaries or drafts or imports else 'current'
    return dict(migration_status=status, migration_summary=summaries, draft_migrations=drafts, import_migrations=imports,
                import_migration_errors=import_errors, blocking_reasons=reasons, legacy_markdown_sources=legacy)
