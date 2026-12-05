"""Regression tests for Round 25 MCP / trace audit fixes."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from dybot.runtime.store import Store
from dybot.superpowers.engine.tools.memory import _handle_trace_event
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.mcp_gateway import MCPGateway
from dybot.tools.mcp_proxy import MCPProxy


def _setup_store(tmp_path, monkeypatch, filename="rt25.db"):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / filename}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "pw")
    store.add_environment("env_rt25", "Env RT25", "https://odoo.example.com", "db_rt25", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt25")
    return store


def test_mcp_gateway_records_500_trace_when_app_raises_unhandled_exception(tmp_path, monkeypatch):
    store = _setup_store(tmp_path, monkeypatch)
    try:
        mcp_trace = MCPTrace(store.engine)
        gw = MCPGateway(
            identify=lambda *a: None, catalog=None, resolve_plugin=None,
            scope_for_environment=None, trace=mcp_trace,
        )

        async def crashing_app(scope, receive, send):
            await receive()
            raise RuntimeError("boom inside MCP app")

        gw.app = crashing_app
        req_body = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"dy_crash","arguments":{"trace_id":"tr-crash"}}}'
        sent_state = {"done": False}

        async def fake_receive():
            if not sent_state["done"]:
                sent_state["done"] = True
                return {"type": "http.request", "body": req_body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def fake_send(msg):
            pass

        async def run():
            with pytest.raises(RuntimeError, match="boom inside MCP app"):
                await gw._call_with_trace(
                    {"type": "http", "method": "POST"}, fake_receive, fake_send,
                    SimpleNamespace(username="alice"), "env_rt25", None,
                )

        asyncio.run(run())
        events = mcp_trace.read("alice", "env_rt25", None, "tr-crash", exact_context=True)
        assert len(events) == 1
        assert events[0]["event"] == "http.tool_call"
        assert events[0]["tool"] == "dy_crash"
        assert events[0]["status"] == "error"
        assert events[0]["error_code"] == 500
    finally:
        store.engine.dispose()


def test_mcp_proxy_records_traces_and_call_logs_on_404_and_503():
    proxy_traces = []
    proxy_calls = []

    class DummyCatalog:
        def record_call(self, **kwargs):
            proxy_calls.append(kwargs)

    proxy = MCPProxy(DummyCatalog(), call_trace=lambda *args: proxy_traces.append(args))
    binding = SimpleNamespace(id="bind-1", service_id="svc-1", environment_id="env_rt25", revision=1)
    upstream = SimpleNamespace(endpoint="https://upstream.example.com/mcp", token_ref="NONEXISTENT_TOKEN_RT25")
    cred = SimpleNamespace(username="alice", digest="d" * 64, expires_at=None)

    async def run_proxy(headers, body):
        delivered = {"done": False}

        async def recv():
            if not delivered["done"]:
                delivered["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        responses = []

        async def snd(msg):
            responses.append(msg)

        scope = {
            "type": "http", "method": "POST", "path": "/mcp",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
        await proxy.relay(scope, recv, snd, cred, binding, upstream)
        return responses[0]["status"]

    body = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"ext_tool","arguments":{"trace_id":"tr-p404"}}}'
    assert asyncio.run(run_proxy({"mcp-session-id": "bad-session"}, body)) == 404
    assert len(proxy_calls) == 1 and proxy_calls[0]["status_code"] == 404
    assert len(proxy_traces) == 1 and proxy_traces[0][2:5] == ("ext_tool", "tr-p404", 404)

    proxy_calls.clear()
    proxy_traces.clear()
    body_503 = b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ext_tool","arguments":{"trace_id":"tr-p503"}}}'
    assert asyncio.run(run_proxy({}, body_503)) == 503
    assert len(proxy_calls) == 1 and proxy_calls[0]["status_code"] == 503 and proxy_calls[0]["tool_name"] == "ext_tool"
    assert len(proxy_traces) == 1 and proxy_traces[0][2:5] == ("ext_tool", "tr-p503", 503)


@pytest.mark.parametrize("reserved_event", ["trace.start", "tool.result", "odoo.error", "http.tool_call"])
def test_handle_trace_event_rejects_reserved_server_events(tmp_path, reserved_event):
    class DummyStore:
        def append(self, trace_id, event):
            raise AssertionError("Reserved server event must not be stored")

    with pytest.raises(ToolRequestError) as exc_info:
        _handle_trace_event(
            "dy_trace_event",
            {"trace_id": "tr-forge", "event": {"event": reserved_event, "business_description": "spoofed"}},
            tmp_path, DummyStore(), "span-1",
        )
    assert exc_info.value.code == -32602
