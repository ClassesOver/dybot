"""按模板问题列出确认 QA、附件要求及本轮缺口。"""
from pathlib import Path
from .qa_basis import READY, answer_items, attachment_detail_basis, configured_environment_info
from .qa_store import read_inspection_qa
from .trace import TRACE_CODE_PATTERN
from . import qa_workbook
from .qa_templates import load_template


def _attachment_guidance(module, state):
    """原样提供模板指引供模型选字段，不从表头猜测展示语义。"""
    from .report_appendices import _business_pages
    source = qa_workbook._source_workbook(module)
    book = qa_workbook._load(state['path']) if state.get('path') else source
    try:
        result = []
        for name, page in _business_pages(book, load_template(module)).items():
            # 指引沿用原模板；当前正式答卷额外绑定的附件保留真实列定义。
            instructions = ([row for row in source[name].iter_rows(min_row=page['header_row'] + 1)
                             if row and row[0].value == '填写指引'] if name in source else [])
            result.append(dict(sheet=name, business_kind=page['business_kind'],
                collection_required=page['business_kind'] != 'material',
                question_ids=page['question_ids'], columns=[dict(column, instructions=[
                row[column['column'] - 1].value for row in instructions
                if 0 <= column['column'] - 1 < len(row) and row[column['column'] - 1].value is not None])
                for column in page['columns']]))
        return result
    finally:
        if book is not source:
            book.close()
        source.close()


def prepare_inspection(workspace: Path, module: str, scope_id: str, environment: str, *,
                       checks=None, previous_records=None, scope=None) -> dict:
    if not isinstance(environment, str) or len(environment) > 128 or not TRACE_CODE_PATTERN.fullmatch(environment):
        raise ValueError('environment 必须是稳定环境标识')
    configured = configured_environment_info()['environment']
    if configured is not None and environment != configured:
        raise ValueError('environment 与当前服务实际配置身份不一致')
    if scope_id is None and (not isinstance(scope, str) or not scope.strip()):
        raise ValueError('无正式答卷时必须明确业务范围scope')
    if scope_id is not None and (not isinstance(scope_id, str) or not scope_id.strip()):
        raise ValueError('必须明确scope_id')
    state = read_inspection_qa(workspace, module, scope_id, scope=scope if scope_id is None else None)
    questions = state['questions']
    if checks is not None:
        if not isinstance(checks, list) or not checks or any(not isinstance(q, dict) or q.get('question_id') not in {x['question_id'] for x in questions} for q in checks):
            raise ValueError('checks 只能使用当前模板 question_id；完整报告仍须覆盖全部问题')
        if len({q['question_id'] for q in checks}) != len(checks):
            raise ValueError('checks 不可重复')
    basis = {k: state[k] for k in ('module', 'scope_id', 'template_revision', 'answer_version')}
    basis['environment'] = environment
    basis['connection_fingerprint'] = configured_environment_info()['connection_fingerprint']
    if previous_records is not None and not isinstance(previous_records, list):
        raise ValueError('previous_records 必须是列表')
    items = []
    for q, a, readiness in answer_items(state):
        details = attachment_detail_basis(a['attachments'] if a else [])
        items.append({**q, 'answer_revision': a['revision'] if a else None,
            'answer': a['answer'] if a else None, 'confirmed_at': a['confirmed_at'] if a else None,
            'attachments': a['attachments'] if a else [], 'readiness': readiness,
            'pending': list(a.get('pending') or []) if a else [],
            'detail_checks': details['checks'], 'detail_exclusions': details['exclusions'],
            'blocking_reason': '' if readiness == READY else '当前确认答案或附件依据不足，记录缺口并继续独立检查',
            'recheck_required': True, 'recheck_reasons': ['live_verification_required'], 'evidence_reusable': False})
    ready = sum(i['readiness'] == READY for i in items)
    blocked = sum(i['readiness'] in {'missing', 'attachment_changed'} for i in items)
    return {'module': module, 'scope': state['scope'], 'scope_id': scope_id, 'environment': environment, 'basis': basis, 'items': items,
        'attachment_guidance': _attachment_guidance(module, state),
        'expected_checks': [{'question_id': q['question_id']} for q in questions],
        'research_storage': {k: state[k] for k in ('answered', 'total', 'percentage', 'confirmed_count', 'partial_count')},
        'preparation': {'total': len(items), 'research_ready': ready, 'blocked': blocked},
        'verification': {'performed': False}, 'execution_authorized': False,
        'limitations': '完整确认仅提供巡检依据，仍须逐项提取要求和采集本轮真实证据。readiness不是停止整题查询的指令；pending保留具体缺口，已明确且无冲突的独立要求继续取证，明确结论仍须满足校验合同。核验目标限于原题和确认要求，不额外加入启用或业务效果条件。历史结果不自动复用。巡检期间禁止发起问答或转入调研；缺口及证据边界写入报告，独立检查继续。'}
