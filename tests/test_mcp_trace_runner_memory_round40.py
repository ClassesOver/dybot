"""Regression tests for Round 40 fixes across MCP gateway buffering, Store auth/issue,
E2E conftest fixtures, WorkspaceMemory bounds/UTF-8, and AuditedOdoo tracing.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from dybot.runtime.store import RequestConflict, Store
from dybot.superpowers.engine.memory import MAX_MEMORY_CONTENT_BYTES, WorkspaceMemory as EngineWorkspaceMemory
from dybot.superpowers.engine.tools.runtime import AuditedOdoo
from dybot.superpowers.engine.trace import TraceStore
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.catalog import Catalog
from dybot.tools.mcp_gateway import MAX_TRACE_CAPTURE_BYTES, MCPGateway


def _load_plugin_memory():
    plugin_src = str(Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src")
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    from dybot_memory.memory import WorkspaceMemory as PluginWorkspaceMemory
    return PluginWorkspaceMemory


def _init_store(tmp_path: Path, name: str = "round40.db") -> Store:
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / name}"
    previous = os.environ.get("DYBOT_DATABASE_URL")
    os.environ["DYBOT_DATABASE_URL"] = url
    try:
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
    finally:
        if previous is None:
            os.environ.pop("DYBOT_DATABASE_URL", None)
        else:
            os.environ["DYBOT_DATABASE_URL"] = previous
    return Store(url)


def test_mcp_gateway_caps_trace_body_buffering_and_handles_large_200_response(tmp_path: Path):
    store = _init_store(tmp_path, "gw_r40.db")
    try:
        store.add_user("alice", "pw")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW")
        store.grant_environment("alice", "env1")
        trace = MCPTrace(store.engine)
        gw = MCPGateway(
            identify=store.identify,
            catalog=Catalog(store.engine),
            scope_for_environment=lambda u, e: None,
            trace=trace,
        )

        req_payload = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "big_tool", "arguments": {"trace_id": "tr-big-resp"}},
        }).encode()
        big_resp_chunk = b"x" * (MAX_TRACE_CAPTURE_BYTES + 128 * 1024)
        captured_sizes = []

        orig_record = gw._record_http_trace

        def spy_record(req_b, resp_b, status, cred, env_id, scope_id, dur, *, response_truncated=False):
            captured_sizes.append((len(req_b), len(resp_b), response_truncated))
            return orig_record(req_b, resp_b, status, cred, env_id, scope_id, dur, response_truncated=response_truncated)

        gw._record_http_trace = spy_record

        async def fake_app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": big_resp_chunk, "more_body": False})

        gw.app = fake_app
        cred = SimpleNamespace(username="alice")

        async def run():
            sent = []
            called = False

            async def receive():
                nonlocal called
                if not called:
                    called = True
                    return {"type": "http.request", "body": req_payload, "more_body": False}
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(msg):
                sent.append(msg)

            await gw._call_with_trace({"type": "http", "method": "POST"}, receive, send, cred, "env1", None)

        asyncio.run(run())
        assert captured_sizes == [(len(req_payload), MAX_TRACE_CAPTURE_BYTES, True)]
        events = trace.read("alice", "env1", None, "tr-big-resp")
        assert len(events) == 1
        assert events[0]["status"] == "ok"
    finally:
        store.engine.dispose()


def test_store_issue_blocks_disabled_users_and_non_positive_lifetime_and_start_check_oracle(tmp_path: Path):
    store = _init_store(tmp_path, "store_r40.db")
    try:
        store.add_user("alice", "alice-pw")
        store.add_user("disabled_user", "disabled-pw")
        store.disable_user("disabled_user")
        store.add_environment("env-a", "Env A", "https://odoo.example.com", "db_a", "admin", "PW")
        store.add_environment("env-secret", "Env Secret", "https://odoo.example.com", "db_s", "admin", "PW")
        store.grant_environment("alice", "env-a")

        with pytest.raises(PermissionError):
            store.issue("disabled_user", "mcp")
        with pytest.raises(PermissionError):
            store.issue("nonexistent_user", "web")
        with pytest.raises(ValueError, match="positive"):
            store.issue("alice", "mcp", lifetime=0)
        with pytest.raises(ValueError, match="positive"):
            store.issue("alice", "mcp", lifetime=-10)

        assert store.authenticate("alice\x00", "alice-pw") is False
        assert store.get_run("alice", "run\x00id") is None

        # start_check must raise RequestConflict identically for existing vs nonexistent foreign env when request_id is reused
        store.start_check("alice", "env-a", "req-r40")
        for probe_env in ("env-secret", "env-does-not-exist"):
            with pytest.raises(RequestConflict):
                store.start_check("alice", probe_env, "req-r40")
    finally:
        store.engine.dispose()


def test_workspace_memory_size_limit_and_non_utf8_read_in_both_copies(tmp_path: Path):
    PluginWorkspaceMemory = _load_plugin_memory()
    for label, cls in (("engine", EngineWorkspaceMemory), ("plugin", PluginWorkspaceMemory)):
        ws = tmp_path / f"wm_{label}"
        ws.mkdir()
        wm = cls(ws)
        with pytest.raises(ValueError, match="256 KiB"):
            wm.write("preferences.md", "a" * (MAX_MEMORY_CONTENT_BYTES + 1), confirmed=True)

        mem_dir = ws / ".dy_superpowers"
        mem_dir.mkdir(parents=True, exist_ok=True)
        (mem_dir / "preferences.md").write_bytes(b"\xff\xfe\x80invalid-utf8")
        with pytest.raises(ValueError, match="UTF-8"):
            wm.read("preferences.md")


def test_audited_odoo_search_read_records_error_even_for_non_sequence_args(tmp_path: Path):
    ws = tmp_path / "ws_odoo"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    class FakeClient:
        def search_read(self, model, domain, fields, limit, offset=0, **kwargs):
            raise TypeError("fields must be a list")

    audited = AuditedOdoo(lambda: FakeClient(), store, {"trace_id": "tr-odoo-r40"}, "dy_odoo_search_read", "sp-1")
    with pytest.raises(TypeError):
        audited.search_read("res.partner", None, None, 10)  # type: ignore[arg-type]
    events = store.read("tr-odoo-r40")
    assert [e["event"] for e in events] == ["odoo.query", "odoo.error"]
