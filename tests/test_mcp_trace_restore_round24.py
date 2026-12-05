"""Regression tests for Round 24 MCP / trace / restore fixes."""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.plugin_management.project_data.research_answers import DataScope, ResearchAnswers, ScopeMember
from dybot.plugin_management.tracing.remote_trace import RemoteTrace, TraceMetadata, TraceUpload, TraceUploadLine
from dybot.runtime.store import Environment, Store
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.mcp_gateway import MCPGateway


def _setup_store(tmp_path, monkeypatch, filename="rt24.db"):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / filename}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "pw")
    store.add_environment("env_rt24", "Env RT24", "https://odoo.example.com", "db_rt24", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt24")
    with Session(store.engine) as db, db.begin():
        db.add(DataScope(id="scope-rt24", project="proj-rt24", environment_id="env_rt24"))
        db.add(ScopeMember(scope_id="scope-rt24", username="alice", can_write=True, can_restore=True))
    return store


def test_restore_access_and_remote_trace_writes_reject_disabled_environment(tmp_path, monkeypatch):
    store = _setup_store(tmp_path, monkeypatch)
    try:
        rt = RemoteTrace(store.engine)
        rt.register("src-rt24", "scope-rt24", "ws", "alice", "r1", "t" * 40)
        gen = rt.register_generation("src-rt24", "t" * 40, "a" * 32)
        assert gen is not None
        gen_id = gen["source_id"]

        # Disable environment
        with Session(store.engine) as db, db.begin():
            db.execute(update(Environment).where(Environment.id == "env_rt24").values(active=False))

        # restore=True must be rejected on disabled environment
        with Session(store.engine) as db:
            assert ResearchAnswers._access(db, "scope-rt24", "alice", "env_rt24", restore=True) is None
            # Historical read remains allowed
            assert ResearchAnswers._access(db, "scope-rt24", "alice", "env_rt24", write=False, restore=False) is not None

        # RemoteTrace write operations must be rejected on disabled environment
        with pytest.raises(ValueError):
            rt.register("src-rt24-new", "scope-rt24", "ws", "alice", "r1", "u" * 40)
        assert rt.ingest("src-rt24", "t" * 40, TraceUpload(lines=[
            TraceUploadLine(offset=0, end=10, event=TraceMetadata(event="tool.end", trace_id="tr-disabled")),
        ])) is None
        assert rt.register_generation("src-rt24", "t" * 40, "b" * 32) is None
        assert rt.set_unavailable(gen_id, "t" * 40, True) is None
    finally:
        store.engine.dispose()


def test_mcp_gateway_records_http_trace_for_non_json_500_and_empty_error_responses(tmp_path, monkeypatch):
    store = _setup_store(tmp_path, monkeypatch, filename="rt24_gw.db")
    try:
        mcp_trace = MCPTrace(store.engine)
        gw = MCPGateway(
            identify=lambda *a: None, catalog=None, resolve_plugin=None,
            scope_for_environment=None, trace=mcp_trace,
        )
        req_500 = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"dy_demo","arguments":{"trace_id":"tr-500"}}}'
        gw._record_http_trace(
            req_500, b"Internal Server Error", 500,
            SimpleNamespace(username="alice"), "env_rt24", "scope-rt24", 33,
        )
        events_500 = mcp_trace.read("alice", "env_rt24", "scope-rt24", "tr-500", exact_context=True)
        assert len(events_500) == 1
        assert events_500[0]["event"] == "http.tool_call"
        assert events_500[0]["status"] == "error"
        assert events_500[0]["error_code"] == 500
        assert events_500[0]["tool"] == "dy_demo"

        req_empty = b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"dy_demo","arguments":{"trace_id":"tr-502"}}}'
        gw._record_http_trace(
            req_empty, b"", 502,
            SimpleNamespace(username="alice"), "env_rt24", "scope-rt24", 19,
        )
        events_502 = mcp_trace.read("alice", "env_rt24", "scope-rt24", "tr-502", exact_context=True)
        assert len(events_502) == 1
        assert events_502[0]["status"] == "error"
        assert events_502[0]["error_code"] == 502
    finally:
        store.engine.dispose()
