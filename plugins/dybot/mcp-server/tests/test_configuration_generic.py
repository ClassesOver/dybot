"""通用配置合同：实际运行校验、确认和幂等，仅替换网络。"""
import copy
import json
import pytest
from dybot.superpowers.engine.configuration import confirmation_digest, write_configuration
from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
from test_configuration_write import Client, payload, run, mutations

class GenericClient(Client):
    def __init__(self):
        super().__init__()
        self.metadata = {
            'x.header': {'id': {'type': 'integer', 'readonly': True},
                'name': {'type': 'char', 'readonly': True},
                'required_default': {'type': 'char', 'required': True},
                'count': {'type': 'integer'}, 'amount': {'type': 'float'},
                'flag': {'type': 'boolean'}, 'day': {'type': 'date'},
                'time': {'type': 'datetime'}, 'data': {'type': 'binary'},
                'ref': {'type': 'reference'}, 'custom': {'type': 'custom'},
                'choice': {'type': 'selection', 'selection': [[1, '一'], ['two', '二']]},
                'parent_id': {'type': 'many2one', 'relation': 'x.parent'},
                'company_id': {'type': 'many2one', 'relation': 'res.company'},
                'lines': {'type': 'one2many', 'relation': 'x.line'},
                'tags': {'type': 'many2many', 'relation': 'x.line'}},
            'x.line': {'id': {'type': 'integer'}, 'company_id': {'type': 'many2one', 'relation': 'res.company'},
                'name': {'type': 'char'}, 'flag': {'type': 'boolean'},
                'children': {'type': 'one2many', 'relation': 'x.line'}},
            'x.parent': {'id': {'type': 'integer'}}, 'res.company': {'id': {'type': 'integer'}}}
        self.tables = {'x.header': {8: {'id': 8, 'name': '旧', 'lines': [21], 'tags': [21]}},
            'x.line': {21: {'id': 21, 'company_id': [2, '甲'], 'name': '旧行', 'flag': False, 'children': []}},
            'x.parent': {4: {'id': 4}}, 'res.company': {2: {'id': 2}, 3: {'id': 3}}}
        self.after = None
        self.next_id = 100
        self.hidden = set()
        self.exists_lie = False

    def _execute_kw(self, model, method, args, kwargs):
        if model in self.metadata:
            self.calls.append((model, method, copy.deepcopy(args), copy.deepcopy(kwargs)))
            assert not set(kwargs.get('context', {})) - {'force_company', '__last_update'}
            if method == 'fields_get':
                return copy.deepcopy(self.metadata[model])
            if method == 'check_access_rights':
                return not self.denied
            if method == 'read':
                if self.read_fail_after_write and mutations(self):
                    raise TimeoutError('私密远端异常')
                assert len(args[0]) <= 100
                return [{k: copy.deepcopy(v) for k, v in self.tables[model][rid].items()
                         if k in kwargs['fields'] or k == 'id'}
                        for rid in args[0] if rid in self.tables[model] and (model, rid) not in self.hidden]
            if method == 'exists':
                return [rid for rid in args[0] if rid in self.tables[model] or self.exists_lie]
            if method in {'create', 'write'}:
                rid = 19 if method == 'create' else args[0][0]
                self._apply(model, rid, args[0] if method == 'create' else args[1])
                if self.after:
                    self.after(self)
                return rid if method == 'create' else True
            raise AssertionError((model, method))
        return super()._execute_kw(model, method, args, kwargs)

    def _apply(self, model, rid, values):
        row = self.tables[model].setdefault(rid, {'id': rid})
        for name, value in values.items():
            spec = self.metadata[model][name]
            if spec['type'] not in {'one2many', 'many2many'}:
                row[name] = copy.deepcopy(value)
                continue
            related = spec['relation']
            ids = row.setdefault(name, [])
            for command in value:
                op = command[0]
                if op == 0:
                    self.next_id += 1
                    created_id = self.next_id
                    self._apply(related, created_id, command[2])
                    ids.append(created_id)
                elif op == 1:
                    self._apply(related, command[1], command[2])
                elif op in {2, 3}:
                    if command[1] in ids:
                        ids.remove(command[1])
                    if op == 2:
                        self.tables[related].pop(command[1], None)
                elif op == 4:
                    if command[1] not in ids:
                        ids.append(command[1])
                elif op == 5:
                    ids.clear()
                elif op == 6:
                    ids[:] = command[2]

def generic(payload, **changes):
    payload.update(model='x.header', values={'name': '新'}, **changes)
    return payload

def target(records, match_by=None, field='lines'):
    return {'fields': {}, 'relations': {field: {'match_by': match_by or ['id'], 'records': records}}}

def test_generic_readonly_and_defaults_are_left_to_orm(tmp_path, payload):
    client = GenericClient()
    client.company = 3
    result = run(tmp_path, generic(payload), client)
    assert result['execution_status'] == 'succeeded'
    assert result['data_readback_status'] == 'passed'
    assert not any(c[0] == 'ir.module.module' for c in client.calls)

@pytest.mark.parametrize('field,value', [('count', True), ('amount', True), ('amount', float('nan')),
    ('amount', float('inf')), ('choice', True), ('choice', '1'), ('day', '2026-02-30'),
    ('time', '2026-01-01T00:00:00'), ('data', '非base64'), ('ref', 'x.parent,0'), ('parent_id', True), ('missing', 1)])
def test_metadata_rejects_bad_types_before_write(tmp_path, payload, field, value):
    client = GenericClient()
    generic(payload)
    payload['values'] = {field: value}
    with pytest.raises((OdooConfigurationError, ValueError)):
        run(tmp_path, payload, client)
    assert not mutations(client)

def test_metadata_accepts_native_scalar_types_and_unrelated_many2one(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'count': 0, 'amount': 1.25, 'flag': False, 'choice': 1,
        'day': '2026-11-05', 'time': '2026-11-05 10:00:00', 'data': 'aGk=',
        'ref': 'x.parent,4', 'parent_id': 4, 'custom': {'有限JSON': [0, False]}, 'company_id': 3}
    assert run(tmp_path, payload, client)['data_readback_status'] == 'passed'

def test_no_timestamp_update_reports_unavailable_concurrency(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'name': '旧'}, expected_write_date=False)
    result = run(tmp_path, payload, client, 'update')
    assert result['data_readback_status'] == 'passed'
    assert result['concurrency_status'] == 'unavailable'
    assert '__last_update' not in mutations(client)[0][3]['context']

def test_local_preview_of_relations_never_connects_and_binds_targets(tmp_path, payload):
    generic(payload, dry_run=True)
    payload['values'] = {'lines': [[0, 0, {'name': '行'}]]}
    payload['verification'] = target([{'key': {'name': '行'}, 'fields': {}, 'relations': {}}], ['name'])
    result = write_configuration(tmp_path, 'create', payload, client_factory=lambda: pytest.fail('不应连接'))
    assert result['preflight_status'] == 'not_checked'
    assert result['contract_version'] == 'configuration-write/v2'
    assert '创建关联记录' in json.dumps(result, ensure_ascii=False)
    previous = result['confirmation_digest']
    payload['verification']['relations']['lines']['records'][0]['fields']['flag'] = True
    assert confirmation_digest('create', payload) != previous

@pytest.mark.parametrize('field', ['lines', 'tags'])
@pytest.mark.parametrize('command', [[0, 0, {'name': '新行'}], [1, 21, {'flag': True}], [2, 21],
    [3, 21, 0], [4, 22], [5, 0], [6, 0, [22]]])
def test_all_relation_commands_sent_once_unchanged_and_verified(tmp_path, payload, field, command):
    client = GenericClient()
    client.tables['x.line'][22] = {'id': 22, 'name': '另行', 'flag': False}
    generic(payload, record_id=8, expected_values={field: [21]}, expected_write_date=False)
    payload['values'] = {field: [command]}
    op = command[0]
    ids = [101] if op == 0 else [21] if op == 1 else [21, 22] if op == 4 else [22] if op == 6 else []
    if op == 0:
        ids = [21, 101]
    records = [{'key': {'id': rid}, 'fields': {'flag': True} if op == 1 else {}, 'relations': {}} for rid in ids]
    if op == 0:
        records = [{'key': {'name': '旧行'}, 'fields': {}, 'relations': {}},
                   {'key': {'name': '新行'}, 'fields': {}, 'relations': {}}]
    payload['verification'] = target(records, ['name'] if op == 0 else ['id'], field)
    result = run(tmp_path, payload, client, 'update')
    assert result['execution_status'] == 'succeeded'
    assert result['data_readback_status'] == 'passed'
    assert len(mutations(client)) == 1
    assert mutations(client)[0][2][1][field] == [command]
    assert result['verification_result']['record_ids']


def test_nested_new_records_return_real_ids_and_check_all_fields(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'company_id': 2, 'flag': True,
        'children': [[0, 0, {'name': '孙行', 'flag': True}]]}]]}
    payload['verification'] = target([{'key': {'company_id': 2}, 'fields': {'flag': True},
        'relations': {'children': {'match_by': ['name'], 'records': [
            {'key': {'name': '孙行'}, 'fields': {'flag': True}, 'relations': {}}]}}}], ['company_id'])
    result = run(tmp_path, payload, client)
    assert result['data_readback_status'] == 'passed'
    assert sorted(result['verification_result']['record_ids'].values()) == [19, 101, 102]


@pytest.mark.parametrize('mode,expected', [('extra', 'mismatch'), ('missing', 'mismatch'),
    ('duplicate', 'mismatch'), ('hidden', 'partial'), ('wrong_field', 'mismatch'), ('timeout', 'partial')])
def test_relation_readback_never_passes_incomplete_or_wrong_tree(tmp_path, payload, mode, expected):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'name': '行', 'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '行'}, 'fields': {'flag': True}, 'relations': {}}], ['name'])
    def after(c):
        if mode in {'extra', 'duplicate'}:
            c.tables['x.line'][110] = {'id': 110, 'name': '行' if mode == 'duplicate' else '额外'}
            c.tables['x.header'][19]['lines'].append(110)
        elif mode == 'missing':
            c.tables['x.header'][19]['lines'] = []
        elif mode == 'hidden':
            c.hidden.add(('x.line', 101))
        elif mode == 'wrong_field':
            c.tables['x.line'][101]['flag'] = False
        elif mode == 'timeout':
            c.read_fail_after_write = True
    client.after = after
    result = run(tmp_path, payload, client)
    assert result['execution_status'] == 'succeeded'
    assert result['data_readback_status'] == expected
    assert result['verification_result']['checks']


def test_delete_checks_physical_existence_not_only_relation(tmp_path, payload):
    client = GenericClient()
    client.exists_lie = True
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[2, 21, 0]]}
    payload['verification'] = target([])
    result = run(tmp_path, payload, client, 'update')
    assert result['data_readback_status'] == 'mismatch'
    assert any(c[1] == 'exists' and c[2] == [[21]] for c in client.calls)


def test_modified_detached_record_requires_independent_assertion(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'flag': True}], [3, 21]]}
    payload['verification'] = target([])
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert not mutations(client)
    payload['verification']['records'] = [{'model': 'x.line', 'id': 21, 'exists': True,
                                         'fields': {'flag': True}, 'relations': {}}]
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'


@pytest.mark.parametrize('verification', [None, {'relations': {}},
    {'relations': {'lines': {'match_by': ['id'], 'records': [{'key': {'id': 101}}]}}}])
def test_relations_require_complete_targets_before_write(tmp_path, payload, verification):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'name': '行', 'flag': True}]]}
    if verification is not None:
        payload['verification'] = verification
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


@pytest.mark.parametrize('command', [[True, 0, {}], [7, 0, {}], [0, 0], [1, True, {}],
    [6, 0, [True]], [5, 1], [2, 21, {'sudo': True}], [4], [0, 0, {'unknown': 1}]])
def test_invalid_relation_command_never_writes(tmp_path, payload, command):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [command]}
    payload['verification'] = target([])
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)

@pytest.mark.parametrize('mode', ['payload', 'commands', 'depth', 'targets'])
def test_known_resource_limits_reject_before_connection(tmp_path, payload, mode):
    generic(payload, dry_run=True)
    if mode == 'payload':
        payload['values'] = {'name': '中' * 400000}
    elif mode == 'commands':
        payload['values'] = {'lines': [[4, 21]] * 1001}
    elif mode == 'depth':
        values = {'name': '深层'}
        for _ in range(9):
            values = {'children': [[0, 0, values]]}
        payload['values'] = values
    else:
        payload['verification'] = target([{'key': {'id': i}, 'fields': {}, 'relations': {}} for i in range(1, 1002)])
    with pytest.raises(OdooConfigurationError):
        write_configuration(tmp_path, 'create', payload, client_factory=lambda: pytest.fail('超限不得连接'))


def test_verification_reads_in_batches_of_100_and_flags_postwrite_overflow(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'name': '新'}
    records = [{'key': {'id': rid}, 'fields': {}, 'relations': {}} for rid in range(1000, 1120)]
    payload['verification'] = target(records)
    def after(c):
        c.tables['x.header'][19]['lines'] = list(range(1000, 1120))
        c.tables['x.line'].update({rid: {'id': rid} for rid in range(1000, 1120)})
    client.after = after
    assert run(tmp_path, payload, client)['data_readback_status'] == 'passed'
    assert any(c[1] == 'read' and len(c[2][0]) == 100 for c in client.calls)
    payload['idempotency_key'] = 'overflow'
    def overflow(c):
        c.tables['x.header'][19]['lines'] = list(range(1000, 2001))
    client.after = overflow
    assert run(tmp_path, payload, client)['data_readback_status'] == 'partial'


def test_old_contract_journal_is_never_replayed_or_replaced(tmp_path, payload):
    from dybot.superpowers.engine.configuration import _journal
    client = GenericClient()
    generic(payload)
    journal = _journal(tmp_path, payload['idempotency_key'])
    old = json.dumps({'digest': confirmation_digest('create', payload), 'execution_status': 'unknown'})
    journal.write_text(old)
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert journal.read_text() == old and not client.calls


@pytest.mark.parametrize('change,error', [('snapshot', '原值已变化'), ('company', '授权公司')])
def test_stale_digest_does_not_bypass_live_preflight(tmp_path, payload, change, error):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'name': '旧'}, expected_write_date=False)
    payload['confirmation_digest'] = '0' * 64
    if change == 'snapshot':
        payload['expected_values']['name'] = '过时的原值'
    else:
        payload['company_id'] = 3
    with pytest.raises(OdooConfigurationError, match=error):
        write_configuration(tmp_path, 'update', payload, client_factory=lambda: client)
    assert not mutations(client)


def test_orm_normalized_target_is_explicit_and_read_back(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    client.after = lambda c: c.tables['x.header'][19].update(name='ORM规范值')
    payload['verification'] = {'fields': {'name': 'ORM规范值'}}
    assert run(tmp_path, payload, client)['data_readback_status'] == 'passed'


@pytest.mark.parametrize('field,old,new', [('name', '旧行', '新行'), ('company_id', 2, 3)])
@pytest.mark.parametrize('command', [0, 1])
def test_relation_identity_is_not_overwritten_by_each_targets_expected_fields(tmp_path, payload, field, old, new, command):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    if command == 1:
        client.tables['x.line'][22] = {**client.tables['x.line'][21], 'id': 22}
        client.tables['x.header'][8]['lines'].append(22)
        payload['expected_values']['lines'].append(22)
    payload['values'] = {'lines': [[command, 0 if command == 0 else 22, {field: new}]]}
    payload['verification'] = target([
        {'key': {field: old}, 'fields': {field: old}},
        {'key': {field: new}, 'fields': {field: new}},
    ], [field])
    result = run(tmp_path, payload, client, 'update')
    assert result['data_readback_status'] == 'passed'
    ids = result['verification_result']['record_ids']
    assert ids['$.lines[0]'] == 21
    assert ids['$.lines[1]'] == (101 if command == 0 else 22)


def test_relation_expected_fields_cannot_redirect_a_written_business_key(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'company_id': 3}]]}
    payload['verification'] = target([{'key': {'company_id': 2}, 'fields': {'company_id': 2}}], ['company_id'])
    with pytest.raises(OdooConfigurationError, match='关联修改必须唯一'):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_relation_non_key_field_can_still_declare_orm_normalization(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'name': '待规范值'}]]}
    payload['verification'] = target([{'key': {'id': 21}, 'fields': {'name': 'ORM规范值'}}])
    client.after = lambda c: c.tables['x.line'][21].update(name='ORM规范值')
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'


def test_unrelated_record_assertions_rejected_before_mutation(tmp_path, payload):
    client = GenericClient()
    generic(payload, verification={'records': [{'model': 'x.parent', 'id': 4, 'exists': True}]})
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_nested_target_cannot_be_covered_by_unrelated_same_model_relation(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'name': '行', 'flag': True}]]}
    payload['verification'] = {'relations': {
        'lines': {'match_by': ['name'], 'records': [{'key': {'name': '行'}}]},
        'tags': {'match_by': ['name'], 'records': [{'key': {'name': '行'}, 'fields': {'flag': True}}]}}}
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_each_new_child_requires_its_own_complete_target(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'name': '甲', 'flag': True}], [0, 0, {'name': '乙', 'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '甲'}, 'fields': {'flag': True}}, {'key': {'name': '乙'}}], ['name'])
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)

@pytest.mark.parametrize('command', [[4, 21], [5, 0], [6, 0, []]])
def test_execution_requires_relation_targets_for_recognized_commands(tmp_path, payload, command):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [command]}
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_deleted_record_cannot_be_declared_as_surviving_before_write(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[2, 21]]}
    payload['verification'] = target([])
    payload['verification']['records'] = [{'model': 'x.line', 'id': 21, 'exists': True}]
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert not mutations(client)


def test_relation_snapshot_is_an_unordered_set_and_detects_changes(tmp_path, payload):
    client = GenericClient()
    client.tables['x.line'][22] = {'id': 22}
    client.tables['x.header'][8]['lines'] = [22, 21]
    generic(payload, record_id=8, expected_values={'lines': [21, 22]}, expected_write_date=False)
    payload['values'] = {'lines': [[6, 0, []]]}
    payload['verification'] = target([])
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'
    payload['idempotency_key'] = 'stale-relation'
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert len(mutations(client)) == 1


def test_ambiguous_matching_targets_rejected_before_write(tmp_path, payload):
    client = GenericClient()
    generic(payload, verification=target([{'key': {'name': '重复'}}, {'key': {'name': '重复'}}], ['name']))
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_native_record_rule_error_keeps_safe_diagnostic_and_idempotency(tmp_path, payload):
    from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
    client = GenericClient()
    generic(payload)
    original = client._execute_kw
    def remote(model, method, args, kwargs):
        if method == 'create':
            client.calls.append((model, method, args, kwargs))
            raise OdooRPCError('私密行', category='权限拒绝', request_id=9)
        return original(model, method, args, kwargs)
    client._execute_kw = remote
    result = run(tmp_path, payload, client)
    assert result['execution_status'] == 'unknown'
    assert result['rpc_diagnostic']['category'] == '权限拒绝'
    assert run(tmp_path, payload, client)['status'] == 'already_attempted'
    assert len(mutations(client)) == 1


def test_generic_mcp_schema_accepts_nested_preview_and_trace_omits_business_tree(tmp_path, payload, monkeypatch):
    import server
    from dybot.superpowers.engine.trace import TraceStore
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    generic(payload, dry_run=True, trace_id='nested-preview')
    payload['values'] = {'lines': [[0, 0, {'name': '私密配置行', 'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '私密配置行'}, 'fields': {'flag': True}}], ['name'])
    result, error = server.execute_engine_tool('dy_odoo_record_create', payload, tmp_path)
    assert error is None and result['status'] == 'confirmation_required'
    assert '私密配置行' not in json.dumps(TraceStore(tmp_path).read('nested-preview'), ensure_ascii=False)


def test_no_timestamp_cannot_disable_an_available_guard(tmp_path, payload):
    client = GenericClient()
    client.metadata['x.header']['write_date'] = {'type': 'datetime'}
    client.tables['x.header'][8]['write_date'] = '2026-11-05 00:00:00'
    generic(payload, record_id=8, expected_values={'name': '旧'}, expected_write_date=False)
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert not mutations(client)

class DistributionClient(GenericClient):
    """最小科目分配元数据夹具；不模拟或声称验收真实定制模块。"""
    def __init__(self):
        super().__init__()
        self.metadata['dy.fin.account.distribution'] = {
            'id': {'type': 'integer'}, 'name': {'type': 'char'}, 'code': {'type': 'char'},
            'parent_id': {'type': 'many2one', 'relation': 'dy.fin.account.distribution'},
            'account_type_id': {'type': 'many2one', 'relation': 'dy.fin.account.type'},
            'analytic_plan_id': {'type': 'many2one', 'relation': 'dy.fin.account.analytic.plan'},
            'company_distribute_ids': {'type': 'one2many', 'relation': 'dy.fin.account.distribution.line'}}
        self.metadata['dy.fin.account.distribution.line'] = {
            'id': {'type': 'integer'}, 'company_id': {'type': 'many2one', 'relation': 'res.company'},
            'active_flag': {'type': 'boolean'}}
        for model in ('dy.fin.account.type', 'dy.fin.account.analytic.plan'):
            self.metadata[model] = {'id': {'type': 'integer'}}
            self.tables[model] = {4: {'id': 4}}
        self.tables['dy.fin.account.distribution'] = {8: {'id': 8, 'name': '共享分配头', 'code': '1001',
            'company_distribute_ids': [21]}}
        self.tables['dy.fin.account.distribution.line'] = {21: {'id': 21, 'company_id': [2, '甲院'], 'active_flag': True}}
        self.metadata['account.account'] = {'id': {'type': 'integer'}, 'company_id': {'type': 'many2one', 'relation': 'res.company'},
            'distribution_id': {'type': 'many2one', 'relation': 'dy.fin.account.distribution'}, 'code': {'type': 'char'}}
        self.tables['account.account'] = {}


def distribution_target(companies):
    return {'relations': {'company_distribute_ids': {'match_by': ['company_id'], 'records': [
        {'key': {'company_id': company}, 'fields': {'active_flag': flag}} for company, flag in companies]}}}


def test_distribution_create_add_and_modify_multicompany_tree(tmp_path, payload):
    client = DistributionClient()
    payload.update(model='dy.fin.account.distribution', values={'name': '科目', 'code': '1002', 'parent_id': 8,
        'account_type_id': 4, 'analytic_plan_id': 4,
        'company_distribute_ids': [[0, 0, {'company_id': 2, 'active_flag': True}]]},
        verification=distribution_target([(2, True)]))
    result = run(tmp_path, payload, client)
    assert result['data_readback_status'] == 'passed' and result['record_id'] == 19
    payload.update(idempotency_key='distribution-add', record_id=19,
        values={'company_distribute_ids': [[0, 0, {'company_id': 3, 'active_flag': True}]]},
        expected_values={'company_distribute_ids': [101]}, expected_write_date=False,
        verification=distribution_target([(3, True), (2, True)]))
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'
    payload.update(idempotency_key='distribution-modify',
        values={'name': '调整科目', 'company_distribute_ids': [[1, 101, {'active_flag': False}]]},
        expected_values={'name': '科目', 'company_distribute_ids': [102, 101]},
        verification=distribution_target([(2, False), (3, True)]))
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'
    assert len(mutations(client)) == 3
    assert all(call[3]['context'] == {'force_company': 2} for call in mutations(client))
    # 自动生成的实际科目是独立业务验收，关系树通过不代表已核对这些结果。
    client.tables['account.account'][800] = {'id': 800, 'company_id': [2, '甲院'], 'distribution_id': [19, '科目'], 'code': '1002'}
    from dybot.superpowers.engine.configuration_fields import equal
    actual = client._execute_kw('account.account', 'read', [[800]],
        {'fields': ['company_id', 'distribution_id', 'code'], 'context': {'force_company': 2}})[0]
    assert equal(client.metadata['account.account']['company_id'], actual['company_id'], 2)
    assert equal(client.metadata['account.account']['distribution_id'], actual['distribution_id'], 19)
    assert actual['code'] == '1002'


@pytest.mark.parametrize('category', ['业务校验失败', '业务操作被拒绝'])
def test_distribution_business_errors_keep_categories_and_never_replay(tmp_path, payload, category):
    from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
    client = DistributionClient()
    payload.update(model='dy.fin.account.distribution', values={'name': '业务拒绝测试'})
    original = client._execute_kw
    def remote(model, method, args, kwargs):
        if method == 'create':
            client.calls.append((model, method, args, kwargs))
            raise OdooRPCError('父级未分配或重复科目等私密业务消息', category=category, request_id=12)
        return original(model, method, args, kwargs)
    client._execute_kw = remote
    result = run(tmp_path, payload, client)
    assert result['rpc_diagnostic']['category'] == category
    assert result['execution_status'] == 'unknown'
    assert run(tmp_path, payload, client)['status'] == 'already_attempted'
    assert len(mutations(client)) == 1


def test_successful_rpc_stays_succeeded_when_journal_completion_fails(tmp_path, payload, monkeypatch):
    from dybot.superpowers.engine import configuration
    client = GenericClient()
    generic(payload)
    original = configuration.atomic_write
    writes = []
    def persist(path, content):
        writes.append(content)
        if len(writes) == 2:
            raise OSError('本地磁盘失败')
        return original(path, content)
    monkeypatch.setattr(configuration, 'atomic_write', persist)
    result = run(tmp_path, payload, client)
    assert result['execution_status'] == 'succeeded'
    assert result['record_id'] == 19
    assert result['data_readback_status'] == 'partial'
    assert len(mutations(client)) == 1


def test_verification_record_budget_is_checked_before_write(tmp_path, payload):
    client = GenericClient()
    generic(payload, verification=target([{'key': {'id': rid}} for rid in range(1000, 2000)]))
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client)
    assert not mutations(client)


def test_native_internal_effects_do_not_expand_mcp_context_or_method_dispatch(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    client.after = lambda c: c.tables['x.parent'].update({900: {'id': 900}})
    result = run(tmp_path, payload, client)
    assert result['execution_status'] == 'succeeded' and client.tables['x.parent'][900] == {'id': 900}
    assert all(c[1] in {'fields_get', 'read', 'check_access_rights', 'create'} for c in client.calls)
    assert all(not set(c[3].get('context', {})) - {'force_company'} for c in client.calls)


def test_custom_json_matrix_is_not_assumed_to_be_a_relation_command(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'custom': [[1, 2], [3, 4]]}
    assert run(tmp_path, payload, client)['data_readback_status'] == 'passed'


def test_create_can_use_only_native_defaults(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {}
    result = run(tmp_path, payload, client)
    assert result['execution_status'] == 'succeeded' and result['data_readback_status'] == 'passed'


def test_final_target_can_cover_repeated_child_updates_in_order(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'name': '中间'}], [1, 21, {'name': '最后'}]]}
    payload['verification'] = target([{'key': {'name': '最后'}, 'fields': {'name': '最后'}}], ['name'])
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'


def test_modified_detached_record_must_be_uniquely_identified(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'flag': True}], [3, 21]]}
    # 不允许另一条同名记录替代被修改但已脱离关系的记录。
    payload['verification'] = target([{'key': {'name': '旧行'}, 'fields': {'flag': True}}], ['name'])
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert not mutations(client)


def test_each_repeated_update_accumulates_fields_for_final_assertion(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'name': '中间', 'flag': True}], [1, 21, {'name': '最后'}]]}
    payload['verification'] = target([{'key': {'name': '最后'}, 'fields': {'flag': True}}], ['name'])
    assert run(tmp_path, payload, client, 'update')['data_readback_status'] == 'passed'


def test_verification_schema_rejects_unknown_relation_options(tmp_path, payload):
    import server
    generic(payload, dry_run=True, trace_id='invalid-verification', verification={
        'relations': {'lines': {'match_by': ['id'], 'records': [], 'allow_extra': True}}})
    _, error = server.execute_engine_tool('dy_odoo_record_create', payload, tmp_path)
    assert error is not None and error['code'] == -32602


def test_nested_execution_trace_and_journal_never_store_values(tmp_path, payload, monkeypatch):
    import server
    from dybot.superpowers.engine import configuration
    from dybot.superpowers.engine.trace import TraceStore
    client = GenericClient()
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    monkeypatch.setenv('DB_NAME', 'demo')
    monkeypatch.setenv('APP_USER', 'operator')
    monkeypatch.setenv('APP_PASSWORD', 'not-logged')
    generic(payload, trace_id='nested-execution')
    payload['values'] = {'lines': [[0, 0, {'name': '私密嵌套值', 'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '私密嵌套值'}, 'fields': {'flag': True}}], ['name'])
    payload['confirmation_digest'] = confirmation_digest('create', payload)
    result, error = server.execute_engine_tool('dy_odoo_record_create', payload, tmp_path)
    assert error is None and result['data_readback_status'] == 'passed'
    content = json.dumps(TraceStore(tmp_path).read('nested-execution'), ensure_ascii=False)
    content += ''.join(p.read_text() for p in (tmp_path / '.dy_superpowers/configuration').glob('*.json'))
    assert '私密嵌套值' not in content and 'not-logged' not in content
    assert 'configuration-write/v2' in content


def test_missing_timestamp_field_is_not_proof_of_unavailable_concurrency(tmp_path, payload):
    client = GenericClient()
    client.metadata['x.header']['write_date'] = {'type': 'datetime'}
    generic(payload, record_id=8, expected_values={'name': '旧'}, expected_write_date=False)
    with pytest.raises(OdooConfigurationError):
        run(tmp_path, payload, client, 'update')
    assert not mutations(client)


def test_declared_default_assertion_reads_native_default(tmp_path, payload):
    client = GenericClient()
    generic(payload, verification={'fields': {'required_default': 'ORM默认'}})
    client.after = lambda c: c.tables['x.header'][19].update(required_default='ORM默认')
    assert run(tmp_path, payload, client)['data_readback_status'] == 'passed'


def test_existing_updated_child_cannot_be_replaced_by_identical_record(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '旧行'}, 'fields': {'flag': True}}], ['name'])
    def after(c):
        c.tables['x.line'][22] = {'id': 22, 'name': '旧行', 'flag': True}
        c.tables['x.header'][8]['lines'] = [22]
    client.after = after
    result = run(tmp_path, payload, client, 'update')
    assert result['execution_status'] == 'succeeded'
    assert result['data_readback_status'] == 'mismatch'


def test_tool_schema_describes_recursive_verification_for_clients():
    import server
    schema = server.TOOL_SCHEMAS['dy_odoo_record_create']
    from jsonschema import Draft202012Validator
    base = {'trace_id': 'schema-only', 'environment': {'url': 'https://odoo.example.test', 'database': 'demo'},
        'model': 'x.header', 'company_id': 2, 'values': {}, 'idempotency_key': 'schema-only', 'confirmed': False,
        'verification': {'relations': {'lines': {'match_by': ['id'], 'records': [
            {'key': {'id': 21}, 'fields': {}, 'relations': {}}]}}}}
    assert Draft202012Validator(schema).is_valid(base)
    base['verification']['relations']['lines']['allow_extra'] = True
    assert not Draft202012Validator(schema).is_valid(base)


def test_depth_eight_is_allowed_and_nine_is_rejected(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    values = {'name': '叶子'}
    node = {'key': {'name': '叶子'}}
    for level in range(7):
        name = f'层{level}'
        values = {'name': name, 'children': [[0, 0, values]]}
        node = {'key': {'name': name}, 'relations': {'children': {'match_by': ['name'], 'records': [node]}}}
    payload['values'] = {'lines': [[0, 0, values]]}
    payload['verification'] = target([node], ['name'])
    result = run(tmp_path, payload, client)
    assert result['data_readback_status'] == 'passed'
    assert len(result['verification_result']['record_ids']) == 9


def test_missing_child_field_yields_partial_instead_of_false_match(tmp_path, payload):
    client = GenericClient()
    generic(payload)
    payload['values'] = {'lines': [[0, 0, {'name': '行', 'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '行'}, 'fields': {'flag': True}}], ['name'])
    client.after = lambda c: c.tables['x.line'][101].pop('flag')
    assert run(tmp_path, payload, client)['data_readback_status'] == 'partial'


def test_independent_assertion_cannot_replace_related_updated_identity(tmp_path, payload):
    client = GenericClient()
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [[1, 21, {'flag': True}]]}
    payload['verification'] = target([{'key': {'name': '旧行'}, 'fields': {'flag': True}}], ['name'])
    payload['verification']['records'] = [
        {'model': 'x.line', 'id': 21, 'exists': True, 'fields': {'flag': True}}]
    def after(c):
        c.tables['x.line'][22] = {'id': 22, 'name': '旧行', 'flag': True}
        c.tables['x.header'][8]['lines'] = [22]
    client.after = after
    result = run(tmp_path, payload, client, 'update')
    assert result['execution_status'] == 'succeeded'
    assert result['data_readback_status'] == 'mismatch'


def test_repeated_child_updates_preserve_all_nested_creates(tmp_path, payload):
    client = GenericClient()
    client.tables['x.line'][21]['children'] = []
    generic(payload, record_id=8, expected_values={'lines': [21]}, expected_write_date=False)
    payload['values'] = {'lines': [
        [1, 21, {'children': [[0, 0, {'name': '第一行'}]]}],
        [1, 21, {'children': [[0, 0, {'name': '第二行'}]]}]]}
    payload['verification'] = target([{'key': {'id': 21}, 'relations': {
        'children': {'match_by': ['name'], 'records': [
            {'key': {'name': '第二行'}}, {'key': {'name': '第一行'}}]}}}])
    result = run(tmp_path, payload, client, 'update')
    assert result['data_readback_status'] == 'passed'
    assert client.tables['x.line'][21]['children'] == [101, 102]
    assert mutations(client)[0][2][1] == payload['values']
    assert len(mutations(client)) == 1
