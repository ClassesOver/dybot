"""未确认草稿、固定卡片和基于候选修订的正式提交。"""
from __future__ import annotations

import copy
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import qa_store as qa
from .qa_templates import load_template
from .storage import atomic_write, record_lock


def _file(root, module, draft_id):
    if not isinstance(draft_id, str) or not qa._VERSION.fullmatch(draft_id):
        raise ValueError('草稿标识无效')
    return qa._path(root, '.dy_superpowers', 'research-drafts', module, draft_id + '.json')


def _load(root, module, draft_id):
    path = _file(root, module, draft_id)
    if not path.is_file():
        raise ValueError('草稿不存在')
    state = qa._open_envelope(path)
    if state.get('module') != module or state.get('draft_id') != draft_id:
        raise ValueError('草稿身份不一致')
    return state


def _revision(state):
    state['draft_revision'] = uuid.uuid4().hex
    state['cards'] = {}


def migrate_drafts(workspace, module):
    """入口在正式迁移完成后调用；草稿读取本身不执行隐式写入。"""
    from . import qa_templates, qa_imports
    root, template = qa._workspace(workspace), load_template(module)
    directory = qa._path(root, '.dy_superpowers', 'research-drafts', module)
    report = dict(module=module, target_revision=template['revision'], migrated_drafts=[], pending_count=0)
    if not directory.exists():
        return report
    for path in sorted(directory.glob('*.json')):
        if path.is_symlink() or not qa._VERSION.fullmatch(path.stem):
            continue
        with record_lock(path):
            state = _load(root, module, path.stem)
            if state['phase'] == 'closed' or state['template_revision'] == template['revision']:
                report['pending_count'] += (len(state.get('migration_candidates', []))
                    + len(state.get('migration_conflicts', [])) + len(state.get('migration_upload_candidates', [])))
                continue
            source_revision = state['template_revision']
            try:
                historical = qa_templates.load_template_revision(module, source_revision)
            except ValueError as exc:
                raise ValueError(f'旧草稿模板无法迁移：{exc}') from exc
            old_questions = {q['question_id']: q for q in historical['questions']}
            question_map = qa_templates.question_mapping(historical, template)
            page_map = qa_templates.attachment_mapping(historical, template)
            current = qa.read_qa(root, module, state['scope_id'])
            prior = {record['question_id']: record for record in current['records']}
            original = path.read_bytes()
            migrated = copy.deepcopy(state)
            kept, candidates, conflicts = [], list(state.get('migration_candidates', [])), []
            source_baseline = state.get('baseline', {})
            baseline = {question_map[qid]: copy.deepcopy(value) for qid, value in source_baseline.items()
                        if qid in question_map}
            for answer in migrated['answers']:
                source_qid = answer['question_id']
                qid = question_map.get(source_qid)
                if qid is None:
                    candidates.append(dict(question=copy.deepcopy(old_questions.get(source_qid)), answer=copy.deepcopy(answer),
                        source_revision=source_revision, source_question_id=source_qid, target_question_id=None,
                        reason='题意或附件要求变化，或无法唯一对应当前题号'))
                    continue
                answer['question_id'] = qid
                for bound in answer.get('attachments', []):
                    for page in bound.get('details', []):
                        page['sheet'] = page_map.get(page['sheet'], page['sheet'])
                for page in answer.get('details', []):
                    page['sheet'] = page_map.get(page['sheet'], page['sheet'])
                record = prior.get(qid)
                expected = answer.get('expected_revision')
                old_baseline = source_baseline.get(source_qid, {})
                inherited = record.get('migration', {}) if record else {}
                proven = (record is not None and expected is not None
                    and old_baseline.get('revision') == expected
                    and inherited.get('source_revision') == expected
                    and inherited.get('source_template_revision') == source_revision
                    and inherited.get('source_question_id', qid) == source_qid)
                if proven:
                    answer['expected_revision'] = record['revision']
                    baseline[qid] = dict(revision=record['revision'], attachments=copy.deepcopy(record['attachments']))
                elif expected != (record['revision'] if record else None):
                    conflicts.append(dict(question_id=qid, expected_revision=expected,
                        current_revision=record['revision'] if record else None,
                        reason='草稿基线与当前正式答卷不同，须核对后重新确认'))
                kept.append(answer)
            migrated_uploads, upload_candidates = [], list(state.get('migration_upload_candidates', []))
            for entry in state.get('uploads', []):
                loaded = qa_imports.load_import(root, entry['import_id'])
                if loaded['manifest']['template_revision'] == template['revision']:
                    migrated_uploads.append(copy.deepcopy(entry))
                    continue
                imported = qa_imports.migrate_import(root, entry['import_id'])
                mapping = imported.get('migration', {}).get('attachment_id_map', {})
                bindings = []
                for binding in entry['attachment_bindings']:
                    if binding['attachment_id'] not in mapping or any(qid not in question_map
                            for qid in binding['question_ids']):
                        upload_candidates.append(dict(upload=copy.deepcopy(entry), source_revision=source_revision,
                            reason='附件绑定无法唯一转换，须重新选择问题和策略'))
                        break
                    bindings.append({**copy.deepcopy(binding), 'attachment_id': mapping[binding['attachment_id']],
                        'question_ids': [question_map[qid] for qid in binding['question_ids']]})
                else:
                    migrated_uploads.append(dict(import_id=imported['import_id'], attachment_bindings=bindings))
            migrated.update(template_revision=template['revision'], answers=kept, baseline=baseline,
                uploads=migrated_uploads, migration_candidates=candidates, migration_conflicts=conflicts,
                migration_upload_candidates=upload_candidates, migration_previous_mode=state.get('mode'), mode=None,
                attachment_preview=[], upload_confirmation_digest=None, completion_context=None,
                migration=dict(source_revision=source_revision, target_revision=template['revision'],
                    question_id_map=question_map,
                    migrated_at=datetime.now(timezone.utc).isoformat()))
            _revision(migrated)
            # 旧批次不能绕过新卡片确认；保留原提交绑定供诊断和原版收据核对。
            migrated['migration_submissions'] = migrated.pop('submissions', {})
            migrated['submissions'] = {}
            backup = qa._path(root, str(directory.relative_to(root)), 'migration-backups',
                state['draft_id'] + '-' + qa._digest(original)[:16] + '.json')
            backup.parent.mkdir(exist_ok=True)
            if not backup.exists():
                atomic_write(backup, original.decode('utf-8'))
            qa._write_envelope(path, migrated)
            report['migrated_drafts'].append(state['draft_id'])
            report['pending_count'] += len(candidates) + len(conflicts) + len(upload_candidates)
    return report


def _normalize(template, values):
    if not isinstance(values, list):
        raise ValueError('草稿答案须为列表')
    result, seen = [], set()
    questions = {q['question_id']: q for q in template['questions']}
    for item in values:
        required = {'question_id', 'answer', 'research_complete', 'expected_revision'}
        if not isinstance(item, dict) or not required <= set(item) or set(item) - required - {
                'pending', 'completion_basis', 'details', 'attachments', 'completion_review'}:
            raise ValueError('草稿答案字段无效')
        qid = item['question_id']
        if qid not in questions or qid in seen:
            raise ValueError('草稿问题不存在或重复')
        seen.add(qid)
        # 共用正式字段的安全检查，但草稿不校验附件文件或构建工作簿。
        core = {k: v for k, v in item.items() if k in required or k in ('attachments', 'completion_review')}
        normalized = qa._validate_answers(None, template, [core], verify_attachments=False)[0]
        for bound in normalized.get('attachments', []):
            if Path(bound['reference']).parts[:2] in (('.dy_superpowers', 'research-drafts'),
                                                       ('.dy_superpowers', 'research-saves')):
                raise ValueError('正式材料不能引用可清理或可变的调研草稿及保存状态')
        pending = item.get('pending', [])
        if not isinstance(pending, list):
            raise ValueError('待补内容须为列表')
        normalized['pending'] = [qa._safe_text(v, '待补内容') for v in pending]
        normalized['completion_basis'] = qa._safe_text(item.get('completion_basis', ''), '完成依据')
        normalized['details'] = qa._attachment_details(item.get('details', []), template, questions[qid])
        normalized['answer_complete'] = normalized['research_complete']
        result.append(normalized)
    return result


def _gaps(template, item):
    if 'completion' in item:
        return list(item['completion']['gaps'])
    gaps = list(item['pending'])
    pages = {a['name']: a for a in template['attachments']}
    details = list(item['details'])
    for bound in item.get('attachments', []):
        details.extend(bound.get('details', []))
    for page in details:
        required = [h for h in pages[page['sheet']]['headers'] if '*' in h or '＊' in h]
        # A populated optional sheet is evidence that its list was supplied. Do
        # not turn a model-invented group-level "待核对" note into a blocking gap.
        if page['rows'] and not required:
            gaps = [gap for gap in gaps if page['sheet'] not in gap]
        if not page['rows']:
            gaps.append(page['sheet'] + '：清单为空')
        for number, row in enumerate(page['rows'], 1):
            for field in required:
                value = row.get(field)
                if value is None or (isinstance(value, str) and not value.strip()):
                    gaps.append(f'{page["sheet"]} 第{number}行缺少 {field}')
    return gaps


def _card(template, state, selected, recovered):
    questions = {q['question_id']: q for q in template['questions']}
    lines = []
    for item in selected:
        question = questions.get(item['question_id'])
        question_text = question['question'] if question else '模板已变化，请核对原问题'
        if question and question_text == '/':
            question_text = question['config_item'] + '（共用已关联问题的依据）'
        gaps = _gaps(template, item) if state['template_revision'] == template['revision'] else ['模板已变化，须重新映射确认']
        visible_gaps = []
        for gap in gaps:
            is_material = (any(re.fullmatch(re.escape(page['name']) + r'(：清单为空| 第[0-9]+行缺少 .+)', gap)
                               for page in template['attachments'])
                           or re.search(r'(附件|材料|清单)[：:，,\s]*(待提供|待上传|未提供|未上传|缺失)'
                                        r'|(缺少|缺失|待提供|待上传)[：:，,\s]*(附件|材料|清单)', gap))
            text = '相关材料待提供' if is_material else gap
            if text not in visible_gaps:
                visible_gaps.append(text)
        counts = item.get('attachment_counts', [])
        lines.extend(['问题：' + question_text, '整理后的回答：' + (item['answer'] or '无'),
                      '关联附件数据条数：' + ('；'.join(f"{page['sheet']}：{page['count']} 条" for page in counts) or '0 条'),
                      '待补内容：' + ('；'.join(visible_gaps) or '无'),
                      '完成情况：' + ('完整' if item['research_complete'] and not gaps else '部分完成')])
        lines.append('')
    cards = state.get('attachment_preview', [])
    if cards:
        lines.append('附件绑定摘要：')
        for card in cards:
            for bound in card['attachments']:
                texts = '；'.join(questions[qid]['question'] for qid in bound['question_ids'])
                operation = '覆盖' if bound['action'] == 'replace' else '新增'
                lines.append(f"文件：{card['filename']}；工作表：{bound['sheet']} → {bound['target_sheet']}；对应问题：{texts}；操作：{operation}")
        lines.append('')
    lines.append('请选择：' + ('确认保存并结束；修改内容；放弃未保存内容并结束' if state['phase'] == 'ending'
                              else '确认保存并继续；修改内容；继续问答'))
    return '\n'.join(lines)


def next_step(template, state, current):
    """只读决定本轮下一步，进度查询不创建或改变草稿。"""
    if state['phase'] == 'closed':
        return {'next_action': 'closed'}
    if state.get('mode') is None:
        return {'next_action': 'choose_method', 'method_prompt': '请选择调研方式：\n1. 模板填答\n2. 逐题问答'}
    if state.get('migration_candidates') or state.get('migration_conflicts') or state.get('migration_upload_candidates'):
        return {'next_action': 'resolve_migration_candidates', 'message': '历史草稿存在题意变化、附件绑定或正式基线冲突，请核对迁移候选后重新填答确认'}
    if state.get('upload_conflict'):
        return {'next_action': 'clarify_attachments', 'message': state['upload_conflict']}
    if state['phase'] == 'ending' or state.get('confirmation_requested'):
        return {'next_action': 'confirm_batch'}
    if state['mode'] == 'template':
        return {'next_action': 'export_checklist' if state.get('template_export_pending') else 'collect_uploads'}
    collected = {item['question_id'] for item in state['answers']}
    collected.update(state.get('collected_question_ids', []))
    collected.update(state.get('paused_question_ids', []))
    collected.update(record['question_id'] for record in current['records'] if record['research_complete'])
    question = next((q for q in template['questions'] if q['question_id'] not in collected), None)
    return {'next_action': 'ask_next', 'next_question': copy.deepcopy(question)} if question else {'next_action': 'review_pending'}


def _answer_values(items):
    return [{**{k: copy.deepcopy(v) for k, v in item.items() if k in {
        'question_id', 'answer', 'expected_revision', 'attachments', 'pending',
        'completion_basis', 'completion_review'}},
        'research_complete': item.get('answer_complete', item['research_complete'])} for item in items]


def _view(root, template, state, question_ids=None, recovered=False):
    if state['template_revision'] != template['revision']:
        raise ValueError('不支持旧草稿，请使用最新版模板重新填答')
    current = qa.read_qa(root, state['module'], state['scope_id'])
    prior = {record['question_id']: record for record in current['records']}
    selected = state['answers']
    if question_ids is not None and question_ids != [a['question_id'] for a in selected]:
        raise ValueError('批量确认须包含全部未保存候选')
    values = _answer_values(selected)
    uploaded = [{**entry, 'workbook_path': current['path'], 'source_sheet': entry['sheet'],
                'workbook_sha256': current['workbook_sha256']} for entry in current.get('attachment_bindings', [])]
    upload_preview = None
    state['upload_conflict'] = None
    if state.get('uploads'):
        from .qa_imports import prepare_batch
        try:
            upload_preview = prepare_batch(root, state['module'], state['uploads'],
                scope=state['scope'], scope_id=state['scope_id'], answers=values)
            uploaded = upload_preview['uploaded_sheets']
        except ValueError as exc:
            if not any(text in str(exc) for text in ('多个替换', '当前答卷版本或范围已变化')):
                raise
            state['upload_conflict'] = str(exc)
    pages = qa._completion_pages(template, uploaded)
    projected = qa._evaluate_candidates(template, qa._merge_candidates(prior, values), pages)
    selected_ids = {item['question_id'] for item in selected}
    affected = [record for qid, record in prior.items() if qid not in selected_ids
                and projected[qid]['completion'] != record.get('completion')]
    if affected and (selected or state.get('uploads')):
        for record in affected:
            raw = _answer_values([record])[0]
            raw['expected_revision'] = record['revision']
            state['answers'].extend(_normalize(template, [raw]))
        order = {q['question_id']: index for index, q in enumerate(template['questions'])}
        state['answers'].sort(key=lambda item: order[item['question_id']])
        _revision(state)
        return _view(root, template, state, question_ids, recovered)
    context = {'scope_id': current['scope_id'], 'answer_version': current['answer_version']}
    changed = state.get('completion_context') != context
    state['completion_context'] = context
    attachment_templates = {entry['name']: entry for entry in template['attachments']}
    from .qa_completion import data_rows, _columns
    questions = {question['question_id']: question for question in template['questions']}
    for item in selected:
        result = projected.get(item['question_id'])
        if result is None:
            continue
        counts = []
        for page in pages:
            if item['question_id'] not in page['question_ids']:
                continue
            matches = [attachment_templates[name] for name in questions[item['question_id']].get('attachment_names', [])
                if name in attachment_templates and (page.get('template_sheet') == name
                    or page['sheet'] == name or _columns(page, attachment_templates[name]) is not None)]
            definition = matches[0] if len(matches) == 1 else {}
            counts.append({'sheet': page['sheet'], 'count': len(data_rows(page, definition))})
        changed = changed or item.get('completion') != result['completion'] or item.get('attachment_counts') != counts
        item.setdefault('answer_complete', item['research_complete'])
        item.update(research_complete=result['research_complete'], completion=result['completion'], attachment_counts=counts)
    preview_cards = upload_preview['confirmation_cards'] if upload_preview else []
    upload_digest = upload_preview['confirmation_digest'] if upload_preview else None
    changed = changed or state.get('upload_confirmation_digest') != upload_digest
    state.update(attachment_preview=preview_cards, upload_confirmation_digest=upload_digest)
    if changed:
        _revision(state)
    digest = qa._digest(qa._json({'draft_id': state['draft_id'], 'revision': state['draft_revision'],
        'template': state['template_revision'], 'scope_id': state['scope_id'], 'scope': state['scope'],
        'phase': state['phase'], 'mode': state['mode'], 'answers': selected, 'uploads': state.get('uploads', []),
        'upload_confirmation_digest': upload_digest, 'completion_context': context}).encode())
    step = next_step(template, state, current)
    confirming = step['next_action'] == 'confirm_batch' and bool(selected or state.get('uploads'))
    if confirming:
        state.setdefault('cards', {})[digest] = [a['question_id'] for a in selected]
    return {**{k: copy.deepcopy(v) for k, v in state.items() if k not in ('submissions', 'cards', 'baseline')},
            'answers': copy.deepcopy(selected), 'confirmation_digest': digest if confirming else None,
            'template_changed': False, 'can_write_confirmed': False,
            'card': _card(template, state, selected, recovered) if confirming else '',
            'question_ids': [a['question_id'] for a in selected], **step}


def _reconcile(root, state, verified_result=None, verified_receipts=None):
    """发布成功而清理未完成时，按正式收据补做清理；不从状态文件推测成功。"""
    pending = [(key, sub) for key, sub in state['submissions'].items() if not sub.get('settled')]
    if not pending:
        return False
    template = load_template(state['module'])
    try:
        memories = [verified_result] if verified_result is not None else [m for m, _, _ in qa._states(root, template)]
    except ValueError:
        # 正式版本无法完整核实时不清理候选；草稿读取不依赖该版本通过校验。
        return False
    receipts = verified_receipts if verified_receipts is not None else {key: receipt for memory in memories
                for key, receipt in memory.get('batches', {}).items()}
    base = qa._base(root, state['module'])
    changed = False
    for key, submission in pending:
        receipt = receipts.get(key)
        file = qa._path(root, str(base.relative_to(root)), 'batches', key + '.json')
        if receipt is None and file.exists():
            receipt = qa._open_envelope(file)
        if not receipt or receipt.get('payload_hash') != submission['payload_hash']:
            continue
        submitted = {a['question_id']: a for a in submission['candidates']}
        state['answers'] = [a for a in state['answers'] if a != submitted.get(a['question_id'])]
        submitted_uploads = submission.get('uploads', [])
        state['uploads'] = [entry for entry in state.get('uploads', []) if entry not in submitted_uploads]
        state['scope_id'] = submission['scope_id']
        state['scope'] = submission['scope']
        selected = next((m for m in memories if m['scope_id'] == state['scope_id']), None)
        if selected:
            state['baseline'] = {a['question_id']: {'attachments': a['attachments'], 'revision': a['revision']}
                                 for a in selected['records']}
        submission['settled'] = True
        if not state['answers'] and not state.get('uploads'):
            state['confirmation_requested'] = False
        if not state['answers'] and not state.get('uploads') and state['phase'] == 'ending':
            state['phase'] = 'closed'
        changed = True
    if changed:
        _revision(state)
    return changed


def draft_action(workspace, module, *, action, draft_id=None, expected_revision=None,
                 answers=None, phase=None, mode=None, paused_question_ids=None, scope_id=None,
                 question_ids=None, recovered=False, uploads=None, remove_import_ids=None,
                 resolved_migration_candidates=None):
    root, template = qa._workspace(workspace), load_template(module)
    if resolved_migration_candidates is not None and action != 'save':
        raise ValueError('迁移候选处置只能随草稿 save 明确提交')
    if action == 'read' and draft_id is None:
        directory = qa._path(root, '.dy_superpowers', 'research-drafts', module)
        items = []
        if directory.exists():
            for path in sorted(directory.glob('*.json')):
                if path.is_symlink() or not qa._VERSION.fullmatch(path.stem):
                    continue
                value = draft_action(root, module, action='read', draft_id=path.stem)
                if value['phase'] != 'closed':
                    items.append({k: value[k] for k in ('draft_id', 'draft_revision', 'phase', 'scope_id', 'mode')}
                                 | {'candidate_count': len(value['answers']),
                                    'summary': '；'.join(a['answer'][:80] for a in value['answers'][:3])})
        return {'module': module, 'drafts': items, 'can_write_confirmed': False}
    if action not in ('read', 'save', 'discard', 'start', 'choose_method', 'prepare_confirmation', 'continue'):
        raise ValueError('草稿操作无效')
    if action not in ('save', 'start') and not draft_id:
        raise ValueError('须指定草稿')
    new = draft_id is None
    if new and expected_revision is not None:
        raise ValueError('新草稿不能指定已有修订')
    draft_id = draft_id or uuid.uuid4().hex
    path = _file(root, module, draft_id)
    if action == 'read' and not path.exists():
        raise ValueError('草稿不存在')
    path.parent.mkdir(parents=True, exist_ok=True)
    with record_lock(path):
        if new:
            if scope_id:
                current = qa.read_qa(root, module, scope_id)
                scope = current['scope']
            else:
                current = qa.read_qa(root, module)
                if current['scope_mode'] == 'multiple':
                    scope = '当前项目'
                elif current['scope_mode'] == 'selected':
                    scope_id = current['scope_id']
                    scope = current['scope']
                else:
                    scope = '当前项目'
            state = dict(module=module, draft_id=draft_id, draft_revision=uuid.uuid4().hex,
                         template_revision=template['revision'], scope_id=scope_id, scope=scope,
                         phase='asking', mode=None, paused_question_ids=[], answers=[], uploads=[],
                         confirmation_requested=False, template_export_pending=False, collected_question_ids=[],
                         submissions={}, cards={},
                         baseline={a['question_id']: {'attachments': a['attachments'], 'revision': a['revision']}
                                   for a in current['records']})
        else:
            state = _load(root, module, draft_id)
        before = copy.deepcopy(state)
        if action == 'read':
            if _reconcile(root, state):
                qa._write_envelope(path, state)
            view = _view(root, template, state, question_ids, recovered)
            qa._write_envelope(path, state)
            return view
        if not new and expected_revision != state['draft_revision']:
            raise ValueError('草稿修订冲突，请重新读取')
        if action == 'discard':
            from .qa_save_control import active_for_draft
            if active_for_draft(root, module, draft_id):
                raise ValueError('仍有保存尝试在途，先取消并核实结果')
            _reconcile(root, state)
            state['answers'], state['uploads'], state['phase'] = [], [], 'closed'
            state['confirmation_requested'] = False
            state['attachment_preview'] = []
            state['collected_question_ids'] = []
            state['upload_confirmation_digest'] = None
            if 'migration' in state:
                state['migration_candidates'], state['migration_conflicts'] = [], []
                state['migration_upload_candidates'] = []
                state['migration_submissions'] = {}
        else:
            if action == 'start':
                if answers or uploads or remove_import_ids or phase:
                    raise ValueError('启动调研须先选择调研方式，再提交业务内容')
                state['mode'] = None
                state['template_export_pending'] = False
                state['collected_question_ids'] = []
            elif action == 'choose_method':
                if mode not in ('interactive', 'template'):
                    raise ValueError('请选择调研方式：模板填答或逐题问答')
                if state.get('mode') is not None:
                    raise ValueError('本轮已选择调研方式，重新开始时请使用 start')
                state['mode'] = mode
                state['template_export_pending'] = mode == 'template'
            elif state.get('mode') is None:
                if new and not answers and not uploads:
                    pass
                else:
                    raise ValueError('请先选择调研方式：模板填答或逐题问答')
            elif mode is not None:
                raise ValueError('填答方式只能在启动后通过 choose_method 选择')
            if action in ('save', 'continue'):
                state['template_export_pending'] = False
            if action == 'prepare_confirmation':
                state['confirmation_requested'] = True
            elif action == 'continue':
                if state['phase'] == 'ending':
                    raise ValueError('结束确认阶段不能自动退回问答')
                state['confirmation_requested'] = False
            if state['template_revision'] != template['revision']:
                raise ValueError('模板已变化，原草稿保留，请新建草稿重新映射确认')
            if state['phase'] == 'closed':
                raise ValueError('调研已结束，请新建草稿')
            if scope_id is not None and scope_id != state['scope_id']:
                raise ValueError('不能改变草稿业务范围')
            if resolved_migration_candidates is not None:
                if not isinstance(resolved_migration_candidates, list):
                    raise ValueError('迁移候选处置须为列表')
                keys = []
                for item in resolved_migration_candidates:
                    if (not isinstance(item, dict) or set(item) != {'source_revision', 'source_question_id'}
                            or any(not isinstance(value, str) or not value for value in item.values())):
                        raise ValueError('迁移候选处置须提供来源模板修订和来源题号')
                    keys.append((item['source_revision'], item['source_question_id']))
                candidates = state.get('migration_candidates', [])
                def candidate_key(candidate):
                    return (candidate['source_revision'],
                            candidate.get('source_question_id', candidate['answer']['question_id']))
                available = {candidate_key(candidate) for candidate in candidates}
                if len(set(keys)) != len(keys) or any(key not in available for key in keys):
                    raise ValueError('迁移候选来源不存在或重复，请重新读取后明确选择')
                selected = [candidate for candidate in candidates if candidate_key(candidate) in keys]
                state.setdefault('migration_resolutions', []).extend(
                    dict(candidate=copy.deepcopy(candidate), resolved_at=datetime.now(timezone.utc).isoformat(),
                         resolution='用户明确处置旧候选，保留新题回答') for candidate in selected)
                state['migration_candidates'] = [candidate for candidate in candidates if candidate_key(candidate) not in keys]
            updates = _normalize(template, answers or [])
            collected = set(state.get('collected_question_ids', []))
            collected.update(item['question_id'] for item in updates)
            state['collected_question_ids'] = [q['question_id'] for q in template['questions'] if q['question_id'] in collected]
            merged = {a['question_id']: a for a in state['answers']}
            if any(a['expected_revision'] != state.get('baseline', {}).get(a['question_id'], {}).get('revision')
                   for a in updates):
                latest = qa.read_qa(root, module, state['scope_id'])
                state['baseline'] = {a['question_id']: {'attachments': a['attachments'], 'revision': a['revision']}
                                     for a in latest['records']}
            for item, raw in zip(updates, answers or []):
                baseline = state.get('baseline', {}).get(item['question_id'], {})
                old = merged.get(item['question_id'], {})
                if not old or old['expected_revision'] != item['expected_revision']:
                    old = baseline
                for field in ('attachments', 'details', 'pending', 'completion_basis', 'completion_review'):
                    if field not in raw and field in old:
                        item[field] = copy.deepcopy(old[field])
                previous = {(a['reference'], a['sha256']): a for a in baseline.get('attachments', [])}
                previous.update({(a['reference'], a['sha256']): a for a in old.get('attachments', [])})
                for bound in item.get('attachments', []):
                    prior = previous.get((bound['reference'], bound['sha256']), {})
                    if 'details' not in bound and 'details' in prior:
                        bound['details'] = copy.deepcopy(prior['details'])
                if item['details'] and 'attachments' in item:
                    item['attachments'] = [a for a in item['attachments']
                        if not a['reference'].startswith('.dy_superpowers/research-materials/')]
                if ({k: v for k, v in old.items() if k not in ('completion', 'research_complete', 'attachment_counts')}
                        == {k: v for k, v in item.items() if k != 'research_complete'}):
                    item = copy.deepcopy(old)
                merged[item['question_id']] = item
            if updates and (state.get('migration_candidates') or state.get('migration_conflicts')):
                latest = qa.read_qa(root, module, state['scope_id'])
                current_revisions = {record['question_id']: record['revision'] for record in latest['records']}
                resolved = {item['question_id'] for item in updates
                    if item['expected_revision'] == current_revisions.get(item['question_id'])}
                state['migration_candidates'] = [item for item in state.get('migration_candidates', [])
                    if item.get('target_question_id', item['answer']['question_id']) not in resolved]
                state['migration_conflicts'] = [item for item in state.get('migration_conflicts', [])
                    if item['question_id'] not in resolved]
            state['answers'] = [merged[q['question_id']] for q in template['questions'] if q['question_id'] in merged]
            if phase is not None:
                if phase not in ('asking', 'ending') or (state['phase'] == 'ending' and phase == 'asking'):
                    raise ValueError('结束确认阶段不能自动退回问答')
                state['phase'] = phase
            if paused_question_ids is not None:
                if not set(paused_question_ids) <= {q['question_id'] for q in template['questions']}:
                    raise ValueError('暂缓问题无效')
                state['paused_question_ids'] = list(dict.fromkeys(paused_question_ids))
            if uploads is not None:
                if not isinstance(uploads, list):
                    raise ValueError('上传候选须为列表')
                merged_uploads = {entry['import_id']: entry for entry in state.get('uploads', [])}
                for entry in uploads:
                    if not isinstance(entry, dict) or set(entry) != {'import_id', 'attachment_bindings'}:
                        raise ValueError('上传候选须提供 import_id 和 attachment_bindings')
                    merged_uploads[entry['import_id']] = copy.deepcopy(entry)
                state['uploads'] = list(merged_uploads.values())
            if remove_import_ids is not None:
                if not isinstance(remove_import_ids, list) or any(not isinstance(key, str) for key in remove_import_ids):
                    raise ValueError('移除上传标识须为列表')
                state['uploads'] = [entry for entry in state.get('uploads', []) if entry['import_id'] not in remove_import_ids]
                if 'migration_upload_candidates' in state:
                    state['migration_upload_candidates'] = [entry for entry in state['migration_upload_candidates']
                        if entry['upload']['import_id'] not in remove_import_ids]
            # 只补充附件时，仍把受影响的已确认答案纳入同一张确认卡片。
            bound_ids = {qid for entry in state.get('uploads', []) for binding in entry['attachment_bindings']
                         for qid in binding['question_ids']}
            missing = bound_ids - {item['question_id'] for item in state['answers']}
            if missing:
                latest = qa.read_qa(root, module, state['scope_id'])
                existing = {item['question_id']: item for item in latest['records']}
                for qid in missing:
                    if qid not in existing:
                        raise ValueError('附件绑定的问题尚无已确认答案，请同时提交答案')
                    item = existing[qid]
                    raw = {k: copy.deepcopy(v) for k, v in item.items() if k in {
                        'question_id', 'answer', 'attachments', 'pending', 'completion_basis', 'completion_review'}}
                    raw.update(expected_revision=item['revision'],
                        research_complete=item.get('answer_complete', item['research_complete']))
                    state['answers'].extend(_normalize(template, [raw]))
                order = {q['question_id']: index for index, q in enumerate(template['questions'])}
                state['answers'].sort(key=lambda item: order[item['question_id']])
            if (state['phase'] == 'ending' and not state['answers'] and not state.get('uploads')
                    and not state.get('migration_candidates') and not state.get('migration_upload_candidates')):
                state['phase'] = 'closed'
        if state != before:
            _revision(state)
        if action == 'discard':
            # 清除未确认内容，只保留已提交批次的最小绑定，供响应丢失后幂等核实。
            state['baseline'], state['paused_question_ids'], state['cards'] = {}, [], {}
            state['submissions'] = {key: {k: sub[k] for k in (
                'draft_revision', 'confirmation_digest', 'question_ids', 'payload_hash', 'scope_id', 'settled')}
                for key, sub in state['submissions'].items() if sub.get('settled')}
            qa._write_envelope(path, state)
            return {'module': module, 'draft_id': draft_id, 'phase': 'closed', 'discarded': True,
                    'can_write_confirmed': False}
        view = _view(root, template, state, question_ids, recovered)
        qa._write_envelope(path, state)
        return view


def commit_draft(workspace, module, *, draft_id, draft_revision, confirmation_digest, batch_id,
                 question_ids, confirmed, confirmed_by='未提供', save_control=None):
    if confirmed is not True:
        raise ValueError('保存草稿需要明确确认')
    root, template = qa._workspace(workspace), load_template(module)
    path = _file(root, module, draft_id)
    key = qa._digest(batch_id.encode())
    with record_lock(path):
        state = _load(root, module, draft_id)
        submission = state['submissions'].get(key)
        if submission:
            if _reconcile(root, state):
                qa._write_envelope(path, state)
            if (submission['draft_revision'] != draft_revision or submission['confirmation_digest'] != confirmation_digest
                    or submission['question_ids'] != question_ids):
                raise ValueError('同一批次不能确认不同内容')
            if submission.get('settled'):
                from .qa_save_control import _receipt
                receipt = _receipt(root, module, key)
                if receipt is None or receipt.get('payload_hash') != submission['payload_hash']:
                    raise ValueError('正式提交收据无法核实，请保留当前状态')
                if save_control:
                    from .qa_save_control import bind_payload
                    bind_payload(root, *save_control, submission['payload_hash'])
                return qa._replay_result(root, template, submission['scope_id'], receipt['answer_version'])
            if state['draft_revision'] != draft_revision:
                raise ValueError('草稿修订已变化，旧批次未发布，请重新确认')
            refreshed = _view(root, template, state, question_ids)
            if refreshed['confirmation_digest'] != confirmation_digest:
                raise ValueError('确认内容或完成依据已变化，请重新确认')
        else:
            if state['template_revision'] != template['revision']:
                raise ValueError('模板已变化，请重新映射确认')
            if state.get('migration_candidates') or state.get('migration_conflicts') or state.get('migration_upload_candidates'):
                raise ValueError('历史草稿仍有迁移候选或正式基线冲突，请先核对并重新确认')
            if state['draft_revision'] != draft_revision:
                raise ValueError('草稿修订冲突，请重新展示确认卡片')
            # 确认只覆盖卡片展示的题目；结束卡片必须覆盖全部未保存候选。
            ids = state.get('cards', {}).get(confirmation_digest)
            if ids != question_ids:
                raise ValueError('确认卡片未生成或内容已变化，请重新读取确认卡片')
            view = _view(root, template, state, question_ids)
            if view['confirmation_digest'] != confirmation_digest or not view['answers']:
                raise ValueError('确认摘要不匹配或没有待保存内容')
            candidates = view['answers']
            current = qa.read_qa(root, module, state['scope_id'])
            if current['scope_mode'] == 'multiple':
                raise ValueError('历史答卷范围冲突，请先确认归属')
            scope = current['scope'] or '当前项目'
            sid = current['scope_id'] or qa._digest(scope.encode())[:16]
            values = []
            for item in candidates:
                if not item['answer']:
                    raise ValueError('草稿答案为空，请先整理确认')
                if item['research_complete'] and _gaps(template, item):
                    raise ValueError('存在待补或必填缺口，不接受完整完成标记')
                value = {k: copy.deepcopy(v) for k, v in item.items() if k in {
                    'question_id', 'answer', 'research_complete', 'expected_revision', 'attachments',
                    'pending', 'completion_basis', 'completion_review'}}
                value['research_complete'] = item.get('answer_complete', item['research_complete'])
                if item['details']:
                    raise ValueError('新附件内容必须来自用户上传快照，草稿 details 不能生成正式附件')
                values.append(value)
            submission = dict(draft_revision=draft_revision, confirmation_digest=confirmation_digest,
                              question_ids=question_ids, candidates=candidates, answers=values, scope=scope, scope_id=sid,
                              uploads=copy.deepcopy(state.get('uploads', [])),
                              upload_confirmation_digest=state.get('upload_confirmation_digest'),
                              completion_context=state['completion_context'],
                              completion=[item['completion'] for item in candidates],
                              existing_scope_id=current['scope_id'], confirmed_by=confirmed_by, settled=False)
            payload = dict(scope_id=sid, scope=scope, template_revision=state['template_revision'],
                confirmed_by=confirmed_by, answers=qa._validate_answers(root, template, values, verify_attachments=False))
            if submission['uploads']:
                payload.update(uploads=submission['uploads'],
                               upload_confirmation_digest=submission['upload_confirmation_digest'])
            submission['payload_hash'] = qa._digest(qa._json(payload).encode())
            state['submissions'][key] = submission
            qa._write_envelope(path, state)
    result = qa.commit_qa(root, module, scope=submission['scope'], scope_id=submission['existing_scope_id'],
        template_revision=state['template_revision'], answers=submission['answers'], batch_id=batch_id,
        confirmed=True, confirmed_by=submission['confirmed_by'], save_control=save_control,
        expected_completion_context=submission['completion_context'],
        expected_completion=submission['completion'], uploads=submission.get('uploads') or None,
        upload_confirmation_digest=submission.get('upload_confirmation_digest'))
    try:
        with record_lock(path):
            state = _load(root, module, draft_id)
            if _reconcile(root, state, result, {key: {'payload_hash': submission['payload_hash']}}):
                qa._write_envelope(path, state)
    except OSError:
        pass  # 发布结果已由正式收据证明；下次读取草稿补做清理。
    return result
