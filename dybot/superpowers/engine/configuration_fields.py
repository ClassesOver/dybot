"""配置写入的结构、真实字段及关系命令校验；不推测 ORM 的默认值或业务规则。"""
from __future__ import annotations

import base64
import binascii
import json
import math
import re
from datetime import datetime

from .odoo_jsonrpc import OdooConfigurationError

CONTRACT_VERSION = 'configuration-write/v2'
MAX_BYTES = 1024 * 1024
MAX_DEPTH = 8
MAX_COMMANDS = 1000
MAX_RECORDS = 1000
BATCH_SIZE = 100
MODEL_PATTERN = r'^[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*$'
X2MANY = {'one2many', 'many2many'}
COMMAND_LABELS = {0: '创建关联记录', 1: '更新关联记录', 2: '删除关联记录',
                  3: '解除关系（可能级联删除）', 4: '关联已有记录', 5: '清空关系', 6: '替换关系集合'}


def positive(value):
    return type(value) is int and value > 0


def model_name(value):
    return isinstance(value, str) and len(value) <= 128 and re.fullmatch(MODEL_PATTERN, value) is not None


def field_name(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value) is not None


def json_payload(value):
    try:
        content = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(content.encode('utf-8')) > MAX_BYTES:
            raise OdooConfigurationError('JSON 写入载荷超过 1 MiB')
    except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
        raise OdooConfigurationError('写入载荷必须是有限、可序列化的 JSON，且不超过 1 MiB') from exc


def commands(value, path):
    if not isinstance(value, list):
        raise OdooConfigurationError(f'{path} 必须是关系命令列表')
    for command in value:
        if (not isinstance(command, list) or len(command) not in {2, 3}
                or type(command[0]) is not int or command[0] not in COMMAND_LABELS):
            raise OdooConfigurationError(f'{path} 关系命令必须为两项或三项的 0–6 命令')
        op, rid = command[:2]
        if not (type(rid) is int and rid == 0 if op in {0, 5, 6} else positive(rid)):
            raise OdooConfigurationError(f'{path} 关系命令的记录 ID 无效')
        if op in {0, 1}:
            if len(command) != 3 or not isinstance(command[2], dict):
                raise OdooConfigurationError(f'{path} 创建或更新命令必须提供字段对象')
        elif op == 6:
            if len(command) != 3 or not id_list(command[2]):
                raise OdooConfigurationError(f'{path} 替换命令必须提供真实 ID 列表')
        elif len(command) == 3 and command[2] not in (0, False, None):
            raise OdooConfigurationError(f'{path} 关系命令保留参数必须为空或 0')
    return value


def id_list(value):
    return isinstance(value, list) and all(positive(item) for item in value)


def scalar(spec, value, path):
    kind = spec.get('type')
    if kind == 'boolean':
        valid = type(value) is bool
    elif kind == 'integer':
        valid = type(value) is int
    elif kind in {'float', 'monetary'}:
        valid = type(value) in {int, float} and math.isfinite(value)
    elif kind in {'char', 'text', 'html'}:
        valid = isinstance(value, str) or value is False
    elif kind == 'selection':
        valid = value is False or any(type(value) is type(option[0]) and value == option[0]
                                     for option in spec.get('selection', [])
                                     if isinstance(option, (list, tuple)) and len(option) == 2)
    elif kind == 'many2one':
        valid = positive(value) or value is False
    elif kind in {'date', 'datetime'}:
        valid = value is False
        if isinstance(value, str):
            pattern = r'\d{4}-\d{2}-\d{2}' if kind == 'date' else r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}'
            try:
                valid = bool(re.fullmatch(pattern, value)) and datetime.strptime(
                    value, '%Y-%m-%d' if kind == 'date' else '%Y-%m-%d %H:%M:%S') is not None
            except ValueError:
                valid = False
    elif kind == 'binary':
        valid = value is False
        if isinstance(value, str):
            try:
                base64.b64decode(value, validate=True)
                valid = True
            except (ValueError, binascii.Error):
                valid = False
    elif kind == 'reference':
        valid = value is False
        if isinstance(value, str) and ',' in value:
            model, rid = value.rsplit(',', 1)
            valid = model_name(model) and rid.isascii() and rid.isdecimal() and int(rid) > 0
    else:
        # 自定义字段不设类型白名单，有限 JSON 已由请求级检查保障。
        json_payload(value)
        valid = True
    if not valid:
        raise OdooConfigurationError(f'{path} 字段值与线上 {kind} 类型不符')


def normalize(spec, value):
    if spec.get('type') == 'many2one' and isinstance(value, list) and len(value) == 2 and positive(value[0]):
        return value[0]
    return value


def equal(spec, actual, expected):
    actual = normalize(spec, actual)
    kind = spec.get('type')
    if kind in X2MANY:
        return id_list(actual) and id_list(expected) and len(actual) == len(expected) and set(actual) == set(expected)
    if kind in {'float', 'monetary'}:
        return type(actual) in {int, float} and type(expected) in {int, float} and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(equal({}, actual[k], expected[k]) for k in actual)
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(equal({}, a, b) for a, b in zip(actual, expected))
    return actual == expected


def local_values(values, path='values', depth=0, summaries=None):
    """本地预览不读取元数据；只识别明确的命令形状，完整类型检查留在线上预检。"""
    summaries = [] if summaries is None else summaries
    if not isinstance(values, dict) or any(not field_name(name) for name in values):
        raise OdooConfigurationError(f'{path} 必须是技术字段名到值的对象')
    if depth > MAX_DEPTH:
        raise OdooConfigurationError('关系嵌套超过 8 层')
    for name, value in values.items():
        if isinstance(value, list) and value and isinstance(value[0], list) and value[0] and type(value[0][0]) is int:
            try:
                candidate = commands(value, f'{path}.{name}')
            except OdooConfigurationError:
                # 无元数据时，列表也可能是自定义 JSON；不能把矩阵硬判成关系命令。
                continue
            for index, command in enumerate(candidate):
                summaries.append({'path': f'{path}.{name}[{index}]', 'command': command[0],
                                  'meaning': COMMAND_LABELS[command[0]]})
                if len(summaries) > MAX_COMMANDS:
                    raise OdooConfigurationError('关系命令超过 1000 条')
                if depth >= MAX_DEPTH:
                    raise OdooConfigurationError('关系嵌套超过 8 层')
                if command[0] in {0, 1}:
                    local_values(command[2], f'{path}.{name}[{index}].values', depth + 1, summaries)
    return summaries


class FieldValidator:
    """单请求元数据缓存和固定只读预检；原始写入载荷从不改写。"""
    def __init__(self, client, company):
        self.client, self.company = client, company
        self.metadata = {}
        self.involved = set()
        self.deleted = set()
        self.command_count = 0

    def rpc(self, model, method, args, **kwargs):
        return self.client._execute_kw(model, method, args, {**kwargs, 'context': {'force_company': self.company}})

    def fields(self, model):
        if model not in self.metadata:
            data = self.rpc(model, 'fields_get', [])
            if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
                raise OdooConfigurationError('线上字段元数据无效')
            self.metadata[model] = data
        return self.metadata[model]

    def spec(self, model, field):
        data = self.fields(model)
        if field not in data:
            raise OdooConfigurationError(f'{model}.{field} 线上字段不存在')
        spec = data[field]
        if spec.get('type') in X2MANY | {'many2one'} and not model_name(spec.get('relation')):
            raise OdooConfigurationError(f'{model}.{field} 线上关联模型无效')
        return spec

    def access(self, model, operation):
        if self.rpc(model, 'check_access_rights', [operation, False]) is not True:
            raise OdooConfigurationError('服务用户没有模型操作权限')

    def read(self, model, ids, fields):
        rows = []
        for offset in range(0, len(ids), BATCH_SIZE):
            batch = ids[offset:offset + BATCH_SIZE]
            data = self.rpc(model, 'read', [batch], fields=list(dict.fromkeys(fields)))
            if (not isinstance(data, list) or any(not isinstance(row, dict) or not positive(row.get('id'))
                    or row['id'] not in batch for row in data) or len({r['id'] for r in data}) != len(data)):
                raise OdooConfigurationError('配置核对返回格式无效')
            rows.extend(data)
        return rows

    def accessible(self, model, ids):
        ids = list(dict.fromkeys(ids))
        if len(ids) > MAX_RECORDS:
            raise OdooConfigurationError('操作前已知关联记录超过 1000 条')
        rows = self.read(model, ids, ['id'])
        if {r['id'] for r in rows} != set(ids):
            raise OdooConfigurationError('关联记录不存在或不可访问')
        return rows

    def values(self, model, values, *, record_id=None, depth=0, path='values', snapshot=False):
        if depth > MAX_DEPTH:
            raise OdooConfigurationError('关系嵌套超过 8 层')
        for field, value in values.items():
            spec = self.spec(model, field)
            kind, location = spec.get('type'), f'{path}.{field}'
            if kind not in X2MANY:
                scalar(spec, value, location)
                if not snapshot and kind == 'many2one' and value is not False:
                    self.accessible(spec['relation'], [value])
                continue
            if snapshot:
                if not id_list(value) or len(value) != len(set(value)):
                    raise OdooConfigurationError(f'{location} 原值必须是无重复的 ID 集合')
                continue
            if depth >= MAX_DEPTH:
                raise OdooConfigurationError('关系嵌套超过 8 层')
            related = spec['relation']
            for index, command in enumerate(commands(value, location)):
                self.command_count += 1
                if self.command_count > MAX_COMMANDS:
                    raise OdooConfigurationError('关系命令超过 1000 条')
                op, rid = command[:2]
                ids = [rid] if op in {1, 2, 3, 4} else command[2] if op == 6 else []
                self.accessible(related, ids)
                self.involved.update((related, item) for item in ids)
                if op in {5, 6} and record_id is not None:
                    current = self.read(model, [record_id], [field])
                    old_ids = current[0].get(field) if len(current) == 1 else None
                    if not id_list(old_ids):
                        raise OdooConfigurationError('原关系集合无法完整读取')
                    self.accessible(related, old_ids)
                    self.involved.update((related, item) for item in old_ids)
                if op == 2:
                    self.access(related, 'unlink')
                    self.deleted.add((related, rid))
                elif op in {0, 1}:
                    self.access(related, 'create' if op == 0 else 'write')
                    self.values(related, command[2], record_id=rid if op == 1 else None,
                                depth=depth + 1, path=f'{location}[{index}].values')
