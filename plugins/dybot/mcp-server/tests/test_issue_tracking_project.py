"""项目平台查询独立于 HRP 连接，且审计中不保留业务返回行。"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

import server
from dybot.superpowers.engine.tools import TOOL_REGISTRY
from dybot.superpowers.engine.tools.issue_tracking import resolve_module_owners
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore
from mcp_helpers import call_tool
from template_qa_helpers import make_report


def test_module_owners_are_resolved_from_bot_project_lines(tmp_path):
    calls = []

    def search(model, domain, fields, suffix):
        calls.append((model, domain, fields))
        if model == 'issue.tracking.project':
            return [{'id': 471, 'name': '项目', 'line_module_ids': [2295, 2296]}]
        return [
            {'id': 2295, 'module_id': [67, '总账'], 'person_in_charge_id': [260, '张卫']},
            {'id': 2296, 'module_id': [4, '费用报销'], 'person_in_charge_id': [321, '刘媛']},
        ]

    owners = resolve_module_owners(tmp_path, 'bot-id', ['general-ledger', 'expense'],
                                   'owner-trace', TraceStore(tmp_path), search_read=search)
    assert owners == {'general-ledger': '张卫', 'expense': '刘媛'}
    assert calls == [
        ('issue.tracking.project', [['bot_ids.bot_id', '=', 'bot-id']],
         ['id', 'name', 'line_module_ids']),
        ('issue.tracking.project.module', [['id', 'in', [2295, 2296]]],
         ['id', 'module_id', 'person_in_charge_id']),
    ]


@pytest.mark.parametrize('projects, message', [([], '不存在'), ([{}, {}], '不唯一')])
def test_module_owner_lookup_requires_one_project(tmp_path, projects, message):
    def search(model, domain, fields, suffix):
        return projects

    with pytest.raises(ValueError, match=message):
        resolve_module_owners(tmp_path, 'bot-id', ['expense'], 'owner-trace',
                              TraceStore(tmp_path), search_read=search)


def _rpc_server(*, fail_query=False, error_name='odoo.exceptions.AccessError', login_result=23):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(body)
            params = body['params']
            if params['service'] == 'common':
                result = login_result
            else:
                assert params['method'] == 'execute_kw'
                if fail_query:
                    payload = json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'error': {
                        'message': 'remote-error-secret', 'data': {'name': error_name},
                    }}).encode()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                model, method, args, kwargs = params['args'][3:]
                assert method == 'search_read'
                assert model == 'issue.tracking.project.module'
                result = [{'id': 19, 'name': 'PROJECT_RETURN_SECRET', 'email': 'PERSONAL_RETURN_SECRET'}]
                calls[-1]['query'] = {'model': model, 'method': method, 'args': args, 'kwargs': kwargs}
            payload = json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': result}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread, calls


def test_issue_project_read_uses_isolated_jsonrpc_credentials_and_query(tmp_path, monkeypatch):
    httpd, thread, calls = _rpc_server()
    issue_workspace = tmp_path / 'project'
    issue_workspace.mkdir()
    (issue_workspace / '.env').write_text(
        f'ISSUE_TRACKING_URL=http://127.0.0.1:{httpd.server_port}\n'
        'ISSUE_TRACKING_DB_NAME=issue-db\nISSUE_TRACKING_USER=issue-user\n'
        'ISSUE_TRACKING_PASSWORD=issue-password-secret\n', encoding='utf-8')
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    for key in ('ISSUE_TRACKING_URL', 'ISSUE_TRACKING_DB_NAME', 'ISSUE_TRACKING_USER', 'ISSUE_TRACKING_PASSWORD'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('APP_URL', 'http://hrp.invalid')
    monkeypatch.setenv('DB_NAME', 'hrp-db')
    monkeypatch.setenv('APP_USER', 'hrp-user')
    monkeypatch.setenv('APP_PASSWORD', 'hrp-password-secret')
    monkeypatch.setenv('ISSUE_TRACKING_PASSWORD', 'issue-password-from-process')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    server.load_workspace_env(issue_workspace)

    from dybot.superpowers.engine.tools import issue_tracking
    real_client = issue_tracking.OdooReadClient
    closed = []

    class ObservedClient(real_client):
        def close(self):
            closed.append(True)
            super().close()

    monkeypatch.setattr(issue_tracking, 'OdooReadClient', ObservedClient)

    try:
        response = call_tool('issue_platform_search_read', {
            'trace_id': 'issue-project-read',
            'model_name': 'issue.tracking.project.module',
            'domain': [['email', '=', 'person@example.invalid']],
            'fields': ['name', 'email'], 'limit': 7, 'offset': 14,
        }, issue_workspace)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)

    assert 'error' not in response
    result = json.loads(response['result']['content'][0]['text'])
    assert result == [{'id': 19, 'name': 'PROJECT_RETURN_SECRET', 'email': 'PERSONAL_RETURN_SECRET'}]
    login = calls[0]['params']['args']
    assert login == ['issue-db', 'issue-user', 'issue-password-from-process']
    assert closed == [True]
    assert calls[1]['query'] == {
        'model': 'issue.tracking.project.module', 'method': 'search_read',
        'args': [[['email', '=', 'person@example.invalid']]],
        'kwargs': {'fields': ['name', 'email'], 'limit': 7, 'offset': 14,
                   'order': 'id asc', 'context': {'lang': 'zh_CN'}},
    }
    events = TraceStore(issue_workspace).read('issue-project-read')
    assert [event['event'] for event in events if event['event'].startswith('issue_tracking.')] == [
        'issue_tracking.query', 'issue_tracking.read']
    serialized_trace = json.dumps(events)
    assert 'PROJECT_RETURN_SECRET' not in serialized_trace
    assert 'PERSONAL_RETURN_SECRET' not in serialized_trace
    assert 'person@example.invalid' not in serialized_trace
    assert 'issue-password-secret' not in serialized_trace
    assert 'hrp-password-secret' not in serialized_trace
    assert not (issue_workspace / '.dy_superpowers').exists()


def test_issue_platform_failure_is_sanitized_and_does_not_clear_hrp_client(tmp_path, monkeypatch):
    httpd, thread, calls = _rpc_server(fail_query=True)
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    monkeypatch.setenv('ISSUE_TRACKING_URL', f'http://127.0.0.1:{httpd.server_port}')
    monkeypatch.setenv('ISSUE_TRACKING_DB_NAME', 'issue-db')
    monkeypatch.setenv('ISSUE_TRACKING_USER', 'issue-user')
    monkeypatch.setenv('ISSUE_TRACKING_PASSWORD', 'issue-password-secret')
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    from dybot.superpowers.engine.tools import runtime
    from dybot.superpowers.engine.tools import issue_tracking
    real_client = issue_tracking.OdooReadClient
    closed = []

    class ObservedClient(real_client):
        def close(self):
            closed.append(True)
            super().close()

    monkeypatch.setattr(issue_tracking, 'OdooReadClient', ObservedClient)
    sentinel = (tmp_path, object(), object())
    monkeypatch.setattr(runtime, '_odoo_cached', sentinel)

    try:
        response = call_tool('issue_platform_search_read', {
            'trace_id': 'issue-access-denied', 'fields': ['name'],
            'model_name': 'issue.tracking.project',
        }, tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)

    assert response['error']['code'] == -32603
    assert '权限拒绝' in response['error']['message']
    assert '不盲目重试' in response['error']['message']
    assert 'remote-error-secret' not in json.dumps(response)
    assert closed == [True]
    assert runtime._odoo_cached is sentinel
    assert calls[0]['params']['args'] == ['issue-db', 'issue-user', 'issue-password-secret']
    assert len(calls) == 2
    trace = json.dumps(TraceStore(tmp_path).read('issue-access-denied'))
    assert 'remote-error-secret' not in trace


def test_issue_project_tool_is_discoverable_without_issue_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    for key in ('ISSUE_TRACKING_URL', 'ISSUE_TRACKING_DB_NAME', 'ISSUE_TRACKING_USER', 'ISSUE_TRACKING_PASSWORD'):
        monkeypatch.delenv(key, raising=False)

    assert 'issue_platform_search_read' in TOOL_REGISTRY
    response = call_tool('issue_platform_search_read', {
        'trace_id': 'issue-config-missing', 'model_name': 'issue.tracking.project', 'fields': ['name'],
    }, tmp_path)
    assert response['error'] == {'code': -32602, 'message': '缺少项目平台连接配置: ISSUE_TRACKING_URL, ISSUE_TRACKING_DB_NAME, ISSUE_TRACKING_USER, ISSUE_TRACKING_PASSWORD'}


@pytest.mark.parametrize('arguments', [
    {'model_name': 'issue.tracking.project'}, {'model_name': 'issue.tracking.project', 'fields': []},
    {'model_name': 'issue.tracking.project', 'fields': ['name'], 'limit': 0},
    {'model_name': 'issue.tracking.project', 'fields': ['name'], 'offset': -1},
    {'model_name': 'bad model', 'fields': ['name']},
])
def test_issue_project_tool_rejects_invalid_or_arbitrary_model_arguments(tmp_path, monkeypatch, arguments):
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    response = call_tool('issue_platform_search_read', {
        'trace_id': 'issue-invalid', **arguments,
    }, tmp_path)

    assert response['error']['code'] == -32602


@pytest.mark.parametrize('domain', [
    [], [['bot_ids.bot_id', '=', 'bot-test']], [['id', 'in', [1, 2]]],
    ['|', ['name', '=', '甲'], ['name', '=', '乙']], ['!', ['active', '=', False]],
])
def test_issue_domain_schema_accepts_real_condition_arrays(domain):
    from jsonschema import Draft202012Validator
    schema = TOOL_REGISTRY['issue_platform_search_read'][1]
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate({
        'trace_id': 'domain-schema', 'model_name': 'issue.tracking.project',
        'fields': ['id'], 'domain': domain,
    })


@pytest.mark.parametrize('domain', [
    ['["id", "=", 1]'], [['id', '=']], [['id', '=', 1, 'extra']],
    [[None, '=', 1]], [['id', None, 1]], ['secret-invalid-token'],
])
def test_issue_domain_rejects_invalid_conditions_before_connection(tmp_path, monkeypatch, domain):
    from dybot.superpowers.engine.tools import issue_tracking
    def unexpected_connection(*args, **kwargs):
        pytest.fail('非法过滤条件不得读取连接或发起请求')
    monkeypatch.setattr(issue_tracking.OdooSettings, 'from_environment', unexpected_connection)
    response = call_tool('issue_platform_search_read', {
        'trace_id': 'invalid-domain', 'model_name': 'issue.tracking.project',
        'fields': ['id'], 'domain': domain,
    }, tmp_path)
    assert response['error']['code'] == -32602
    assert 'secret-invalid-token' not in json.dumps(response)


@pytest.mark.parametrize('error_name,login_result,category', [
    ('odoo.exceptions.AccessDenied', 23, '认证拒绝'),
    ('odoo.exceptions.ValidationError', 23, '业务校验失败'),
    ('unknown.remote.secret', 23, '服务端错误'),
    ('odoo.exceptions.AccessError', False, '认证拒绝'),
])
def test_issue_error_categories_are_safe(tmp_path, monkeypatch, error_name, login_result, category):
    httpd, thread, _ = _rpc_server(fail_query=True, error_name=error_name, login_result=login_result)
    for key, value in {
        'ISSUE_TRACKING_URL': f'http://127.0.0.1:{httpd.server_port}',
        'ISSUE_TRACKING_DB_NAME': 'issue-db', 'ISSUE_TRACKING_USER': 'issue-user',
        'ISSUE_TRACKING_PASSWORD': 'issue-password-secret', 'CODEX_HOME': str(tmp_path / 'codex'),
    }.items():
        monkeypatch.setenv(key, value)
    try:
        response = call_tool('issue_platform_search_read', {
            'trace_id': 'safe-category', 'model_name': 'issue.tracking.project', 'fields': ['id'],
        }, tmp_path)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)
    assert response['error']['code'] == -32603
    assert category in response['error']['message']
    serialized = json.dumps(response) + json.dumps(TraceStore(tmp_path).read('safe-category'))
    for secret in ['remote-error-secret', 'unknown.remote.secret', 'issue-password-secret']:
        assert secret not in serialized


@pytest.mark.parametrize('failure,category,retry_hint', [
    ('timeout', '请求超时', '可有限重试'),
    ('connection', '连接失败', '不盲目重试'),
])
def test_issue_transport_errors_are_classified_without_credentials(tmp_path, monkeypatch, failure, category, retry_hint):
    import requests
    for key, value in {
        'ISSUE_TRACKING_URL': 'https://issue.example.invalid', 'ISSUE_TRACKING_DB_NAME': 'issue-db',
        'ISSUE_TRACKING_USER': 'issue-user', 'ISSUE_TRACKING_PASSWORD': 'secret-password',
        'CODEX_HOME': str(tmp_path / 'codex'),
    }.items():
        monkeypatch.setenv(key, value)
    def failed_post(*args, **kwargs):
        error = requests.exceptions.Timeout if failure == 'timeout' else requests.exceptions.ConnectionError
        raise error('secret-password https://issue.example.invalid')
    monkeypatch.setattr(requests.Session, 'post', failed_post)
    response = call_tool('issue_platform_search_read', {
        'trace_id': 'transport-error', 'model_name': 'issue.tracking.project', 'fields': ['id'],
    }, tmp_path)
    assert category in response['error']['message']
    assert retry_hint in response['error']['message']
    serialized = json.dumps(response) + json.dumps(TraceStore(tmp_path).read('transport-error'))
    assert 'secret-password' not in serialized
    assert 'issue.example.invalid' not in serialized


@pytest.mark.parametrize('url', ['http://user:password@localhost:8069',
                                 'http://localhost:8069?token=secret',
                                 'file:///tmp/odoo'])
def test_issue_project_connection_rejects_credentialed_or_non_http_endpoint(monkeypatch, url):
    monkeypatch.setattr(os, 'environ', dict(os.environ))
    monkeypatch.setenv('ISSUE_TRACKING_URL', url)
    monkeypatch.setenv('ISSUE_TRACKING_DB_NAME', 'issue-db')
    monkeypatch.setenv('ISSUE_TRACKING_USER', 'issue-user')
    monkeypatch.setenv('ISSUE_TRACKING_PASSWORD', 'issue-password')

    with pytest.raises(ToolRequestError) as error:
        server.dispatch_tool('issue_platform_search_read', {
            'trace_id': 'issue-invalid-endpoint', 'model_name': 'issue.tracking.project', 'fields': ['name'],
        }, Path.cwd(), TraceStore(Path.cwd()), 'span-invalid')
    assert error.value.code == -32602


def test_issue_platform_trace_is_not_hrp_inspection_odoo_evidence(tmp_path, monkeypatch):
    for key, value in {'APP_URL': 'https://hrp.example.invalid', 'DB_NAME': 'hrp-db',
                       'APP_USER': 'hrp-user', 'APP_PASSWORD': 'hrp-password'}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    report = make_report(tmp_path)
    record = report['records'][0]
    record['evidence_refs'].append({
        'kind': 'odoo', 'reference': 'odoo://issue.tracking.project',
        'trace_id': 'issue-not-odoo-evidence', 'model': 'issue.tracking.project',
    })
    record['requirements'][0]['evidence_refs'].append(record['evidence_refs'][-1])
    TraceStore(tmp_path).append('issue-not-odoo-evidence', {
        'event': 'issue_tracking.read', 'operation': 'search_read', 'status': 'ok',
        'tool': 'issue_platform_search_read', 'model': 'issue.tracking.project',
        'result_count': 1, 'span_id': 'issue-span',
    })

    result, error = server.execute_engine_tool('dy_inspection_validate', {
        'trace_id': 'reject-issue-evidence', 'report': report,
    }, tmp_path)

    assert error is None
    assert not result['valid']
    assert any('证据未匹配' in item['message'] for item in result['errors'])
