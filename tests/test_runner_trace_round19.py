"""Regression tests for Round 19 MCP/trace fixes."""

from __future__ import annotations

import os
import pytest
from sqlalchemy.orm import Session

import dybot.superpowers.runtime as sp_runtime
from dybot.runtime.store import Base, Store
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.catalog import Binding, Catalog, Category, Service


def _make_store(tmp_path):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt19.db'}"
    store = Store(url)
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "pw")
    store.add_environment("env_rt19", "Env RT19", "https://odoo.example.com", "db_rt19", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt19")
    return store


def test_mcp_trace_read_bounds_after_and_limit(tmp_path):
    store = _make_store(tmp_path)
    try:
        trace = MCPTrace(store.engine)
        trace.record_http_call("alice", "env_rt19", None, "tr-bounds", "odoo_search", "ok", 10)

        with pytest.raises(ValueError, match="after"):
            trace.read("alice", "env_rt19", None, "tr-bounds", after=2**63)
        with pytest.raises(ValueError, match="after"):
            trace.read("alice", "env_rt19", None, "tr-bounds", after=-1)
        with pytest.raises(ValueError, match="limit"):
            trace.read("alice", "env_rt19", None, "tr-bounds", limit=0)
        with pytest.raises(ValueError, match="limit"):
            trace.read("alice", "env_rt19", None, "tr-bounds", limit=1001)

        events = trace.read("alice", "env_rt19", None, "tr-bounds", after=0, limit=200)
        assert len(events) == 1
    finally:
        store.engine.dispose()


def test_execute_tool_preserves_result_and_attempts_tool_end_when_trace_append_fails(monkeypatch):
    seen = []

    class FlakyEndStore:
        def append(self, trace_id, event):
            seen.append(event.get("event"))
            if event.get("event") in ("tool.error", "tool.end"):
                raise RuntimeError("transient trace failure")

    monkeypatch.setattr(sp_runtime, "dispatch_tool", lambda *args, **kwargs: {"ok": True, "records": 3})
    result, error = sp_runtime.execute_tool("dy_demo", {"trace_id": "tr-demo-ok"}, "/tmp", FlakyEndStore())
    assert result == {"ok": True, "records": 3}
    assert error is None
    assert seen == ["tool.start", "tool.result", "tool.end"]

    seen.clear()

    def failing_dispatch(*args, **kwargs):
        raise ValueError("boom")

    monkeypatch.setattr(sp_runtime, "dispatch_tool", failing_dispatch)
    result2, error2 = sp_runtime.execute_tool("dy_demo", {"trace_id": "tr-demo-err"}, "/tmp", FlakyEndStore())
    assert result2 is None
    assert error2 == {"code": -32603, "message": "tool execution failed"}
    assert seen == ["tool.start", "tool.error", "tool.end"]


def test_catalog_calls_and_list_enforce_user_active(tmp_path):
    store = _make_store(tmp_path)
    try:
        with Session(store.engine) as db, db.begin():
            db.add(Category(id="core", name="Core", position=1))
            db.add(Service(id="environment-check", name="Env Check", source="builtin", category_id="core"))
        catalog = Catalog(store.engine)
        catalog.bind("bind-rt19", "environment-check", "env_rt19")
        with Session(store.engine) as db:
            binding = db.get(Binding, "bind-rt19")
            db.expunge(binding)
        catalog.record_call(
            binding=binding, username="alice", plugin_version=None,
            http_method="POST", rpc_method="tools/call", tool_name="check",
            status_code=200, duration_ms=15,
        )

        assert len(catalog.calls("alice", "bind-rt19")) == 1
        assert len(catalog.list("alice")) == 1

        store.disable_user("alice")
        assert catalog.calls("alice", "bind-rt19") is None
        assert catalog.list("alice") == []
        assert catalog.upstream_binding_for_audit("alice", "bind-rt19") is None
    finally:
        store.engine.dispose()
