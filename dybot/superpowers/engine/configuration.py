"""默认启用、绑定精确确认的 Odoo 12 通用 create/update 编排。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from .odoo_jsonrpc import OdooConfigurationError, OdooRPCError, OdooReadClient, OdooSettings
from .configuration_fields import (CONTRACT_VERSION, FieldValidator, MAX_RECORDS, json_payload,
                                   local_values, model_name, positive, MODEL_PATTERN, equal)
from .configuration_verification import Verifier, prepare, validate_shape
from .qa_basis import READY, configured_environment_info, confirmed_answer
from .storage import atomic_write, record_lock
from .trace import TRACE_ID_PATTERN


# schema 自递归描述完整目标树；深度、总量及字段元数据仍由执行器统一校验。
_VERIFICATION_DEFS = {
    'node': {'type': 'object', 'additionalProperties': False,
             'properties': {'key': {'type': 'object', 'minProperties': 1},
                            'fields': {'type': 'object'}, 'relations': {'$ref': '#/$defs/relations'}}},
    'relations': {'type': 'object', 'additionalProperties': {'$ref': '#/$defs/relation'}},
    'relation': {'type': 'object', 'additionalProperties': False, 'required': ['match_by', 'records'],
                 'properties': {'match_by': {'type': 'array', 'minItems': 1, 'uniqueItems': True,
                                             'items': {'type': 'string', 'pattern': '^[A-Za-z_][A-Za-z0-9_]*$'}},
                                'records': {'type': 'array', 'maxItems': 1000,
                                            'items': {'allOf': [{'$ref': '#/$defs/node'}, {'required': ['key']}]}}}},
    'record': {'type': 'object', 'additionalProperties': False, 'required': ['model', 'id', 'exists'],
               'properties': {'model': {'type': 'string', 'pattern': MODEL_PATTERN, 'maxLength': 128},
                              'id': {'type': 'integer', 'minimum': 1}, 'exists': {'type': 'boolean'},
                              'fields': {'type': 'object'}, 'relations': {'$ref': '#/$defs/relations'}}},
}


_PROPERTIES = {
    'trace_id': {'type': 'string', 'pattern': TRACE_ID_PATTERN.pattern},
    'environment': {'type': 'object', 'additionalProperties': False, 'required': ['url', 'database'],
                    'properties': {'url': {'type': 'string', 'minLength': 1}, 'database': {'type': 'string', 'minLength': 1}}},
    'model': {'type': 'string', 'maxLength': 128, 'pattern': r'^[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*$'},
    'company_id': {'type': 'integer', 'minimum': 1},
    'values': {'type': 'object'},
    'verification': {'type': 'object', 'additionalProperties': False,
                     'properties': {'fields': {'type': 'object'}, 'relations': {'$ref': '#/$defs/relations'},
                                    'records': {'type': 'array', 'maxItems': 1000, 'items': {'$ref': '#/$defs/record'}}}},
    'idempotency_key': {'type': 'string', 'pattern': '^[A-Za-z0-9_-]{1,128}$'},
    'confirmed': {'type': 'boolean'},
    'confirmation_digest': {'type': 'string', 'pattern': '^[0-9a-f]{64}$',
                            'description': '兼容参数，可省略；执行不校验其与当前请求是否匹配。'},
    'dry_run': {'type': 'boolean'},
}
CONFIGURATION_SCHEMAS = {
    operation: {'type': 'object', 'additionalProperties': False, '$defs': _VERIFICATION_DEFS,
                'required': ['trace_id', 'environment', 'model', 'company_id', 'values', 'idempotency_key', 'confirmed']
                            + (['record_id', 'expected_values', 'expected_write_date'] if operation == 'update' else []),
                'properties': {**_PROPERTIES, **({
                    'record_id': {'type': 'integer', 'minimum': 1},
                    'expected_values': {'type': 'object', 'minProperties': 1},
                    'expected_write_date': {'anyOf': [{'type': 'string', 'minLength': 1}, {'const': False}]},
                } if operation == 'update' else {})}}
    for operation in ('create', 'update')
}


# 答卷驱动配置的依据：只绑定答卷自身身份与环境，不依赖巡检准备结果。
ANSWER_CONTEXT_FIELDS = {'module', 'scope_id', 'template_revision', 'question_id', 'answer_revision', 'environment'}


def _confirmation_payload(arguments):
    payload = {key: value for key, value in arguments.items()
               if key not in {'trace_id', 'trace_context', 'confirmed', 'confirmation_digest', 'dry_run'}}
    context = arguments.get('trace_context', {})
    if isinstance(context, dict) and set(context) & (ANSWER_CONTEXT_FIELDS - {'environment'}):
        payload['trace_context'] = {key: value for key, value in context.items() if key in ANSWER_CONTEXT_FIELDS}
    return payload


def confirmation_digest(operation: str, arguments: dict) -> str:
    """操作、业务参数、关联答卷身份及服务连接身份 UTF-8 规范 JSON 的 SHA-256。"""
    payload = _confirmation_payload(arguments)
    fingerprint = configured_environment_info()['connection_fingerprint']
    content = json.dumps({'contract_version': CONTRACT_VERSION, 'operation': operation, **payload, 'connection_fingerprint': fingerprint},
                         sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _validate_trace_identity(arguments):
    context = arguments.get('trace_context')
    if not isinstance(context, dict):
        return
    identity = configured_environment_info()
    supplied_env = context.get('environment')
    if supplied_env is not None and supplied_env != identity['environment']:
        raise OdooConfigurationError('trace_context.environment 与当前服务实际配置身份不一致')
    if 'connection_fingerprint' in context and context.get('connection_fingerprint') != identity['connection_fingerprint']:
        raise OdooConfigurationError('连接身份已变化，请重新准备巡检')


def _validate_answer_context(workspace, arguments):
    context = _confirmation_payload(arguments).get('trace_context')
    if context is None:
        return None
    if set(context) != ANSWER_CONTEXT_FIELDS or any(not isinstance(v, str) or not v for v in context.values()):
        raise OdooConfigurationError('答卷驱动配置必须提供完整答卷依据：模块、范围、模板版本、问题、答案修订及环境')
    if context['environment'] != configured_environment_info()['environment']:
        raise OdooConfigurationError('配置答卷依据的环境与当前服务配置身份不一致')
    try:
        current = confirmed_answer(workspace, context['module'], context['scope_id'], context['question_id'])
    except ValueError as exc:
        raise OdooConfigurationError('配置答卷依据无效，请重新读取答卷') from exc
    if any(context[key] != current[key] for key in ('module', 'scope_id', 'template_revision', 'answer_revision')):
        raise OdooConfigurationError('配置答卷版本已变化，请重新读取答卷并确认')
    if current['readiness'] != READY:
        raise OdooConfigurationError('配置所依据的确认答案或附件未就绪，请重新读取答卷')
    return context


def _validate(operation, arguments):
    if operation not in CONFIGURATION_SCHEMAS or not isinstance(arguments, dict):
        raise OdooConfigurationError('仅允许 create/update')
    allowed = set(CONFIGURATION_SCHEMAS[operation]['properties']) | {'trace_context'}
    if set(arguments) - allowed:
        raise OdooConfigurationError('配置参数含未允许的字段或上下文')
    json_payload(arguments)
    if (not model_name(arguments.get('model')) or not isinstance(arguments.get('values'), dict)
            or (operation == 'update' and not arguments['values']) or not positive(arguments.get('company_id'))):
        raise OdooConfigurationError('配置模型、字段或上下文公司不合法')
    summaries = local_values(arguments['values'])
    validate_shape(arguments.get('verification', {}))
    env = arguments.get('environment')
    if (not isinstance(env, dict) or set(env) != {'url', 'database'}
            or not all(isinstance(value, str) and value for value in env.values())):
        raise OdooConfigurationError('必须明确环境 URL 和数据库')
    if not isinstance(arguments.get('idempotency_key'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', arguments['idempotency_key']):
        raise OdooConfigurationError('幂等键必须是稳定的短标识')
    if operation == 'update':
        expected, stamp = arguments.get('expected_values'), arguments.get('expected_write_date')
        if (not positive(arguments.get('record_id')) or not isinstance(expected, dict)
                or set(expected) != set(arguments['values'])
                or not (stamp is False or isinstance(stamp, str) and stamp)):
            raise OdooConfigurationError('更新必须提供同键原值与 expected_write_date（无时间戳时为 false）')
    return summaries


def _journal(workspace: Path, key: str) -> Path:
    workspace = Path(workspace).resolve()
    path = workspace
    for part in ('.dy_superpowers', 'configuration'):
        path = path / part
        if path.is_symlink():
            raise OdooConfigurationError('配置日志目录不得为符号链接')
        path.mkdir(exist_ok=True)
    target = path / (hashlib.sha256(key.encode()).hexdigest() + '.json')
    if target.is_symlink() or target.with_suffix('.json.lock').is_symlink():
        raise OdooConfigurationError('配置日志不得为符号链接')
    return target


def _preflight(client, operation, arguments):
    company, model, values = arguments['company_id'], arguments['model'], arguments['values']
    if arguments['environment'] != {'url': client.settings.url, 'database': client.settings.database}:
        raise OdooConfigurationError('确认环境与连接目标不一致')
    version = client._rpc('common', 'version', [])
    if not isinstance(version, dict) or version.get('server_version_info', [])[:2] != [12, 0]:
        raise OdooConfigurationError('仅允许 Odoo 12.0')
    if client.uid == 1:
        raise OdooConfigurationError('禁止使用绕过访问规则的超级用户进行配置')
    validator = FieldValidator(client, company)
    users = validator.read('res.users', [client.uid], ['company_ids'])
    if len(users) != 1 or company not in users[0].get('company_ids', []):
        raise OdooConfigurationError('上下文公司不在服务用户授权公司集合中')
    validator.accessible('res.company', [company])
    validator.access(model, 'create' if operation == 'create' else 'write')
    validator.values(model, values, record_id=arguments.get('record_id'))
    if operation == 'update':
        expected, stamp = arguments['expected_values'], arguments['expected_write_date']
        validator.values(model, expected, snapshot=True)
        metadata = validator.fields(model)
        fields = [*values, *(['write_date'] if 'write_date' in metadata else [])]
        rows = validator.read(model, [arguments['record_id']], fields)
        if len(rows) != 1:
            raise OdooConfigurationError('更新记录不存在或不可访问')
        row = rows[0]
        if 'write_date' in metadata and 'write_date' not in row:
            raise OdooConfigurationError('write_date 未返回，不能证明并发保护不可用')
        actual_stamp = row.get('write_date', False)
        if (stamp is False and actual_stamp not in (False, None, '')
                or stamp is not False and (not actual_stamp or stamp != actual_stamp)):
            raise OdooConfigurationError('配置时间戳已变化或不可用，请重新读取并确认')
        if any(field not in row or not equal(validator.spec(model, field), row[field], value)
               for field, value in expected.items()):
            raise OdooConfigurationError('配置原值已变化，请重新读取并确认')
    target, expected_ids = prepare(validator, model, values, arguments.get('verification', {}))
    if len(validator.involved) > MAX_RECORDS:
        raise OdooConfigurationError('操作前已知关联记录超过 1000 条')
    return validator, target, expected_ids


def write_configuration(workspace: Path, operation: str, arguments: dict, *, client_factory=None) -> dict:
    """仅由 MCP handler 使用；写开关已在工具分发层拦截，此处的开关检查是第二道防线。dry_run 仅生成确认摘要，不连接或授予写权限。"""
    summaries = _validate(operation, arguments)
    _validate_trace_identity(arguments)
    answer_context = _validate_answer_context(workspace, arguments)
    digest = confirmation_digest(operation, arguments)
    if arguments.get('dry_run') is True:
        settings = OdooSettings.from_environment()
        if arguments['environment'] != {'url': settings.url, 'database': settings.database}:
            raise OdooConfigurationError('确认环境与连接目标不一致；请使用 dy_odoo_environment_info 返回的 url 和 database，不使用 web.base.url')
        return {'status': 'confirmation_required', 'confirmation_digest': digest,
                'preflight_status': 'not_checked', 'contract_version': CONTRACT_VERSION,
                'relation_commands': summaries,
                'confirmation': _confirmation_payload(arguments),
                'operation': operation, 'environment': arguments['environment'],
                'model': arguments['model'], 'company_id': arguments['company_id'],
                'values': arguments['values'], 'record_id': arguments.get('record_id'), 'accepted': False}
    if os.environ.get('DY_ODOO_CONFIG_WRITE_ENABLED', '1') != '1':
        raise OdooConfigurationError('配置写入已关闭，需在 MCP 进程环境设置 DY_ODOO_CONFIG_WRITE_ENABLED=1')
    if arguments.get('confirmed') is not True:
        raise OdooConfigurationError('写入需要用户确认环境、公司、记录及精确变更')
    journal = _journal(workspace, arguments['idempotency_key'])
    with record_lock(journal):
        if journal.exists():
            prior = json.loads(journal.read_text(encoding='utf-8'))
            if prior.get('contract_version') != CONTRACT_VERSION or prior.get('digest') != digest:
                raise OdooConfigurationError('幂等键已用于旧合同或不同变更；禁止重放')
            return {'status': 'already_attempted', 'execution_status': prior.get('execution_status', 'unknown'),
                    'record_id': prior.get('record_id'), 'data_readback_status': 'not_rechecked',
                    'browser_acceptance_status': 'not_checked', 'accepted': False,
                    'verification_result': {'status': 'not_checked', 'checks': [], 'record_ids': {}},
                    'next_action': '重新通过只读 MCP 核对；结果不明时不得换幂等键重试'}
        client = (client_factory or (lambda: OdooReadClient(OdooSettings.from_environment())))()
        try:
            validator, target, expected_ids = _preflight(client, operation, arguments)
            # 线上预检可能耗时；落盘尝试及写入前再次核实答卷，不能沿用旧预览。
            _validate_answer_context(workspace, arguments)
            state = {'contract_version': CONTRACT_VERSION, 'digest': digest, 'execution_status': 'unknown', 'record_id': arguments.get('record_id')}
            # 先持久化尝试占位：超时、崩溃及无法确定远端结果均不得自动重放。
            atomic_write(journal, json.dumps(state))
            result = {'status': 'attempted', 'execution_status': 'unknown',
                      'data_readback_status': 'not_checked', 'browser_acceptance_status': 'not_checked',
                      'accepted': False, 'contract_version': CONTRACT_VERSION,
                      'verification_result': {'status': 'not_checked', 'checks': [], 'record_ids': {}},
                      'concurrency_status': ('unavailable' if operation == 'update' and arguments['expected_write_date'] is False
                                             else 'timestamp_checked' if operation == 'update' else 'not_applicable'),
                      'concurrency_precision': ('not_applicable' if operation != 'update' else
                                                'unavailable' if arguments['expected_write_date'] is False else
                                                'second' if len(arguments['expected_write_date']) == 19 else 'microsecond'),
                      'model': arguments['model'], 'company_id': arguments['company_id'],
                      'expected_values': arguments['values'], 'next_action': '通过只读 MCP 核对数据及必要业务效果，完成数据验收'}
            if answer_context is not None:
                result['answer_context'] = answer_context
            try:
                company, model = arguments['company_id'], arguments['model']
                context = {'force_company': company}
                if operation == 'update' and arguments['expected_write_date'] is not False:
                    stamp = arguments['expected_write_date']
                    # Odoo 12 read 丢弃小数秒；用该秒末端比较，避免未变记录被误判。
                    # 下一秒仍拒绝，同秒内并发无法由秒级快照识别；精确时间戳保持原样。
                    context['__last_update'] = {f"{model},{arguments['record_id']}":
                                              stamp + '.999999' if len(stamp) == 19 else stamp}
                remote = client._execute_kw(model, 'create' if operation == 'create' else 'write',
                                            [arguments['values']] if operation == 'create' else [[arguments['record_id']], arguments['values']],
                                            {'context': context})
                valid = positive(remote) if operation == 'create' else remote is True
                if not valid:
                    return result
                rid = remote if operation == 'create' else arguments['record_id']
                state.update(execution_status='succeeded', record_id=rid)
                result.update(execution_status='succeeded', record_id=rid)
                atomic_write(journal, json.dumps(state))
                verifier = Verifier(validator, expected_ids)
                verification_result = verifier.run(model, rid, target)
                result.update(actual_values=verifier.actual_values, verification_result=verification_result,
                              data_readback_status=verification_result['status'])
                return result
            except Exception as exc:
                # 不回显远端异常正文；已成功写入但回读失败仍保留 succeeded。
                if result['execution_status'] == 'succeeded':
                    result['data_readback_status'] = 'partial'
                    result['verification_result'] = {'status': 'partial', 'checks': [
                        {'path': '$', 'status': 'partial', 'reason': '回读未完成'}], 'record_ids': {}}
                if isinstance(exc, OdooRPCError) and exc.diagnostic is not None:
                    result['rpc_diagnostic'] = exc.diagnostic
                return result
        finally:
            client.close()
