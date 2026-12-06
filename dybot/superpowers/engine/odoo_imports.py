"""按线上字段生成通用 CSV，逐行复用配置写入及回读，不暴露 load。"""
import csv
import io
import json
import re

from .configuration import write_configuration, _journal, _validate_answer_context
from .odoo_operations import digest
from .configuration_fields import CONTRACT_VERSION, MAX_BYTES, field_name, model_name, scalar
from .odoo_jsonrpc import OdooConfigurationError
from .storage import atomic_write, record_lock


# CSV 只承载普通值及 many2one ID，关系命令一律使用 JSON 写入入口。
CSV_TYPES = {'char', 'text', 'html', 'boolean', 'integer', 'float', 'monetary',
             'selection', 'date', 'datetime', 'binary', 'reference', 'many2one'}


def _metadata(client, model):
    if not model_name(model):
        raise OdooConfigurationError('模型技术名无效')
    metadata = client.fields_get(model)
    if not isinstance(metadata, dict) or any(not isinstance(spec, dict) for spec in metadata.values()):
        raise OdooConfigurationError('线上字段元数据无效')
    return metadata


def _cell(spec, value):
    kind, text = spec.get('type'), value.strip()
    if kind in {'char', 'text', 'html', 'binary', 'reference'}:
        result = value
    elif kind in {'integer', 'many2one'}:
        if kind == 'many2one' and text.lower() == 'false':
            result = False
        elif re.fullmatch(r'[+-]?[0-9]+', text):
            result = int(text)
        else:
            raise ValueError
    elif kind in {'float', 'monetary'}:
        result = float(text)
    elif kind == 'boolean':
        if text.lower() not in {'true', 'false', '1', '0'}:
            raise ValueError
        result = text.lower() in {'true', '1'}
    elif kind == 'selection':
        options = [option[0] for option in spec.get('selection', [])
                   if isinstance(option, (tuple, list)) and len(option) == 2 and str(option[0]) == text]
        if len(options) != 1:
            raise ValueError
        result = options[0]
    else:
        result = text
    scalar(spec, result, 'CSV')
    return result


def preview(client, args):
    metadata = _metadata(client, args['model'])
    errors, rows = [], []
    data = args['csv_data']
    if len(data.encode('utf-8')) > MAX_BYTES:
        raise OdooConfigurationError('CSV 超过 1 MiB 限制')
    # 请求已有字节上限，解除解析器默认 128 KiB 单字段限制。
    csv.field_size_limit(MAX_BYTES)
    try:
        source = list(csv.reader(io.StringIO(data), strict=True))
    except csv.Error:
        return {'valid': False, 'errors': ['CSV 格式无效'], 'rows': [], 'total_rows': 0, 'execution_authorized': False}
    if not source or len(source) < 2 or len(source) > 101:
        raise OdooConfigurationError('CSV 必须包含表头及1至100条明细')
    headers = [h.strip() for h in source[0]]
    if not headers or len(headers) != len(set(headers)) or any(not field_name(name) for name in headers):
        errors.append('表头重复、为空或技术名无效')
    for name in headers:
        if name not in metadata:
            errors.append('线上字段不存在：' + name)
        elif metadata[name].get('type') not in CSV_TYPES:
            errors.append('CSV 无法表达此字段；嵌套关系请使用 JSON 写入：' + name)
    for number, values in enumerate(source[1:], 2):
        if len(values) != len(headers):
            errors.append(f'第{number}行列数不匹配')
            continue
        row = {}
        for name, value in zip(headers, values):
            if value == '' or name not in metadata or metadata[name].get('type') not in CSV_TYPES:
                continue
            try:
                row[name] = _cell(metadata[name], value)
            except (ValueError, OverflowError):
                errors.append(f'第{number}行字段类型或选项无效：{name}')
        rows.append(row)
    missing = [key for key in ('environment', 'idempotency_key') if not args.get(key)]
    return {'valid': not errors, 'errors': errors, 'rows': rows, 'total_rows': len(source) - 1,
            'execution_authorized': False, 'contract_version': CONTRACT_VERSION,
            'confirmation_digest': digest('import', args) if not missing and not errors else None,
            'missing_confirmation_fields': missing,
            'limitations': '仅核对 CSV 格式及线上字段；默认值、必填、唯一性和业务规则由 ORM 判断；不证明业务生效。'}


def template(client, args):
    metadata = _metadata(client, args['model'])
    fields = sorted(name for name, spec in metadata.items()
                    if spec.get('type') in CSV_TYPES and not spec.get('readonly')
                    and (args.get('include_optional', False) or spec.get('required')))
    excluded = [{'field': name, 'type': spec.get('type'), 'reason': 'CSV 无法直接表达；嵌套关系使用 JSON 写入接口'}
                for name, spec in sorted(metadata.items()) if spec.get('type') not in CSV_TYPES]
    output = io.StringIO()
    csv.writer(output, lineterminator='\n').writerow(fields)
    return {'model': args['model'], 'fields': fields, 'csv_header': output.getvalue(), 'excluded_fields': excluded}


def execute(workspace, client_factory, args):
    import os
    _validate_answer_context(workspace, args)
    fingerprint = digest('import', args)
    if args.get('dry_run') is True:
        return {'status': 'confirmation_required', 'confirmation_digest': fingerprint, 'execution_authorized': False}
    if os.environ.get('DY_ODOO_CONFIG_WRITE_ENABLED', '1') != '1':
        raise OdooConfigurationError('配置导入已关闭')
    if args.get('confirmed') is not True:
        raise OdooConfigurationError('必须先预览并确认同一批CSV和环境、公司')
    from .qa_basis import configured_environment_info
    if args['environment'] != configured_environment_info()['environment']:
        raise OdooConfigurationError('导入确认环境不一致')
    journal = _journal(workspace, 'imports-' + args['idempotency_key'])
    with record_lock(journal):
        if journal.exists():
            prior = json.loads(journal.read_text(encoding='utf-8'))
            if prior.get('contract_version') != CONTRACT_VERSION or prior.get('digest') != fingerprint:
                raise OdooConfigurationError('导入幂等键已用于不同批次内容')
            return {'status': 'already_attempted', 'execution_status': prior['execution_status'],
                    'accepted': False, 'next_action': '只读回查，不自动重试或更换幂等键'}
        client = client_factory()
        candidate = preview(client, args)
        if not candidate['valid']:
            raise OdooConfigurationError('导入候选含缺口，先修正并重新确认')
        _validate_answer_context(workspace, args)
        state = {'contract_version': CONTRACT_VERSION, 'digest': fingerprint, 'execution_status': 'unknown'}
        atomic_write(journal, json.dumps(state))
        result = _execute_rows(workspace, client, args, candidate)
        if result['attempted'] == 0:
            # 首行预检即失败时远端未写入任何数据，释放幂等键，允许修正后用同一批次重试。
            journal.unlink(missing_ok=True)
            return result
        if result['attempted'] == result['total_rows'] and all(r.get('execution_status') == 'succeeded' and r.get('data_readback_status') == 'passed' for r in result['results']):
            state['execution_status'] = 'succeeded'
            atomic_write(journal, json.dumps(state))
        return result


def _execute_rows(workspace, client, args, candidate):
    # 逐行独立提交，不冒称整批事务；失败立即停止，已尝试项依靠幂等日志禁止重放。
    results = []
    for index, row in enumerate(candidate['rows']):
        arguments = dict(environment={'url': client.settings.url, 'database': client.settings.database},
            company_id=args['company_id'], model=args['model'], values=row, confirmed=True,
            idempotency_key='import-row-' + digest('row', {'batch': args['idempotency_key'], 'index': index}))
        if 'trace_context' in args:
            arguments['trace_context'] = args['trace_context']
        try:
            result = write_configuration(workspace, 'create', arguments)
        except OdooConfigurationError:
            results.append({'execution_status': 'not_attempted', 'data_readback_status': 'not_checked',
                            'accepted': False, 'reason': '该行未通过配置预检；先只读核对权限、版本、字段及业务约束'})
            break
        except Exception:
            results.append({'execution_status': 'unknown', 'data_readback_status': 'not_checked',
                            'accepted': False, 'reason': '该行结果不明，仅可只读回查，不自动重试'})
            break
        results.append(result)
        if result.get('execution_status') != 'succeeded' or result.get('data_readback_status') != 'passed':
            break
    completed = sum(r.get('execution_status') == 'succeeded' and r.get('data_readback_status') == 'passed' for r in results)
    return {'results': results, 'total_rows': len(candidate['rows']),
            'attempted': sum(r.get('execution_status') != 'not_attempted' for r in results),
            'completed_rows': completed, 'stopped_at_row': len(results) if completed < len(candidate['rows']) else None,
            'accepted': False, 'atomic': False,
            'limitations': '逐行保存，失败不回滚已写行；未知或已尝试项只读回查，不自动重试。'}
