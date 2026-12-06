"""项目问题管理平台的独立只读查询。"""
from __future__ import annotations

from pathlib import Path

from ..odoo_jsonrpc import OdooConfigurationError, OdooRPCError, OdooReadClient, OdooSettings, validate_read_arguments
from ..trace import TRACE_ID_PATTERN, TraceStore
from .runtime import ToolRequestError, append_trace


_OWNER_MODULE_NAMES = {
    'general-ledger': {'总账', '总账管理'},
    'expense': {'费用', '费用报销'},
}


MAX_DOMAIN_REDACT_DEPTH = 16


def _redacted_domain(value, _depth: int = 0):
    if _depth > MAX_DOMAIN_REDACT_DEPTH:
        raise OdooConfigurationError('domain 嵌套层级超限')
    if isinstance(value, list):
        if len(value) == 3 and isinstance(value[0], str) and isinstance(value[1], str):
            return [value[0], value[1], '[REDACTED]']
        return [_redacted_domain(item, _depth + 1) for item in value]
    if isinstance(value, dict):
        return '[REDACTED]'
    return value


def _handle_issue_platform_search_read(name: str, arguments: dict, workspace: Path, store: TraceStore, span_id: str):
    try:
        model, domain, fields, limit, offset, _ = validate_read_arguments({
            'model': arguments['model_name'], 'method': 'search_read', 'args': [arguments.get('domain', [])],
            'kwargs': {'fields': arguments['fields'], 'limit': arguments.get('limit', 100),
                       'offset': arguments.get('offset', 0)},
        })
        if not fields:
            raise OdooConfigurationError('fields 必须至少包含一个字段')
        redacted_domain = _redacted_domain(domain)
        settings = OdooSettings.from_environment('ISSUE_TRACKING')
    except (OdooConfigurationError, KeyError) as exc:
        raise ToolRequestError(-32602, str(exc)) from exc

    metadata = {'operation': 'search_read', 'tool': name, 'model': model,
                'domain': redacted_domain, 'field_count': len(fields),
                'domain_term_count': len(domain), 'limit': limit, 'offset': offset,
                'span_id': span_id}
    append_trace(store, arguments['trace_id'], dict(metadata, event='issue_tracking.query', status='running'))
    client = None
    try:
        client = OdooReadClient(settings)
        result = client.search_read(model, domain, fields, limit, offset)
    except OdooRPCError as exc:
        category = exc.diagnostic['category'] if exc.diagnostic else '错误类别未明确'
        category_codes = {
            '权限拒绝': 'permission_denied', '认证拒绝': 'authentication_denied',
            '业务校验失败': 'business_validation', '业务操作被拒绝': 'operation_rejected',
            '记录不存在或不可访问': 'record_unavailable', '服务端错误': 'server_error',
            '请求超时': 'timeout', '连接失败': 'connection_failed',
        }
        failure = {'error_type': type(exc).__name__}
        mapped_category = category_codes.get(category)
        if mapped_category is not None:
            failure['category'] = mapped_category
        if exc.diagnostic and exc.diagnostic.get('request_id') is not None:
            failure['request_id'] = exc.diagnostic['request_id']
        append_trace(store, arguments['trace_id'], dict(metadata, event='issue_tracking.error', status='error', **failure))
        action = '可有限重试，保持过滤条件不变' if category == '请求超时' else '不盲目重试，请先核查该类错误'
        raise ToolRequestError(-32603, f'项目平台 JSON-RPC 只读查询失败：{category}；{action}') from exc
    finally:
        if client is not None:
            client.close()

    append_trace(store, arguments['trace_id'], dict(metadata, event='issue_tracking.read', status='ok',
                                                    count=len(result), result_count=len(result)))
    return result


def resolve_module_owners(workspace, bot_id, modules, trace_id, store, *, search_read=None):
    """按宿主 bot_id 定位唯一项目，再按模块关系取得负责人显示名。"""
    if not isinstance(bot_id, str) or not bot_id.strip():
        raise ValueError('缺少 FEISHU_CODEX_BOT_ID，无法定位项目负责人')
    if not modules or any(module not in _OWNER_MODULE_NAMES for module in modules):
        raise ValueError('模块负责人查询包含未知模块')

    def query(model, domain, fields, suffix):
        arguments = {'trace_id': trace_id, 'model_name': model,
                     'domain': domain, 'fields': fields, 'limit': 100, 'offset': 0}
        if search_read is not None:
            return search_read(model, domain, fields, suffix)
        return _handle_issue_platform_search_read(
            'issue_platform_search_read', arguments, Path(workspace), store, suffix)

    projects = query('issue.tracking.project', [['bot_ids.bot_id', '=', bot_id]],
                     ['id', 'name', 'line_module_ids'], 'project')
    if len(projects) != 1:
        raise ValueError('bot_id 对应的项目' + ('不存在' if not projects else '不唯一'))
    module_ids = projects[0].get('line_module_ids') or []
    if not isinstance(module_ids, list) or any(type(item) is not int or item <= 0 for item in module_ids):
        raise ValueError('项目模块关系字段 line_module_ids 格式无效')
    if len(module_ids) > 100:
        raise ValueError('项目模块关系超过单次读取上限，无法完整核验负责人')
    lines = (query('issue.tracking.project.module', [['id', 'in', module_ids]],
                   ['id', 'module_id', 'person_in_charge_id'], 'module-lines')
             if module_ids else [])
    owners = {module: [] for module in modules}
    for line in lines:
        module = line.get('module_id')
        person = line.get('person_in_charge_id')
        if not (isinstance(module, list) and len(module) == 2 and isinstance(module[1], str)
                and isinstance(person, list) and len(person) == 2 and isinstance(person[1], str)):
            continue
        for key in modules:
            if module[1].strip() in _OWNER_MODULE_NAMES[key] and person[1].strip():
                if person[1].strip() not in owners[key]:
                    owners[key].append(person[1].strip())
    return {module: '、'.join(names) for module, names in owners.items()}


TOOLS = {
    'issue_platform_search_read': (
        '项目问题管理平台的独立只读入口；按指定模型执行 search_read，支持 model_name、domain、fields 与分页，不写入记录。',
        {'type': 'object', 'additionalProperties': False,
         'required': ['trace_id', 'model_name', 'fields'],
         'properties': {
             'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
             'model_name': {'type': 'string', 'minLength': 1, 'maxLength': 128,
                            'pattern': '^[a-z0-9_.]+$', 'description': 'Odoo 模型名，仅用于只读 search_read。'},
             'domain': {'type': 'array', 'maxItems': 100,
                        'description': 'Odoo domain：条件使用 [字段, 运算符, 值] 数组，逻辑运算符使用 &、|、!；不得把条件序列化为字符串。审计日志隐藏条件值。',
                        'items': {'oneOf': [
                            {'type': 'string', 'enum': ['&', '|', '!']},
                            {'type': 'array', 'minItems': 3, 'maxItems': 3,
                             'prefixItems': [{'type': 'string', 'minLength': 1},
                                             {'type': 'string', 'minLength': 1}, {}],
                             'items': False},
                        ]}},
             'fields': {'type': 'array', 'minItems': 1, 'maxItems': 100,
                        'items': {'type': 'string', 'minLength': 1}},
             'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
             'offset': {'type': 'integer', 'minimum': 0},
         }},
        _handle_issue_platform_search_read,
    ),
}
