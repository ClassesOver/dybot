"""归档查询参数必须到达 RPC，且不开放任意上下文。"""
import json
import threading
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))

import server
from dybot.superpowers.engine.tools import runtime
from dybot.superpowers.engine.odoo_jsonrpc import OdooReadClient, OdooRPCError
from dybot.superpowers.engine.trace import TraceStore
from dybot.superpowers.engine.report_appendices import rows_digest


def test_native_search_ids_calls_search_and_audits_count(tmp_path, monkeypatch):
    client = object.__new__(OdooReadClient)
    domain = [['distribution_id', '=', 865]]

    def execute(model, method, args, kwargs):
        assert (model, method, args) == ('account.account', 'search', [domain])
        assert kwargs == {'order': 'id asc', 'limit': 2, 'offset': 1}
        return [5363]

    monkeypatch.setattr(client, '_execute_kw', execute)
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: client)
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    result, error = server.execute_engine_tool('dy_odoo_record_search', {
        'trace_id': 'search-ids', 'model': 'account.account', 'domain': domain,
        'limit': 2, 'offset': 1}, tmp_path)
    assert error is None
    assert result == [5363]
    reads = [e for e in TraceStore(tmp_path).read('search-ids') if e.get('event') == 'odoo.read']
    assert len(reads) == 1
    assert (reads[0]['operation'], reads[0]['result_count']) == ('search', 1)
    assert reads[0]['rows_sha256'] == rows_digest([5363])
    assert '5363' not in json.dumps(reads)


def test_record_read_does_not_apply_search_filters(monkeypatch):
    client = object.__new__(OdooReadClient)

    def execute(model, method, args, kwargs):
        assert (model, method, args, kwargs) == (
            'res.company', 'read', [[1]], {'fields': ['id', 'name']})
        return [{'id': 1, 'name': '医院'}]

    monkeypatch.setattr(client, '_execute_kw', execute)
    assert client.read_records('res.company', [1], ['id', 'name']) == [{'id': 1, 'name': '医院'}]


@pytest.mark.parametrize('rows', [None, [{}], [1], [{'id': True}], [{'id': 2}], [{'id': 1}, {'id': 1}]])
def test_record_read_rejects_malformed_or_unrequested_records(monkeypatch, rows):
    client = object.__new__(OdooReadClient)
    monkeypatch.setattr(client, '_execute_kw', lambda *args: rows)
    with pytest.raises(OdooRPCError, match='返回格式'):
        client.read_records('res.company', [1], ['id'])


@pytest.mark.parametrize('remote_name,category', [
    ('odoo.exceptions.AccessError', '权限拒绝'),
    ('odoo.exceptions.ValidationError', '业务校验失败'),
    ('odoo.exceptions.MissingError', '记录不存在或不可访问'),
    ('psycopg2.errors.InvalidTextRepresentation', '服务端错误'),
    ('malicious-private-token', '服务端错误'),
])
def test_rpc_error_returns_safe_category_and_local_request_id(remote_name, category):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {'jsonrpc': '2.0', 'error': {'message': 'private-password',
                'data': {'name': remote_name, 'debug': 'private-traceback', 'message': 'private-token'}}}

    class Session:
        def post(self, *args, **kwargs):
            return Response()

    client = object.__new__(OdooReadClient)
    client._session, client._lock = Session(), threading.RLock()
    client._request_id, client._rpc_url = 40, 'https://example.test/jsonrpc'
    with pytest.raises(OdooRPCError) as error:
        client._rpc('object', 'execute_kw', [])
    assert category in str(error.value)
    assert '41' in str(error.value)
    assert 'private' not in str(error.value) and 'malicious' not in str(error.value)


@pytest.mark.parametrize('model,value,accepted', [
    ('res.company', True, True), ('res.company', False, True),
    ('res.company', 1, False), ('res.company', 'true', False),
    ('res.users', True, False),
])
def test_company_context_is_model_scoped(tmp_path, monkeypatch, model, value, accepted):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    client = object.__new__(OdooReadClient)

    def execute(actual_model, method, args, kwargs):
        assert accepted, '不允许的上下文不得到达 RPC'
        assert actual_model == 'res.company'
        assert kwargs['context'] == {'view_company': value}
        return [{'id': 1}]

    monkeypatch.setattr(client, '_execute_kw', execute)
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: client)
    result, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'company-context', 'model': model,
        'kwargs': {'fields': ['id'], 'context': {'view_company': value}}}, tmp_path)
    if accepted:
        assert error is None
        assert result == [{'id': 1}]
    else:
        assert error and error['code'] == -32602


@pytest.mark.parametrize('active_test', [False, True])
def test_search_context_reaches_rpc_and_trace(tmp_path, monkeypatch, active_test):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    client = object.__new__(OdooReadClient)
    calls = []

    def execute(model, method, args, kwargs):
        calls.append((model, method, args, kwargs))
        return [{'id': 2, 'active': False}] if kwargs.get('context') == {'active_test': False} else []

    monkeypatch.setattr(client, '_execute_kw', execute)
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: client)
    result, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'archive-read', 'model': 'dy.expense.city.season', 'args': [[]],
        'kwargs': {'fields': ['id', 'active'], 'limit': 10, 'offset': 3,
                   'context': {'active_test': active_test}}}, tmp_path)
    assert error is None
    assert calls == [('dy.expense.city.season', 'search_read', [[]], {
        'fields': ['id', 'active'], 'limit': 10, 'offset': 3, 'order': 'id asc',
        'context': {'active_test': active_test}})]
    assert result == ([{'id': 2, 'active': False}] if not active_test else [])
    events = TraceStore(tmp_path).read('archive-read')
    reads = [event for event in events if event.get('event') in {'odoo.query', 'odoo.read'}]
    assert len(reads) == 2
    assert all(event.get('active_test') is active_test for event in reads)
    assert all('rows' not in event for event in events)


@pytest.mark.parametrize('kwargs', [
    {'context': {'active_test': 'false'}}, {'context': {'active_test': 0}},
    {'context': {'allowed_company_ids': [2]}}, {'context': {'sudo': True}},
    {'context': []}, {'context': None}, {'order': 'id'}, {'unknown': True},
])
def test_unsupported_search_options_fail_before_rpc(tmp_path, monkeypatch, kwargs):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: pytest.fail('无效参数不得连接 Odoo'))
    _, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'invalid-context', 'model': 'dy.expense.city.season', 'kwargs': kwargs}, tmp_path)
    assert error and error['code'] == -32602


@pytest.mark.parametrize('extra', [
    {'domain': [['company_id', '=', 7]]},
    {'fields': ['id', 'company_id']}, {'limit': 1}, {'offset': 100},
    {'order': 'id asc'}, {'kwrags': {'limit': 1}},
])
def test_top_level_search_options_are_rejected_without_read_evidence(tmp_path, monkeypatch, extra):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: pytest.fail('无效参数不得连接 Odoo'))
    result, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'misplaced-options', 'model': 'account.journal', **extra}, tmp_path)
    assert result is None
    assert error and error['code'] == -32602
    events = TraceStore(tmp_path).read('misplaced-options')
    assert not any(event.get('event') in {'odoo.query', 'odoo.read'} for event in events)
    assert not any(event.get('event') == 'tool.end' and event.get('status') == 'ok' for event in events)


def test_scoped_search_preserves_shared_records_domain_and_pagination(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    client = object.__new__(OdooReadClient)
    calls = []

    def execute(model, method, args, kwargs):
        calls.append((model, method, args, kwargs))
        return [{'id': 12, 'journal_company_ids': []}]

    monkeypatch.setattr(client, '_execute_kw', execute)
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: client)
    result, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'scoped-read', 'model': 'account.journal',
        'trace_context': {'module': 'general-ledger', 'scope_id': 'company-7'},
        'args': [[['account_structure_id', '=', 3], '|',
                  ['journal_company_ids', '=', False], ['journal_company_ids', 'in', [7]]]],
        'kwargs': {'fields': ['id', 'journal_company_ids'], 'limit': 100, 'offset': 100}}, tmp_path)
    assert error is None
    assert result == [{'id': 12, 'journal_company_ids': []}]
    assert calls == [('account.journal', 'search_read', [
        [['account_structure_id', '=', 3], '|', ['journal_company_ids', '=', False],
         ['journal_company_ids', 'in', [7]]]],
        {'fields': ['id', 'journal_company_ids'], 'limit': 100, 'offset': 100, 'order': 'id asc'})]
    reads = [event for event in TraceStore(tmp_path).read('scoped-read')
             if event.get('event') == 'odoo.read']
    assert len(reads) == 1
    assert json.loads(reads[0]['domain']) == [['account_structure_id', '=', 3], '|',
                                  ['journal_company_ids', '=', False], ['journal_company_ids', 'in', [7]]]
    assert reads[0]['offset'] == 100


@pytest.mark.parametrize('tool,operation,arguments', [
    ('dy_odoo_record_search_read', 'search_read', {
        'args': [[['company_id', '=', 1]]],
        'kwargs': {'fields': ['id', 'code'], 'limit': 20, 'offset': 0}}),
    ('dy_odoo_record_search', 'search', {'domain': [['company_id', '=', 1]]}),
    ('dy_odoo_record_read', 'record_read', {'ids': [1], 'fields': ['code']}),
    ('dy_odoo_model_fields', 'model_fields', {}),
])
def test_failed_odoo_read_records_safe_query_diagnostic(tmp_path, monkeypatch, tool, operation, arguments):
    class Client:
        def search_read(self, *args, **kwargs):
            raise OdooRPCError('远端原始内容不写入日志', category='服务端错误', request_id=41)

        search_ids = read_records = fields_get = search_read

    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(runtime, 'odoo_client', lambda workspace: Client())
    result, error = server.execute_engine_tool(tool, {
        'trace_id': 'failed-read', 'model': 'account.account', **arguments}, tmp_path)

    assert result is None and error['code'] == -32603
    events = TraceStore(tmp_path).read('failed-read')
    failed = [event for event in events if event.get('event') == 'odoo.error']
    assert len(failed) == 1
    assert failed[0]['model'] == 'account.account'
    assert failed[0]['operation'] == operation and failed[0]['tool'] == tool
    if operation == 'search_read':
        assert failed[0]['field_count'] == 2 and failed[0]['domain_term_count'] == 1
    assert not any(event.get('event') == 'odoo.read' for event in events)
    assert failed[0]['error_type'] == 'OdooRPCError'
    assert failed[0]['category'] == 'server_error' and failed[0]['request_id'] == 41
    assert '远端原始内容' not in json.dumps(events, ensure_ascii=False)


def test_search_read_traces_login_timeout(tmp_path, monkeypatch):
    def connect(workspace):
        raise OdooRPCError('Odoo JSON-RPC 请求失败', category='请求超时', request_id=1)

    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(runtime, 'odoo_client', connect)
    result, error = server.execute_engine_tool('dy_odoo_record_search_read', {
        'trace_id': 'login-timeout', 'model': 'res.currency',
        'kwargs': {'fields': ['id'], 'limit': 2}}, tmp_path)

    assert result is None and error['code'] == -32603
    events = TraceStore(tmp_path).read('login-timeout')
    failure, = [event for event in events if event['event'] == 'odoo.error']
    assert failure['category'] == 'timeout' and failure['request_id'] == 1
    assert failure['model'] == 'res.currency'
    assert not any(event['event'] == 'odoo.read' for event in events)
