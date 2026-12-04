"""声明式目标状态验证：完整关系集合、唯一业务键和固定原生 exists。"""
from __future__ import annotations

from .configuration_fields import (MAX_DEPTH, MAX_RECORDS, X2MANY, equal, field_name,
                                   id_list, model_name, normalize, positive, scalar)
from .odoo_jsonrpc import OdooConfigurationError


def validate_shape(verification):
    count = 1

    def node(value, depth=0, root=False):
        nonlocal count
        if (not isinstance(value, dict) or set(value) - ({'fields', 'relations', 'records'} if root else {'key', 'fields', 'relations'})
                or not isinstance(value.get('fields', {}), dict) or not isinstance(value.get('relations', {}), dict)):
            raise OdooConfigurationError('verification 必须声明 fields、relations 和可选 records')
        if depth > MAX_DEPTH:
            raise OdooConfigurationError('验证关系嵌套超过 8 层')
        for name in value.get('fields', {}):
            if not field_name(name):
                raise OdooConfigurationError('验证字段名无效')
        for name, relation in value.get('relations', {}).items():
            if (not field_name(name) or not isinstance(relation, dict) or set(relation) != {'match_by', 'records'}
                    or not isinstance(relation['match_by'], list) or not relation['match_by']
                    or any(not field_name(k) for k in relation['match_by'])
                    or len(set(relation['match_by'])) != len(relation['match_by'])
                    or not isinstance(relation['records'], list)):
                raise OdooConfigurationError('关系验证必须声明唯一 match_by 和完整 records')
            if depth >= MAX_DEPTH:
                raise OdooConfigurationError('验证关系嵌套超过 8 层')
            for record in relation['records']:
                count += 1
                if count > MAX_RECORDS:
                    raise OdooConfigurationError('递归验证记录超过 1000 条')
                if not isinstance(record, dict) or not isinstance(record.get('key'), dict) or set(record['key']) != set(relation['match_by']):
                    raise OdooConfigurationError('关系验证 key 必须与 match_by 同键')
                node(record, depth + 1)
    node(verification, root=True)
    records = verification.get('records', [])
    if not isinstance(records, list):
        raise OdooConfigurationError('verification.records 必须是列表')
    seen = set()
    for record in records:
        count += 1
        if (count > MAX_RECORDS or not isinstance(record, dict)
                or set(record) - {'model', 'id', 'exists', 'fields', 'relations'}
                or not model_name(record.get('model')) or not positive(record.get('id'))
                or type(record.get('exists')) is not bool):
            raise OdooConfigurationError('独立记录断言结构无效或超过 1000 条')
        identity = (record['model'], record['id'])
        if identity in seen:
            raise OdooConfigurationError('独立记录断言重复')
        seen.add(identity)
        node({k: v for k, v in record.items() if k in {'fields', 'relations'}})
        if not record['exists'] and (record.get('fields') or record.get('relations')):
            raise OdooConfigurationError('不存在的记录不能声明字段或关系')


def prepare(validator, model, values, verification):
    """补入普通写入字段的默认断言；递归写入的每个字段须有显式验证覆盖。"""
    validate_shape(verification)
    defaults = {name: value for name, value in values.items() if validator.spec(model, name).get('type') not in X2MANY}
    root = {**verification, 'fields': {**defaults, **verification.get('fields', {})},
            'relations': verification.get('relations', {})}

    def visit(current_model, node, key=None, depth=0):
        fields, relations = node.get('fields', {}), node.get('relations', {})
        for field, value in {**(key or {}), **fields}.items():
            spec = validator.spec(current_model, field)
            if spec.get('type') in X2MANY:
                raise OdooConfigurationError('x2many 必须使用完整 relations 验证')
            scalar(spec, value, f'verification.{field}')
        if key:
            for field, value in key.items():
                if field in fields and not equal(validator.spec(current_model, field), value, fields[field]):
                    raise OdooConfigurationError('同一验证记录的 key 与 fields 冲突')
        for field, relation in relations.items():
            spec = validator.spec(current_model, field)
            if spec.get('type') not in X2MANY:
                raise OdooConfigurationError('relations 必须对应线上 x2many 字段')
            related = spec['relation']
            for match in relation['match_by']:
                match_spec = validator.spec(related, match)
                if match_spec.get('type') in X2MANY | {'binary', 'reference'}:
                    raise OdooConfigurationError('match_by 仅允许普通字段或 many2one')
            keys = []
            for item in relation['records']:
                if any(all(equal(validator.spec(related, k), prior[k], item['key'][k])
                           for k in relation['match_by']) for prior in keys):
                    raise OdooConfigurationError('验证目标业务键重复')
                keys.append(item['key'])
                visit(related, item, item['key'], depth + 1)
    visit(model, root)
    for record in root.get('records', []):
        identity = record['model'], record['id']
        if identity not in validator.involved:
            raise OdooConfigurationError('独立断言只能引用本次关系命令涉及且操作前可访问的记录')
        if identity in validator.deleted and record['exists']:
            raise OdooConfigurationError('删除命令的记录不能声明为仍然存在')
        if record['exists']:
            visit(record['model'], record, {'id': record['id']})

    for field in values:
        if validator.spec(model, field).get('type') in X2MANY and field not in root['relations']:
            raise OdooConfigurationError('关系写入必须提供完整目标状态')

    independent = {(item['model'], item['id']): item for item in root.get('records', [])}
    used_new = set()
    expected_ids = {}

    def cover(current_model, changed, node):
        covered = set(node.get('fields', {})) | set(node.get('relations', {})) | set(node.get('key', {}))
        if not set(changed) <= covered:
            raise OdooConfigurationError('关联修改字段未被完整验证；脱离关系的已修改记录须提供 verification.records')
        for field, value in changed.items():
            spec = validator.spec(current_model, field)
            if spec.get('type') not in X2MANY:
                continue
            relation = node.get('relations', {}).get(field)
            if relation is None:
                raise OdooConfigurationError('关系写入必须提供相应完整目标状态')
            related = spec['relation']
            covered_updates = set()
            for command_index, command in enumerate(value):
                op, rid = command[:2]
                if op not in {0, 1} or op == 1 and (related, rid) in validator.deleted:
                    continue
                changed_child = dict(command[2])
                if op == 1:
                    if rid in covered_updates:
                        continue
                    covered_updates.add(rid)
                    # 同一 ID 可连续更新；按原顺序累积最终字段，关系命令仍保留原列表。
                    for later in value[command_index + 1:]:
                        if later[0] == 1 and later[1] == rid:
                            for name, final_value in later[2].items():
                                if name in changed_child and validator.spec(related, name).get('type') in X2MANY:
                                    changed_child[name] = [*changed_child[name], *final_value]
                                else:
                                    changed_child[name] = final_value
                matches = []
                for item in relation['records']:
                    key = item['key']
                    if 'id' in key:
                        if op == 0 or key['id'] != rid:
                            continue
                    else:
                        known = dict(changed_child)
                        if op == 1:
                            rows = validator.read(related, [rid], list(key))
                            if len(rows) != 1:
                                raise OdooConfigurationError('待修改关联记录无法读取')
                            known = {**rows[0], **known}
                        # 预期字段用于写后验收，不得覆盖待写值或原记录的身份依据。
                        if any(k in known and not equal(validator.spec(related, k), known[k], v) for k, v in key.items()):
                            continue
                    if op == 0 and id(item) in used_new:
                        continue
                    matches.append(item)
                external = independent.get((related, rid)) if op == 1 else None
                detached = False
                if op == 1:
                    # 这里只要求被移出记录的明确断言，不推导整体目标关系集合。
                    for later in value[command_index + 1:]:
                        if later[0] in {2, 3} and later[1] == rid or later[0] == 5:
                            detached = True
                        elif later[0] == 6:
                            detached = rid not in later[2]
                        elif later[0] == 4 and later[1] == rid:
                            detached = False
                    if detached and external is None:
                        raise OdooConfigurationError('已修改后脱离关系的记录须提供 verification.records')
                # 独立断言不替代仍留在关系中的已修改记录身份绑定。
                if detached:
                    if not external['exists']:
                        continue
                    matches = [external]
                if len(matches) != 1:
                    raise OdooConfigurationError('关联修改必须唯一对应完整验证目标；脱离关系的记录须独立断言')
                item = matches[0]
                if op == 0:
                    used_new.add(id(item))
                else:
                    prior_id = expected_ids.setdefault(id(item), rid)
                    if prior_id != rid:
                        raise OdooConfigurationError('同一目标不能替代两个不同的已修改记录')
                cover(related, changed_child, item)
    cover(model, values, root)
    def size(node):
        return sum(1 + size(record) for relation in node.get('relations', {}).values()
                   for record in relation['records'])
    declared = root.get('records', [])
    deleted_assertions = {(item['model'], item['id']) for item in declared if not item['exists']}
    known_count = 1 + size(root) + sum(1 + size(item) for item in declared) + len(validator.deleted - deleted_assertions)
    if known_count > MAX_RECORDS:
        raise OdooConfigurationError('已知递归验证记录超过 1000 条')
    return root, expected_ids


class Verifier:
    def __init__(self, validator, expected_ids=None):
        self.validator = validator
        self.expected_ids = expected_ids or {}
        self.checks = []
        self.record_ids = {}
        self.actual_values = {}
        self.count = 0

    def check(self, path, status, **details):
        self.checks.append({'path': path, 'status': status, **details})

    def read(self, model, ids, fields, path):
        remaining = MAX_RECORDS - self.count
        self.count += len(ids)
        if len(ids) > remaining:
            self.check(path, 'partial', reason='实际递归记录超过 1000 条，未截断为成功')
            return None
        try:
            rows = self.validator.read(model, ids, fields)
        except Exception:
            self.check(path, 'partial', reason='记录不可访问、回读失败或返回格式无效')
            return None
        if {r['id'] for r in rows} != set(ids):
            self.check(path, 'partial', reason='部分记录未返回，无法证明完整集合')
            return None
        return rows

    def node(self, model, rid, target, path, row=None, depth=0):
        if depth > MAX_DEPTH:
            self.check(path, 'partial', reason='实际关系嵌套超过 8 层')
            return
        fields, relations = target.get('fields', {}), target.get('relations', {})
        if row is None:
            rows = self.read(model, [rid], [*fields, *relations], path)
            if rows is None:
                return
            row = rows[0]
        self.record_ids[path] = rid
        for field, expected in fields.items():
            location = f'{path}.{field}'
            if field not in row:
                self.check(location, 'partial', reason='字段未返回')
                continue
            spec = self.validator.spec(model, field)
            actual = normalize(spec, row[field])
            if path == '$':
                self.actual_values[field] = actual
            self.check(location, 'passed' if equal(spec, actual, expected) else 'mismatch', expected=expected, actual=actual)
        for field, relation in relations.items():
            location = f'{path}.{field}'
            ids = row.get(field)
            if not id_list(ids):
                self.check(location, 'partial', reason='关系 ID 集合未完整返回')
                continue
            if len(ids) != len(set(ids)):
                self.check(location, 'mismatch', reason='实际关系集合存在重复 ID')
                continue
            related = self.validator.spec(model, field)['relation']
            requested = set(relation['match_by'])
            for item in relation['records']:
                requested.update(item.get('fields', {}))
                requested.update(item.get('relations', {}))
            rows = self.read(related, ids, sorted(requested), location)
            if rows is None:
                continue
            matched = set()
            for index, item in enumerate(relation['records']):
                item_path = f'{location}[{index}]'
                if any(any(k not in actual for k in relation['match_by']) for actual in rows):
                    self.check(item_path, 'partial', reason='匹配字段未完整返回')
                    continue
                candidates = [actual for actual in rows if all(equal(self.validator.spec(related, k), actual[k], v)
                                                              for k, v in item['key'].items())]
                if len(candidates) != 1 or candidates[0]['id'] in matched:
                    self.check(item_path, 'mismatch', reason='目标缺少或存在歧义，必须唯一匹配', key=item['key'])
                    continue
                actual = candidates[0]
                required_id = self.expected_ids.get(id(item))
                if required_id is not None and actual['id'] != required_id:
                    self.check(item_path, 'mismatch', reason='业务键匹配记录不是本次修改的真实 ID',
                               expected_id=required_id, actual_id=actual['id'])
                    continue
                matched.add(actual['id'])
                self.check(item_path, 'passed', record_id=actual['id'])
                self.node(related, actual['id'], item, item_path, actual, depth + 1)
            extra = sorted(set(ids) - matched)
            self.check(location, 'passed' if not extra and len(matched) == len(relation['records']) else 'mismatch',
                       actual_ids=ids, extra_ids=extra, expected_count=len(relation['records']))
        if not fields and not relations:
            self.check(path, 'passed', record_id=rid)

    def existence(self, model, rid, expected, path):
        if not expected:
            self.count += 1
            if self.count > MAX_RECORDS:
                self.check(path, 'partial', reason='实际递归记录超过 1000 条')
                return False
        try:
            ids = self.validator.rpc(model, 'exists', [[rid]])
            if not id_list(ids) or set(ids) - {rid} or len(ids) != len(set(ids)):
                raise OdooConfigurationError('存在检查格式无效')
            self.check(path, 'passed' if bool(ids) is expected else 'mismatch', expected=expected, actual=bool(ids))
            return bool(ids) is expected
        except Exception:
            self.check(path, 'partial', reason='无法完成原生 exists 检查')
            return False

    def run(self, model, rid, target):
        self.node(model, rid, target, '$')
        explicit_absent = {(r['model'], r['id']) for r in target.get('records', []) if not r['exists']}
        for index, (deleted_model, deleted_id) in enumerate(sorted(self.validator.deleted - explicit_absent)):
            self.existence(deleted_model, deleted_id, False, f'$.deleted[{index}]')
        for index, record in enumerate(target.get('records', [])):
            path = f'$.records[{index}]'
            if self.existence(record['model'], record['id'], record['exists'], path + '.exists') and record['exists']:
                self.node(record['model'], record['id'], record, path)
        statuses = {item['status'] for item in self.checks}
        status = 'partial' if 'partial' in statuses else 'mismatch' if 'mismatch' in statuses else 'passed'
        return {'status': status, 'checks': self.checks, 'record_ids': self.record_ids}
