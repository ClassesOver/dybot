"""仅恢复答案文本差异；选择、确认与不可变版本发布分别执行。"""
from __future__ import annotations

import copy
import uuid

from . import qa_store as qa
from .qa_templates import load_template, MODULE_LABELS


def _drafts(root, module, sid):
    from . import qa_drafts
    directory = qa._path(root, '.dy_superpowers', 'research-drafts', module)
    result = []
    if directory.exists():
        for path in sorted(directory.glob('*.json')):
            if path.is_symlink() or not qa._VERSION.fullmatch(path.stem):
                continue
            state = qa_drafts._load(root, module, path.stem)
            if state['phase'] != 'closed' and state['scope_id'] == sid:
                result.append(state)
    return result


def read_states(root, template, states):
    projected, conflicts = [], []
    for memory, directory, manifest in states:
        rows = manifest.get('answer_conflicts', [])
        if rows:
            drafts = _drafts(root, template['module'], memory['scope_id'])
            for row in rows:
                conflicts.append({**row, 'scope_id': memory['scope_id'],
                    'draft_candidates': [dict(draft_id=d['draft_id'], draft_revision=d['draft_revision'], **a)
                        for d in drafts for a in d['answers'] if a['question_id'] == row['question_id']]})
            memory = {**memory, 'records': []}
        projected.append((memory, directory, manifest))
    return projected, conflicts


def _fingerprint(memory, manifest):
    return qa._digest_json(dict(answer_version=memory['answer_version'], manifest=manifest))


def _file(root, module, recovery_id):
    if not isinstance(recovery_id, str) or not qa._VERSION.fullmatch(recovery_id):
        raise ValueError('恢复标识无效')
    return qa._path(root, '.dy_superpowers', 'research-recovery', module, recovery_id + '.json')


def prepare(workspace, module, *, scope_id, answers):
    root, template = qa._workspace(workspace), load_template(module)
    sid = qa._scope_id(scope_id)
    with qa.publication_lock(root, module):
        memory, directory, manifest = qa._snapshot(root, template, sid, allow_conflicts=True)
        conflicts = manifest.get('answer_conflicts', [])
        if not conflicts:
            raise ValueError('当前版本没有可恢复答案冲突')
        prior = {r['question_id']: r for r in memory['records']}
        required = {'question_id', 'answer', 'research_complete'}
        if not isinstance(answers, list) or any(not isinstance(a, dict) or not required <= set(a) or set(a) - required - {
                'pending', 'completion_basis', 'completion_review'} for a in answers):
            raise ValueError('恢复选择须逐题提供答案和完成情况')
        values = qa._validate_answers(root, template, [
            {**a, 'expected_revision': prior.get(a['question_id'], {}).get('revision')} for a in answers])
        if {a['question_id'] for a in values} != {c['question_id'] for c in conflicts}:
            raise ValueError('必须逐题处理全部冲突，不能遗漏或添加其他问题')
        if any(not a['answer'] for a in values):
            raise ValueError('恢复答案不能为空，请明确填写待确认内容')
        projected = qa._evaluate_candidates(template, qa._merge_candidates(prior, values),
            qa._completion_pages(template, qa._current_uploads((memory, directory, manifest))))
        drafts = _drafts(root, module, sid)
        state = dict(module=module, recovery_id=uuid.uuid4().hex, scope_id=sid, scope=memory['scope'],
                     template_revision=template['revision'], base_version=memory['answer_version'],
                     fingerprint=_fingerprint(memory, manifest), answers=values,
                     completion=[record['completion'] for record in projected.values()])
        questions = {q['question_id']: q for q in template['questions']}
        by_id = {a['question_id']: a for a in values}
        lines = ['【调研答案冲突恢复确认】', '调研模块：' + MODULE_LABELS[module], '']
        for row in conflicts:
            value = by_id[row['question_id']]
            lines.extend(['问题：' + questions[row['question_id']]['question'],
                          '记忆答案：' + (row['memory_answer'] or '无'),
                          '答卷答案：' + (row['workbook_answer'] or '无'),
                          '草稿候选：' + ('；'.join(a['answer'] for d in drafts for a in d['answers']
                              if a['question_id'] == row['question_id']) or '无'),
                          '选定回答：' + value['answer'],
                          '待补内容：' + ('；'.join(projected[row['question_id']]['completion']['gaps']) or '无'),
                          '完成情况：' + ('完整完成' if projected[row['question_id']]['research_complete'] else '部分完成'),
                          '关联清单：保留当前版本已有附件及上传快照', ''])
        lines.append('请选择：确认保存恢复结果；修改内容；暂不处理')
        state['card'] = '\n'.join(lines)
        path = _file(root, module, state['recovery_id'])
        path.parent.mkdir(parents=True, exist_ok=True)
        qa.atomic_write(path, qa._json(qa._envelope(state)))
        return {**state, 'confirmation_digest': qa._digest_json(state), 'can_write_confirmed': False}


def validate_current(root, template, current, state, values):
    if current is None or _fingerprint(current[0], current[2]) != state['fingerprint']:
        raise ValueError('当前版本或冲突内容已变化，请重新生成恢复确认卡片')
    if values != state['answers'] or state['module'] != template['module']:
        raise ValueError('恢复选择与确认内容不一致')
    if not current[2].get('answer_conflicts'):
        raise ValueError('当前版本没有可恢复答案冲突')
    prior = {record['question_id']: record for record in current[0]['records']}
    projected = qa._evaluate_candidates(template, qa._merge_candidates(prior, values),
        qa._completion_pages(template, qa._current_uploads(current)))
    if [record['completion'] for record in projected.values()] != state['completion']:
        raise ValueError('完成判定已变化，请重新生成恢复确认卡片')


def save(workspace, module, *, recovery_id, confirmation_digest, confirmed, confirmed_by):
    if confirmed is not True:
        raise ValueError('恢复发布需要用户明确确认')
    root = qa._workspace(workspace)
    state = qa._open_envelope(_file(root, module, recovery_id))
    if state['module'] != module or qa._digest_json(state) != confirmation_digest:
        raise ValueError('恢复确认摘要不一致，请重新展示确认卡片')
    result = qa.commit_qa(root, module, scope=state['scope'], scope_id=state['scope_id'],
        template_revision=state['template_revision'], answers=copy.deepcopy(state['answers']),
        batch_id='recovery-' + recovery_id, confirmed=True, confirmed_by=confirmed_by, recovery=state)
    # 发布后从磁盘重新核对本次版本；不把暂存校验结果当作回读结果。
    qa._snapshot(root, load_template(module), state['scope_id'], version=result['answer_version'])
    return result
