"""只读查询从服务端取得中文标签，不改变编码或公司筛选。"""
import pytest

from dybot.superpowers.engine.odoo_jsonrpc import OdooReadClient, OdooSettings


@pytest.mark.parametrize('method', ['search_read', 'read', 'fields_get'])
@pytest.mark.parametrize('context', [None, {'active_test': False}, {'view_company': True}])
def test_read_rpc_requests_chinese_without_mutating_caller_context(method, context, monkeypatch):
    monkeypatch.setenv('APP_URL', 'http://localhost:8069')
    client = object.__new__(OdooReadClient)
    client.settings = OdooSettings('http://localhost:8069', 'test', 'user', 'password')
    client.uid = 1
    calls = []
    client._rpc = lambda service, operation, args: calls.append(args) or []
    options = {} if context is None else {'context': context.copy()}
    original = {} if context is None else {'context': context.copy()}
    client._execute_kw('x.configuration', method, [[]], options)
    sent = calls[0][-1]
    assert sent['context'] == {'lang': 'zh_CN', **(context or {})}
    assert calls[0][-2] == [[]]
    assert options == original
