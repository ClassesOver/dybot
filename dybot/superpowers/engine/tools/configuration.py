"""受限配置写入工具（create/update）。"""
from __future__ import annotations

from pathlib import Path

from ..configuration import CONFIGURATION_SCHEMAS, write_configuration
from ..odoo_jsonrpc import OdooConfigurationError, OdooRPCError
from ..trace import TraceStore
from .runtime import ToolRequestError, append_trace


def _handle_configuration_write(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    operation = 'create' if name == 'dy_odoo_record_create' else 'update'
    try:
        result = write_configuration(workspace, operation, arguments)
    except OdooConfigurationError as exc:
        raise ToolRequestError(-32602, str(exc)) from exc
    except OdooRPCError as exc:
        category_codes = {
            '权限拒绝': 'permission_denied', '认证拒绝': 'authentication_denied',
            '业务校验失败': 'business_validation', '业务操作被拒绝': 'operation_rejected',
            '记录不存在或不可访问': 'record_unavailable', '服务端错误': 'server_error',
            '请求超时': 'timeout', '连接失败': 'connection_failed',
        }
        failure = {'error_type': type(exc).__name__}
        if exc.diagnostic:
            mapped_category = category_codes.get(exc.diagnostic.get('category'))
            if mapped_category is not None:
                failure['category'] = mapped_category
            if exc.diagnostic.get('request_id') is not None:
                failure['request_id'] = exc.diagnostic['request_id']
        append_trace(store, arguments['trace_id'], {
            'event': 'odoo.configuration', 'operation': operation, 'tool': name,
            'status': 'error', 'model': arguments.get('model'),
            'field_count': len(arguments['values']) if isinstance(arguments.get('values'), dict) else 0,
            'span_id': span_id, **failure,
        })
        raise ToolRequestError(-32603, str(exc)) from exc
    event = {'event': 'odoo.configuration', 'operation': operation, 'tool': name,
             'status': result.get('execution_status', 'not_executed'),
             'model': arguments['model'], 'target_id': result.get('record_id'),
             'field_count': len(arguments['values']), 'span_id': span_id}
    append_trace(store, arguments['trace_id'], event)
    return result


TOOLS = {
}
for operation, schema in CONFIGURATION_SCHEMAS.items():
    TOOLS[f'dy_odoo_record_{operation}'] = (
        'Odoo 12 通用 create/update；默认启用，合同 configuration-write/v2。模型和字段按线上元数据校验，不设业务白名单；原生 ORM 及覆盖方法实际运行。支持 x2many 0–6 命令（包含删除及可能级联效果），须提供完整 verification 目标；返回递归差异及真实 ID。company_id 为授权上下文公司，readonly、默认值与业务约束由 ORM 判断。先 dry_run 预览，经用户确认后写入并回读；不校验客户端 confirmation_digest 是否匹配，摘要仅用于展示及内部幂等识别。按答卷配置时 trace_context 须完整携带 module、scope_id、template_revision、question_id、answer_revision、environment；执行时核对当前答卷修订、附件及环境，原生权限、并发和幂等检查仍生效。不授予批次验收通过。',
        schema, _handle_configuration_write)
