"""Regression tests for Round 21 MCP / trace / project memory fixes."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from dybot.plugin_management.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.plugin_management.project_data.research_answers import DataScope, ScopeMember
from dybot.plugin_management.tracing.remote_trace import RemoteTrace, TraceMetadata, TraceUpload, TraceUploadLine
from dybot.runtime.store import Store
from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
from dybot.superpowers.engine.storage import atomic_write as engine_atomic_write
from dybot.superpowers.engine.tools.memory import _handle_memory_write
from dybot.superpowers.engine.tools.runtime import trace_odoo_query

PLUGIN_SRC = str(Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src")
if PLUGIN_SRC not in sys.path:
    sys.path.insert(0, PLUGIN_SRC)

from dybot_memory.storage import atomic_write as plugin_atomic_write


def test_append_trace_handles_db_errors_and_trace_odoo_query_handles_unknown_category(tmp_path):
    class FlakyPGTraceStore:
        def append(self, trace_id, event):
            raise OperationalError("INSERT INTO mcp_trace_events ...", {}, Exception("connection reset"))

    result = _handle_memory_write(
        "dy_memory_write",
        {"trace_id": "tr-1", "name": "profile.md", "content": "saved content", "confirmed": True},
        tmp_path, FlakyPGTraceStore(), "span-1",
    )
    assert result == {"written": True, "name": "profile.md"}
    assert (tmp_path / ".dy_superpowers" / "profile.md").read_text(encoding="utf-8") == "saved content"

    recorded = []

    class CaptureStore:
        def append(self, trace_id, event):
            recorded.append(event)

    err = OdooRPCError("rpc err")
    err.diagnostic = {"category": "未知分类", "request_id": "req-1"}
    with pytest.raises(OdooRPCError):
        with trace_odoo_query(CaptureStore(), "tr-1", {"tool": "dy_odoo_search"}):
            raise err
    assert any(ev.get("event") == "odoo.error" and ev.get("request_id") == "req-1" for ev in recorded)


@pytest.mark.parametrize("write_fn", [engine_atomic_write, plugin_atomic_write])
def test_atomic_write_cleans_up_temp_file_when_fsync_fails(tmp_path, monkeypatch, write_fn):
    target = tmp_path / "profile.md"

    def fail_fsync(fd):
        raise OSError("simulated disk full during fsync")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError, match="disk full"):
        write_fn(target, "important memory")

    assert list(tmp_path.iterdir()) == []


def test_project_memory_changes_and_remote_trace_read_bound_pagination(tmp_path, monkeypatch):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt21.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    try:
        store.add_user("alice", "pw")
        store.add_environment("env_rt21", "Env RT21", "https://odoo.example.com", "db_rt21", "admin", "secret_pw")
        store.grant_environment("alice", "env_rt21")
        with Session(store.engine) as db, db.begin():
            db.add(DataScope(id="scope-rt21", project="proj-rt21", environment_id="env_rt21"))
            db.add(ScopeMember(scope_id="scope-rt21", username="alice", can_write=True, can_restore=True))

        pm = ProjectMemory(store.engine)
        pm.register_file("scope-rt21", "decisions.md")
        pm.save("alice", "scope-rt21", "decisions.md", MemoryChange(
            request_id="req-1", expected_revision=0, expected_content=None, content="v1", confirmed=True,
        ))
        with pytest.raises(ValueError, match="limit"):
            pm.changes("alice", "scope-rt21", 0, 0)
        with pytest.raises(ValueError, match="limit"):
            pm.changes("alice", "scope-rt21", 0, 201)
        assert len(pm.changes("alice", "scope-rt21", 0, 10)["items"]) == 1

        rt = RemoteTrace(store.engine)
        rt.register("src-1", "scope-rt21", "ws", "alice", "r1", "t" * 40)
        ingested = rt.ingest("src-1", "t" * 40, TraceUpload(lines=[
            TraceUploadLine(offset=0, end=10, event=TraceMetadata(event="tool.end", trace_id="tr-1")),
        ]))
        assert ingested == {"cursor": 10}
        with pytest.raises(ValueError, match="after"):
            rt.read("alice", "src-1", "tr-1", 2**63, 50)
        with pytest.raises(ValueError, match="after"):
            rt.read("alice", "src-1", "tr-1", -1, 50)
        with pytest.raises(ValueError, match="limit"):
            rt.read("alice", "src-1", "tr-1", 0, 0)
        with pytest.raises(ValueError, match="limit"):
            rt.read("alice", "src-1", "tr-1", 0, 201)
        assert len(rt.read("alice", "src-1", "tr-1", 0, 50)["events"]) == 1
    finally:
        store.engine.dispose()
