"""V2.5 配置项统计及模型正文合同；业务含义不由程序猜测。"""
from collections import Counter, defaultdict
import os
from .qa_templates import MODULE_LABELS, load_template

RESULTS = ('通过', '不通过', '无需配置', '待调研确认')
PRESENCE = ('存在', '空', '未知')
CONFIGURATION_CLASSES = ('已配置—通过', '已配置—不通过', '已配置—待调研', '未配置—通过', '未配置—不通过', '未配置—待调研')
TEXT_FIELDS = ('summary', 'progress', 'research_summary', 'inspection_summary', 'risk_summary', 'research_todo', 'configuration_todo', 'research_todo_action', 'configuration_todo_action')


def ratio(numerator, denominator):
    return f'{numerator}/{denominator}（{numerator / denominator:.1%}）' if denominator else '—'


def _text(value, path, limit=None):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(path + ' 必须提供非空业务正文；请修订后重新保存')
    value = value.strip()
    if limit is not None and len(value) > limit:
        raise ValueError(f'{path} 为{len(value)}字，最多{limit}字；请修订正文，不修改答卷或核验明细')
    return value


def _narrative(report):
    values = report.get('narrative')
    tables = {'research_topics': {'type', 'summary', 'action'}, 'configuration_issues': {'type', 'summary', 'action'}, 'risks': {'theme', 'fact', 'impact', 'action'}}
    expected = set(TEXT_FIELDS) | set(tables)
    if not isinstance(values, dict) or set(values) != expected:
        raise ValueError('report.narrative 必须完整提供 V2.5 正文字段：' + '、'.join(sorted(expected)))
    result = {key: _text(values[key], 'report.narrative.' + key, 200 if key == 'progress' else None) for key in TEXT_FIELDS}
    for field, keys in tables.items():
        rows = values[field]
        path = 'report.narrative.' + field
        if not isinstance(rows, list) or (field == 'research_topics' and not rows):
            raise ValueError(path + ' 必须为主题列表；调研主题不得为空')
        parsed, counts = [], Counter()
        for row in rows:
            if not isinstance(row, dict) or set(row) != keys:
                raise ValueError(path + ' 行字段必须为 ' + '/'.join(sorted(keys)) + '，不接受旧版字段')
            item = {key: _text(value, path + '.' + key) for key, value in row.items()}
            if field != 'risks':
                allowed = ('已明确事项', '关键缺口') if field == 'research_topics' else ('配置差异', '系统未有配置')
                if item['type'] not in allowed:
                    raise ValueError(path + ' 类型只允许 ' + '、'.join(allowed))
                counts[item['type']] += 1
                limit = 6 if field == 'research_topics' else 5
                if counts[item['type']] > limit:
                    raise ValueError(path + f' 每类最多{limit}个业务主题')
            parsed.append(item)
        result[field] = parsed
    return result


def document_narrative(entries, values=None):
    """汇总正文独立保存，不改写模块记录及核验时间。"""
    fields = ('progress', 'research_summary', 'inspection_summary', 'risk_summary', 'priority_actions')
    if values is None:
        values = {key: '；'.join(e[key] for e in entries) for key in fields if key != 'priority_actions'}
        values['priority_actions'] = '；'.join(e['configuration_todo']['action'] for e in entries)
    if not isinstance(values, dict) or set(values) != set(fields):
        raise ValueError('document_narrative 必须提供 progress、research_summary、inspection_summary、risk_summary、priority_actions')
    return {key: _text(values[key], 'document_narrative.' + key, 200 if key == 'progress' else None) for key in fields}


def configuration_requirement(record, answer):
    value = record.get('configuration_requirement')
    path = f"records[{record.get('question_id')}].configuration_requirement"
    if (not isinstance(value, dict) or set(value) != {'required', 'reason', 'source_refs'} or not (value.get('required') is None or type(value.get('required')) is bool)):
        raise ValueError(path + ' 必须为 required（true/false/null）、reason、source_refs')
    _text(value['reason'], path + '.reason')
    refs = value['source_refs']
    if not isinstance(refs, list) or (value['required'] is not None and not refs):
        raise ValueError(path + ' 明确需求必须引用本问题当前正式答案或绑定附件')
    attachments = {(a['reference'], a['sha256']) for a in answer.get('attachments', [])} if answer else set()
    for ref in refs:
        if not isinstance(ref, dict) or not answer:
            raise ValueError(path + ' 需求来源不是当前正式答案')
        if ref.get('kind') == 'answer':
            valid = ref.get('question_id') == record['question_id'] and ref.get('revision') == answer['revision']
        elif ref.get('kind') == 'attachment':
            valid = (all(isinstance(ref.get(key), str) for key in ('reference', 'sha256'))
                     and (ref['reference'], ref['sha256']) in attachments)
        else:
            valid = False
        if not valid:
            raise ValueError(path + ' 需求来源不是本问题当前确认修订或绑定附件')
    return value


def question_outcome(answer, record, presence):
    """按正式记忆和已核实的系统配置要求判定单题。"""
    if not answer:
        return '待调研确认'
    required = record['configuration_requirement']['required']
    checks = [req for req in record['requirements'] if req.get('verification_target') == 'configuration']

    def verified(req):
        return req.get('source_refs') and any(ref.get('kind') == 'odoo' for ref in req.get('evidence_refs', []))

    if (required is True and presence == '空') or any(
            req['result'] in {'不通过', '部分通过'} and verified(req) for req in checks):
        return '不通过'
    if answer.get('research_complete') is not True or answer.get('completion', {}).get('complete', True) is not True:
        return '待调研确认'
    if required is False:
        return '无需配置'
    if required is True and checks and all(req['result'] == '通过' and verified(req) for req in checks):
        return '通过'
    return '待调研确认'


def build_entry(state, report, validation, appendices):
    module = report['basis']['module']
    label = MODULE_LABELS[module]
    template_questions = load_template(module)['questions']
    groups = defaultdict(list)
    for q in template_questions:
        if not isinstance(q.get('check_order'), str) or not q['check_order'].strip():
            raise ValueError(f'{label}：配置项编号 check_order 缺失，不能猜测映射')
        groups[q['check_order']].append(q['question_id'])
    questions = {q['question_id']: q for q in template_questions}
    answers = {a['question_id']: a for a in state['records']}
    records = {r['question_id']: r for r in report['records']}
    if (len(questions) != len(template_questions) or len(records) != len(report['records']) or set(records) != set(questions) or not set(answers) <= set(questions)):
        raise ValueError(f'{label}：配置项与全部问题、答案或核验记录关联不完整')
    narrative = _narrative(report)
    requirements = {qid: configuration_requirement(r, answers.get(qid)) for qid, r in records.items()}
    counts = Counter({key: 0 for key in RESULTS})
    completed = sum(a.get('research_complete') is True for a in answers.values())
    if completed == len(questions) and (len(narrative['research_topics']) != 1 or narrative['research_topics'][0]['type'] != '已明确事项'):
        raise ValueError('report.narrative.research_topics 调研全部完成时只保留一行已明确事项')
    known = appendices.get('verified_configuration', {})
    if not set(known) <= set(questions) or any(v.get('status') not in PRESENCE for v in known.values()):
        raise ValueError(f'{label}：配置存在性证据与当前问题关联不完整')
    classes = Counter({key: 0 for key in CONFIGURATION_CLASSES})
    items, todos, details = [], [], []
    question_results = {}
    for config_id, qids in groups.items():
        observations = [dict(question_id=qid, **known.get(qid, dict(status='未知', reason='尚未取得完整系统查询证据', evidence_refs=[]))) for qid in qids]
        status = '存在' if any(o['status'] == '存在' for o in observations) else '空' if all(o['status'] == '空' for o in observations) else '未知'
        diffs = []
        for qid in qids:
            for req in records[qid].get('requirements', []):
                if (req.get('verification_target') in {'configuration', 'document', 'business'}
                        and req.get('result') in {'不通过', '部分通过'} and req.get('source_refs')
                        and req.get('evidence_refs')):
                    diffs.append(dict(question_id=qid, verification_target=req['verification_target'], text=req['text'], reason=req.get('gap') or req.get('reason') or records[qid]['reason'], source_refs=req['source_refs'], evidence_refs=req['evidence_refs']))
        configuration_diffs = [d for d in diffs if d['verification_target'] == 'configuration'
                               and any(ref.get('kind') == 'odoo' for ref in d['evidence_refs'])]
        complete = all(answers.get(qid, {}).get('research_complete') is True for qid in qids)
        no_configuration_required = all(requirements[qid]['required'] is False for qid in qids)
        results = {}
        unknown_reason = '；'.join(dict.fromkeys(o['reason'] for o in observations if o['status'] == '未知'))
        for observation in observations:
            qid = observation['question_id']
            record = records[qid]
            declared = record['result']
            if declared not in RESULTS:
                raise ValueError(f'{label}：{qid} 题级检查结果只接受通过、不通过、无需配置、待调研确认')
            result = question_outcome(answers.get(qid), record, observation['status'])
            if result != declared:
                raise ValueError(f'{label}：{qid} 检查结果与正式记忆及本轮配置证据不一致，应为{result}')
            results[qid] = result
            counts[result] += 1
            if observation['status'] == '空' and requirements[qid]['required'] is True and not any(
                    d['question_id'] == qid for d in configuration_diffs):
                difference = dict(question_id=qid, verification_target='configuration', text=requirements[qid]['reason'],
                                  reason='正式记忆要求配置，本轮已核实未配置', source_refs=requirements[qid]['source_refs'],
                                  evidence_refs=observation['evidence_refs'])
                configuration_diffs.append(difference)
                diffs.append(difference)
        if status == '未知':
            category = '未配置—待调研'
        else:
            prefix = '已配置' if status == '存在' else '未配置'
            if '不通过' in results.values():
                suffix = '不通过'
            elif '待调研确认' in results.values():
                suffix = '待调研'
            else:
                suffix = '通过'
            category = f'{prefix}—{suffix}'
        for qid, result in results.items():
            question_results[qid] = dict(question=questions[qid]['question'], result=result, reason=records[qid]['reason'],
                                         category=category, presence=status, presence_reason=unknown_reason if status == '未知' else '')
        item = dict(module=module, config_id=config_id, question_ids=qids, presence=status, category=category, evidence=observations, requirements={qid: requirements[qid] for qid in qids}, differences=diffs, unverified_requirements=[dict(question_id=qid, **req) for qid in qids for req in records[qid].get('requirements', []) if req.get('result') not in {'通过','不通过','不适用'}], unverified_questions=[qid for qid in qids if results[qid] == '待调研确认'])
        items.append(item)
        classes[category] += 1
        if configuration_diffs or (not complete and not no_configuration_required):
            todos.append(dict(module=module, config_id=config_id, question_ids=qids, action='确认需求后决定配置' if any(requirements[qid]['required'] is None for qid in qids) else '按确认要求配置或整改并复核'))
        details.extend(dict(module=module, config_id=config_id, **d) for d in configuration_diffs)
    total = len(groups)
    proven_differences = sum(bool(item['differences']) for item in items)
    finished = classes['已配置—通过'] + classes['未配置—通过']
    covered = finished + classes['已配置—不通过'] + classes['未配置—不通过']
    if sum(classes.values()) != total:
        raise ValueError(f'{label}：六类数量之和不等于配置项总数')
    research_gaps = [dict(question_id=qid, theme=q['config_item'], answer=answers.get(qid, {}).get('answer'), pending=list(answers.get(qid, {}).get('pending') or [])) for qid,q in questions.items() if answers.get(qid, {}).get('research_complete') is not True]
    stats = dict(research=[len(questions), completed, len(answers)-completed, len(questions)-len(answers), ratio(completed,len(questions))], confirmed_rate=ratio(len(answers),len(questions)), configuration_total=total, configuration_counts=dict(classes), covered=covered, completed=finished, coverage_rate=ratio(covered,total), completion_rate=ratio(finished,total), counts=dict(counts), configuration_row=[total, *[classes[key] for key in CONFIGURATION_CLASSES], ratio(finished,total)])
    stats['proven_difference_count'] = proven_differences
    entry = dict(module=module,label=label,scope=state['scope'],environment=report['basis']['environment'],report_environment=os.environ.get('APP_URL','').strip(),database=os.environ.get('DB_NAME','').strip(), version=state.get('version_label') or 'V000（未确认）',answer_version=state['answer_version'],template_revision=state['template_revision'], answer_filename=appendices['research_workbook'],configuration_filename=appendices['configuration_workbook'], overall='存在已证实差异' if any(item['differences'] for item in items) else '本期配置项已完成' if finished==total and total else '仍有未完成范围', statistics=stats,configuration_groups=items,configuration_items=details,research_gaps=research_gaps, research_todo=dict(count=len(research_gaps),unit='题',summary=narrative['research_todo'],action=narrative['research_todo_action']), configuration_todo=dict(count=len(todos),unit='项',items=todos,summary=narrative['configuration_todo'],action=narrative['configuration_todo_action']), question_results=question_results)
    entry.update({key:value for key,value in narrative.items() if key not in {'research_todo','configuration_todo'}})
    return entry


def preflight_content(state, report, verified_configuration=None, *, include_entry=False):
    try:
        entry = build_entry(state,report,{},dict(research_workbook='',configuration_workbook='', verified_configuration=verified_configuration or {}))
    except (ValueError, KeyError, TypeError) as exc:
        return dict(valid=False,errors=[dict(path='report.narrative' if str(exc).startswith('report.narrative') else 'report.content',message=str(exc))],preview=None)
    fields = ('research_todo', 'configuration_todo', 'statistics', 'question_results', 'configuration_groups')
    result = dict(valid=True, errors=[], preview={key: entry[key] for key in fields},
                  limitations='附录备注、转换和正式发布另行校验。')
    if include_entry:
        result['entry'] = entry
    return result


def total_statistics(entries):
    if len({e['module'] for e in entries}) != len(entries):
        raise ValueError('汇总模块重复，不能重复计算配置项')
    classes = Counter({key:0 for key in CONFIGURATION_CLASSES})
    research = [0,0,0,0]
    total=covered=completed=proven_differences=0
    for entry in entries:
        s=entry['statistics']
        difference_count = sum(bool(item['differences']) for item in entry['configuration_groups'])
        if (set(s['configuration_counts']) != set(CONFIGURATION_CLASSES)
                or any(type(n) is not int or n < 0 for n in [*s['configuration_counts'].values(), s['covered'], s['completed']])
                or not s['completed'] <= s['covered'] <= s['configuration_total']
                or s['completed'] != s['configuration_counts']['已配置—通过'] + s['configuration_counts']['未配置—通过']
                or sum(s['configuration_counts'].values()) != s['configuration_total']
                or s['covered'] != s['completed'] + s['configuration_counts']['已配置—不通过'] + s['configuration_counts']['未配置—不通过']
                or set(s['counts']) != set(RESULTS)
                or any(type(n) is not int or n < 0 for n in s['counts'].values())
                or s['configuration_row'] != [s['configuration_total'], *[s['configuration_counts'][key] for key in CONFIGURATION_CLASSES], ratio(s['completed'], s['configuration_total'])]
                or s['completion_rate'] != ratio(s['completed'], s['configuration_total'])
                or s['coverage_rate'] != ratio(s['covered'], s['configuration_total'])
                or sum(s['counts'].values()) != s['research'][0]
                or type(s.get('proven_difference_count')) is not int or s['proven_difference_count'] != difference_count):
            raise ValueError(entry['label']+'：配置项或题级统计勾稽失败')
        classes.update(s['configuration_counts'])
        for i in range(4): research[i]+=s['research'][i]
        total+=s['configuration_total'];covered+=s['covered'];completed+=s['completed']
        proven_differences += difference_count
    return dict(research=[*research,ratio(research[1],research[0])],configuration_total=total, configuration_counts=dict(classes),proven_difference_count=proven_differences,covered=covered,completed=completed, coverage_rate=ratio(covered,total),completion_rate=ratio(completed,total), configuration_row=[total,*[classes[key] for key in CONFIGURATION_CLASSES],ratio(completed,total)], overview=['合计',ratio(research[1]+research[2],research[0]),ratio(covered,total),ratio(completed,total)])
