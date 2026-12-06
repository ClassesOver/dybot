"""巡检工具：准备、校验、保存、读取与 PDF 导出。"""
from __future__ import annotations

import json
from pathlib import Path

from ..inspection import validate_inspection
from ..inspection_prepare import prepare_inspection
from ..qa_basis import configured_environment_info
from ..qa_templates import template_modules
from ..reports import export_report_pdf, read_report, save_delivery
from ..trace import TRACE_CODE_PATTERN, TRACE_ID_PATTERN, TraceStore
from .runtime import ToolRequestError, append_trace, invalid_arguments


def _handle_inspection_prepare(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments(ValueError, KeyError):
        environment = arguments.get('environment') or configured_environment_info()['environment']
        if environment is None:
            raise ValueError('配置未提供可确定的安全环境标识，请先核对 dy_odoo_environment_info 后明确 environment')
        result = prepare_inspection(workspace, arguments['module'], arguments.get('scope_id'),
                                    environment, scope=arguments.get('scope'), checks=arguments.get('checks'),
                                    previous_records=arguments.get('previous_records'))
    event = {'event': 'inspection.prepare', 'operation': 'prepare', 'tool': name, 'status': 'ok',
             'module': arguments['module'], 'scope_id': arguments.get('scope_id'),
             'trace_context': result['basis'],
             'expected_count': result['preparation']['total'],
             'count': result['preparation']['research_ready'],
             'result_count': result['preparation']['blocked'], 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    result['preparation_ref'] = dict(trace_id=arguments['trace_id'], span_id=span_id)
    return result


def _handle_inspection_validate(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    result = validate_inspection(workspace, arguments.get('report'))
    expected = arguments.get('report', {}).get('expected_checks', []) if isinstance(arguments.get('report'), dict) else []
    event = {'event': 'inspection.validate', 'operation': 'validate', 'tool': name, 'status': 'ok',
             'result': result['gate'], 'valid': result['valid'], 'error_count': len(result['errors']),
             'expected_count': len(expected) if isinstance(expected, list) else 0, 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return result


def _handle_inspection_report_save(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    with invalid_arguments():
        if ('report' in arguments) == ('reports' in arguments):
            raise ValueError('必须且只能提供 report 或 reports')
        items = arguments.get('reports') if 'reports' in arguments else [arguments['report']]
        if arguments.get('confirmed') is False:
            raise ToolRequestError(-32602, '已明确不保存巡检报告')
        result = save_delivery(workspace, items, project_name=arguments.get('project_name'), document_narrative=arguments.get('document_narrative'), trace_id=arguments['trace_id'], store=store)
    event = {'event': 'inspection.report.save', 'operation': 'save', 'tool': name, 'status': 'ok',
             'module': result['module'], 'report_id': result['report_id'], 'result': result['gate'],
             'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return result


def _handle_inspection_report_read(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    module = arguments.get('module')
    report_id = arguments.get('report_id')
    if (not isinstance(module, str) or not module.strip()
            or not isinstance(report_id, str) or not report_id.strip()):
        raise ToolRequestError(-32602, 'module 和 report_id 必须是非空文本')
    with invalid_arguments():
        content = read_report(workspace, module, report_id)
    event = {'event': 'inspection.report.read', 'operation': 'read', 'tool': name, 'status': 'ok',
             'module': module, 'report_id': report_id,
             'content_bytes': len(content.encode('utf-8')), 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return content


def _handle_inspection_report_export_pdf(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    module = arguments.get('module')
    report_id = arguments.get('report_id')
    if (not isinstance(module, str) or not module.strip()
            or not isinstance(report_id, str) or not report_id.strip()):
        raise ToolRequestError(-32602, 'module 和 report_id 必须是非空文本')
    with invalid_arguments():
        pdf_path, created = export_report_pdf(workspace, module, report_id)
    event = {'event': 'inspection.report.export_pdf', 'operation': 'export', 'tool': name,
             'status': 'ok', 'module': module, 'report_id': report_id,
             'result': '已生成' if created else '已存在', 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return {'exported': True, 'module': module, 'report_id': report_id, 'created': created,
            'pdf_path': str(pdf_path.relative_to(workspace))}


TOOLS = {
    'dy_inspection_prepare': (
        '只读准备同范围模板巡检：返回当前basis、问题投影全量、答案与附件要求及依据缺口。attachment_guidance列出当前全部附件及列指引；collection_required=true的页须提交采集状态，false的材料登记页无需系统采集。巡检期间禁止发起问答或转入调研；缺口写入报告，独立检查继续。准备就绪不等于验收通过，不执行Odoo查询，不保存或沿用旧结果。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'module'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'enum': list(template_modules())},
                        'scope_id': {'type': ['string', 'null'], 'pattern': '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'}, 'scope': {'type': 'string', 'minLength': 1, 'maxLength': 500},
                        'environment': {'type': 'string', 'maxLength': 128, 'pattern': TRACE_CODE_PATTERN.pattern,
                                        'description': '可省略，使用dy_odoo_environment_info的安全配置身份；显式值须与证据trace_context一致，不能猜dev/prod。'},
                        'checks': {'type': 'array', 'minItems': 1, 'items': {'type': 'object', 'required': ['question_id'], 'properties': {'question_id': {'type': 'string'}}}},
                        'previous_records': {'type': 'array', 'maxItems': 1000, 'items': {'type': 'object'}}}},
        _handle_inspection_prepare,
    ),
    'dy_inspection_validate': (
        '校验当前模板覆盖、QA版本、附件及真实证据。valid/gate、正文report_preflight与取证evidence_preflight分开返回；取证预检复用保存时的证据和映射核验，返回pages逐页状态、stage失败阶段、next_action修复动作、warnings、exportable_row_count、scope_verified及unmapped_columns；ready仅为技术预检通过，ready_with_gaps表示可导出但有明确范围或列缺口；row_count为已核验主查询行数，无名单为null，exportable_row_count为可形成业务数据行的数量；scope_verified=false的数据不证明目标存在或无配置。configuration_delivery_candidate=false时按stage和next_action补查对应业务页，再预检，不增加浏览器、PDF或视觉验收；正文预检不通过时先修改报告摘要再保存。附录B备注须提炼具体事实、差异与未决边界，65字仅作简洁建议，超过时不截断、不阻断保存。report.narrative须完整提供V2.5正文，progress最多200字；题级检查结果只接受通过、不通过、无需配置、待调研确认。每题须有configuration_requirement显式需求及当前来源，不改答卷、题级原因或证据。整题未完整时，已确认的独立要求可用basis_reason说明预期、范围及无关缺口后核验；整题通过仍需完整依据。配置符合性结论须引用同一comparison及当前读取追踪；配置不适用可用applicability_reason说明确认范围并引用无comparison的本轮真实观察，不伪造配置预期。不证明自由文本理解完整，不授予写入授权。',
        {'type': 'object',
         'required': ['trace_id', 'report'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern}, 'report': {'type': 'object'}}},
        _handle_inspection_validate,
    ),
    'dy_inspection_report_save': (
        '逐模块校验并原子保存V2.5八表Word、同名PDF和A/B附录。narrative须完整提供正文摘要、research_topics(type/summary/action，已明确事项或关键缺口)、configuration_issues(type/summary/action，配置差异或系统未有配置)与risks。progress最多200字，旧正文输入直接拒绝。document_narrative可提供汇总progress/research_summary/inspection_summary/risk_summary/priority_actions，不修改模块记录。每题configuration_requirement显式required true/false/null及reason/source_refs。按check_order归一配置项，调研待办计题、配置待办计项。报告包含prepare返回的preparation_ref；已有登记范围未回答题可做绑定本轮准备的存在性取证。project_name默认FEISHU_CODEX_BOT_NAME；report与reports二选一。所有模块及汇总无需另行确认保存，confirmed=false不保存。配置附件及存在性证据须保留真实返回行、trace与完整分页，不以complete声明代替。题级result仅接受通过、不通过、无需配置、待调研确认。按配置要求及本轮证据填写records的result/reason与configuration_attachments；真实完整主查询用collected/empty，业务适用性未确认可用query_review.scope_status=unresolved，保留范围说明、实际domain与证据；已有scope_unresolved带完整有效查询也核验导出，无证据仍为空页。主记录有效时独立关联缺失、字段或枚举映射失败只留空对应列，全无可用映射明确披露无法形成业务数据行；预检、保存及重导共用逐页逐列结果；保存返回按模块组织的evidence_preflight列表（module/label及预检结果），仅从delivery_candidate_paths选取文件复核并发送。受阻模块的附录B保存在原路径供补采核对。员工角色仍按正式名单，身份、摘要、权限及分页校验不放宽；无公司字段不虚构公司过滤。业务要求未确认不阻止读取系统现状，适用性待核实数据不作为目标存在性依据，按模块和配置项编号归入六类统计。',
        {'type': 'object',
         'required': ['trace_id'], 'oneOf': [{'required': ['report'], 'not': {'required': ['reports']}}, {'required': ['reports'], 'not': {'required': ['report']}}],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'document_narrative': {'type': 'object', 'additionalProperties': False, 'required': ['progress', 'research_summary', 'inspection_summary', 'risk_summary', 'priority_actions'], 'properties': {key: {'type': 'string', 'minLength': 1, **({'maxLength': 200} if key == 'progress' else {})} for key in ('progress', 'research_summary', 'inspection_summary', 'risk_summary', 'priority_actions')}},
                        'project_name': {'type': 'string', 'minLength': 1, 'maxLength': 100, 'description': '可省略，默认取宿主环境变量FEISHU_CODEX_BOT_NAME；显式传入时覆盖默认值。'}, 'report': {'type': 'object'}, 'reports': {'type': 'array', 'minItems': 1, 'maxItems': 2, 'items': {'type': 'object'}}, 'confirmed': {'type': 'boolean', 'description': '兼容旧调用，可省略；显式false表示不保存。'}}},
        _handle_inspection_report_save,
    ),
    'dy_inspection_report_read': (
        '按模块和报告编号读取当前工作区已保存的巡检报告。',
        {'type': 'object',
         'required': ['trace_id', 'module', 'report_id'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'pattern': '^[a-z0-9][a-z0-9_-]{0,63}$'},
                        'report_id': {'type': 'string', 'minLength': 1, 'maxLength': 250}}},
        _handle_inspection_report_read,
    ),
    'dy_inspection_report_export_pdf': (
        '从已保存的 Word 副本重导出业务 PDF；数据按当前矩阵重新校验，已有 PDF 不覆盖。',
        {'type': 'object',
         'required': ['trace_id', 'module', 'report_id'],
         'properties': {'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
                        'module': {'type': 'string', 'pattern': '^[a-z0-9][a-z0-9_-]{0,63}$'},
                        'report_id': {'type': 'string', 'minLength': 1, 'maxLength': 250}}},
        _handle_inspection_report_export_pdf,
    ),
}
