"""新版 QA 回归共用夹具：只写入测试临时目录。"""
import hashlib
import uuid
from datetime import datetime, timezone

from dybot.superpowers.engine.qa_store import commit_qa, read_qa
from dybot.superpowers.engine.qa_templates import load_template


def save_answers(root, module='expense', count=1, *, scope='甲院/一期', complete=True, answer='本期按确认清单配置'):
    root.mkdir(parents=True, exist_ok=True)
    template = load_template(module)
    state = read_qa(root, module)
    existing = next((s for s in state['scopes'] if s['scope'] == scope), None)
    state = read_qa(root, module, existing['scope_id']) if existing else state
    prior = {r['question_id']: r for r in state['records']} if existing else {}
    material = root / 'evidence.txt'
    material.write_text('经确认的脱敏核验材料', encoding='utf-8')
    bound = [dict(reference='evidence.txt', sha256=hashlib.sha256(material.read_bytes()).hexdigest(), requirements=['应用安装符合清单'])]
    return commit_qa(root, module, scope=scope, scope_id=existing['scope_id'] if existing else None,
        template_revision=template['revision'], batch_id='regression-' + uuid.uuid4().hex.translate(
            str.maketrans('0123456789', 'ghijklmnop')), confirmed=True, confirmed_by='测试',
        answers=[dict(question_id=q['question_id'], answer=answer, research_complete=complete,
            expected_revision=prior.get(q['question_id'], {}).get('revision'), attachments=bound) for q in template['questions'][:count]])


def make_report(root, module='expense', *, state=None, environment='UAT'):
    state = state or save_answers(root, module)
    basis = {k: state[k] for k in ('module', 'scope_id', 'template_revision', 'answer_version')}
    basis['environment'] = environment
    from dybot.superpowers.engine.qa_basis import configured_environment_info
    basis['connection_fingerprint'] = configured_environment_info()['connection_fingerprint']
    material = root / 'independent-verification.txt'
    material.write_text('独立核验系统现状的材料', encoding='utf-8')
    answers = {r['question_id']: r for r in state['records']}
    records = []
    for q in state['questions']:
        a = answers.get(q['question_id'])
        refs = [dict(kind='document', reference=material.name, sha256=hashlib.sha256(material.read_bytes()).hexdigest(),
                     observed_at=datetime.now(timezone.utc).isoformat())] if a else []
        requirements = [dict(requirement_id=f'{q["question_id"]}-{n}', text=text,
            source_refs=[dict(kind='answer', question_id=q['question_id'], revision=a['revision']),
                         dict(kind='attachment', reference=b['reference'], sha256=b['sha256'])],
            verification_target='document', result='通过' if a['research_complete'] else '待确认', evidence_refs=refs if a['research_complete'] else [])
            for b in a['attachments'] for n, text in enumerate(b['requirements'])] if a else []
        records.append(dict(question_id=q['question_id'], answer_revision=a['revision'] if a else None,
            result='待调研确认',
            reason='按本期材料核对' if a else '尚无确认答案', verification_method='材料核对',
            configuration_requirement=dict(required=None, reason='测试尚未明确是否需要配置', source_refs=[]),
            verified_at=datetime.now(timezone.utc).isoformat(), requirements=requirements, evidence_refs=refs if a and a['research_complete'] else []))
    from test_report_summary_v25 import narrative
    content = narrative()
    if len(answers) == len(state['questions']) and all(a['research_complete'] for a in answers.values()):
        content['research_topics'] = [dict(type='已明确事项', summary='当前范围应用要求已明确', action='按确认清单核验配置')]
    attachments = [dict(sheet=page['name'], collection_status='incomplete',
                        collection_reason='尚未取得并核实完整系统配置')
                   for page in load_template(module)['attachments']]
    if any(a.get('attachments') for a in state['records']):
        from dybot.superpowers.engine.qa_workbook import MATERIALS_SHEET
        attachments.append(dict(sheet=MATERIALS_SHEET, collection_status='incomplete',
                                collection_reason='尚未取得并核实完整系统配置'))
    return dict(narrative=content, basis=basis, expected_checks=[dict(question_id=q['question_id']) for q in state['questions']],
                records=records, configuration_attachments=attachments)

def prepared_report(root, module='expense', **kwargs):
    """交付事务测试使用带完整只读取证的合成配置，不放宽生产门禁。"""
    from datetime import datetime, timezone
    from dybot.superpowers.engine import qa_store, qa_workbook, report_appendices
    from dybot.superpowers.engine.qa_templates import load_template
    from dybot.superpowers.engine.trace import TraceStore
    report = make_report(root, module, **kwargs)
    state = qa_store.read_inspection_qa(root, module, report['basis']['scope_id'])
    records = {r['question_id']: r for r in report['records']}
    trace = 'delivery-' + module + '-' + uuid.uuid4().hex
    store = TraceStore(root)
    store.append(trace, dict(event='inspection.prepare', tool='dy_inspection_prepare', status='ok',
        span_id='prepare', trace_context=report['basis']))
    store.append(trace, dict(event='tool.end', tool='dy_inspection_prepare', status='ok', span_id='prepare'))
    report['preparation_ref'] = dict(trace_id=trace, span_id='prepare')
    book = qa_workbook._load(state['path'])
    pages = report_appendices._business_pages(book, load_template(module))
    book.close()
    def query(qid, span):
        rows = [{'id': 1, 'name': '当前范围配置'}]
        context = dict(report['basis'], question_id=qid, answer_revision=records[qid]['answer_revision'])
        store.append(trace, dict(event='odoo.read', tool='dy_odoo_record_search_read', status='ok',
            operation='search_read', model='x.configuration', span_id=span, trace_context=context,
            domain=[], limit=100, offset=0, active_test=True, result_count=1,
            rows_sha256=report_appendices.rows_digest(rows)))
        store.append(trace, dict(event='tool.end', tool='dy_odoo_record_search_read', status='ok', span_id=span))
        ref = dict(trace_id=trace, span_id=span, model='x.configuration')
        return [dict(rows=rows, evidence_ref=ref)], dict(scope_status='verified', access_status='verified',
            scope_reason='合成测试配置归属本范围', access_reason='合成测试无权限过滤', model_reason='测试菜单持久模型',
            relations_reason='测试模型无子表', domain=[], evidence_refs=[ref],
            scope_source_refs=[dict(kind='scope', scope_id=state['scope_id'], scope=state['scope'])])
    for i, entry in enumerate(report['configuration_attachments']):
        page = pages[entry['sheet']]
        if not page['question_ids']:
            continue
        if page['business_kind'] in {'employee','role'}:
            entry.update(collection_status='no_list', collection_reason='当前正式依据无名单',
                         selection=dict(items=[], source_refs=[ref for answer in state['records'] if answer['question_id'] in page['question_ids'] for ref in ([dict(kind='answer', question_id=answer['question_id'], revision=answer['revision'], quote=answer['answer'])] + [dict(kind='attachment', question_id=answer['question_id'], reference=a['reference'], sha256=a['sha256']) for a in answer.get('attachments', [])])]))
            continue
        parts, review = query(page['question_ids'][0], 'page-' + str(i))
        entry.update(collection_status='collected', collection_reason='目标范围完整查询',
            question_ids=page['question_ids'], mapping_confirmed=True,
            field_mapping={column['key']: 'name' for column in page['columns']}, pages=parts, query_review=review)
    report['configuration_evidence'] = []
    for i, qid in enumerate(records):
        parts, review = query(qid, 'presence-' + str(i))
        report['configuration_evidence'].append(dict(question_id=qid, pages=parts, query_review=review))
    for record in records.values():
        record['verified_at'] = datetime.now(timezone.utc).isoformat()
    return report
