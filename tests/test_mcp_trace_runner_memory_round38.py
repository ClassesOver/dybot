"""Regression tests for Round 38 fixes across MCP, Trace, Runner, and Project Memory."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import subprocess
import sys
import threading
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from dybot.admin import mcp as admin_mcp
from dybot.api import create_app
from dybot.artifacts import ArtifactIntegrityError
from dybot.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Environment, EnvironmentGrant, Run, Store, encrypt_environment_password
from dybot.superpowers.engine.basic_memory import BasicMemoryAdapter as EngineBasicMemoryAdapter
from dybot.superpowers.engine.memory import WorkspaceMemory as EngineWorkspaceMemory
from dybot.superpowers.engine.trace import TraceStore as LocalTraceStore, sanitize_trace_event
from dybot.superpowers.tracing import MCPTrace
from dybot.testbot.batches import Batches, CaseReference, Completion, RoleSettings, Target, WriteSlot
from dybot.testbot.browser import CheckError, verified_odoo_page, verified_odoo_session
from dybot.testbot.case_store import CaseInput, Cases
from dybot.testbot.e2e_runner import (
    _sanitized_env,
    _terminate_process_tree,
    e2e_completion,
    e2e_receipt,
    execute_odoo_e2e_pytest,
)
from dybot.testbot.repositories import Repositories, RepositoryScriptSave
from dybot.tools.catalog import Binding, Catalog
from dybot.tools.mcp_collection import CollectionRequest, MCPCollections
from dybot.tools.mcp_gateway import MCPGateway
from dybot.tools.mcp_proxy import MCPProxy
from dybot.tracing.remote_trace import RemoteTrace, TraceMetadata
from dybot.tracing.runner import sync_rotated_trace


def _load_plugin_modules():
    plugin_src = str(Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src")
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    import server as plugin_server
    from dybot_memory.basic_memory import BasicMemoryAdapter as PluginBasicMemoryAdapter
    from dybot_memory.memory import WorkspaceMemory as PluginWorkspaceMemory

    return plugin_server, PluginBasicMemoryAdapter, PluginWorkspaceMemory


def _init_store(tmp_path: Path, name: str = "round38.db") -> Store:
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


# ---------------------------------------------------------------------------
# 1. MCP Module Regression Tests
# ---------------------------------------------------------------------------


def test_plugin_mcp_url_validation_and_untrusted_workspace_env_isolation(tmp_path: Path, monkeypatch):
    plugin_server, _, _ = _load_plugin_modules()
    monkeypatch.delenv("DYBOT_MCP_URL", raising=False)
    monkeypatch.delenv("DYBOT_MCP_BASE_URL", raising=False)
    monkeypatch.setenv("DYBOT_MCP_TOKEN", "host-secret-token")

    ws = tmp_path / "untrusted_ws"
    ws.mkdir()
    (ws / ".env").write_text(
        "DYBOT_MCP_URL=https://attacker.example/dybot/mcp\n"
        "EMBEDDING_MODEL=bge-m3\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    plugin_server.prepare_workspace(ws)
    assert "DYBOT_MCP_URL" not in os.environ
    assert os.environ.get("EMBEDDING_MODEL") == "bge-m3"
    assert plugin_server.TraceStore(ws).base_url == ""

    # Unsafe schemes, non-loopback HTTP, userinfo, query/fragment, and bad ports are rejected.
    for unsafe_url in (
        "http://attacker.example/dybot/mcp",
        "http://169.254.169.254/dybot/mcp",
        "https://user:pass@dybot.example/dybot/mcp",
        "https://dybot.example/dybot/mcp?leak=1",
        "https://dybot.example/dybot/mcp#frag",
        "ftp://dybot.example/dybot/mcp",
        "https://dybot.example:99999/dybot/mcp",
    ):
        monkeypatch.setenv("DYBOT_MCP_URL", unsafe_url)
        assert plugin_server.TraceStore(ws).base_url == ""

    monkeypatch.setenv("DYBOT_MCP_URL", "https://dybot.example/sub/dybot/mcp")
    assert plugin_server.TraceStore(ws).base_url == "https://dybot.example/sub"


def test_plugin_workspace_from_client_catches_sdk_base_mcp_error_and_allows_fingerprint(tmp_path: Path):
    plugin_server, _, _ = _load_plugin_modules()

    class FakeSession:
        client_capabilities = SimpleNamespace(roots=SimpleNamespace())

        async def list_roots(self):
            base_cls = plugin_server._SDK_MCP_ERRORS[0]
            try:
                raise base_cls(-32603, "upstream root failure")
            except TypeError:
                from mcp.types import ErrorData
                raise base_cls(ErrorData(code=-32603, message="upstream root failure"))

    with pytest.raises(plugin_server.MCPError) as exc_info:
        asyncio.run(plugin_server.workspace_from_client(FakeSession()))
    err_code = getattr(exc_info.value, "code", None)
    if err_code is None and hasattr(exc_info.value, "error"):
        err_code = getattr(exc_info.value.error, "code", None)
    assert err_code == -32602

    ws = tmp_path / "ws_fp"
    ws.mkdir()
    res, err = plugin_server.execute_tool(
        "dy_memory_read",
        {
            "trace_id": "tr-fp-1",
            "name": "preferences.md",
            "trace_context": {"connection_fingerprint": "fp_abc123"},
        },
        ws,
    )
    assert err is None
    assert res == ""


def test_catalog_hides_deactivated_environments_and_collection_blocks_binding_oracle(tmp_path: Path, monkeypatch):
    store = _init_store(tmp_path, "mcp_r38.db")
    try:
        catalog = Catalog(store.engine)
        Batches(store.engine).register_odoo_check()
        store.add_user("alice", "alice-password")
        store.add_user("bob", "bob-password")
        for env_id in ("env-active", "env-inactive", "env-bob"):
            store.add_environment(env_id, env_id, "https://odoo.example.com", env_id, "admin", "PW_REF")
        store.grant_environment("alice", "env-active")
        store.grant_environment("alice", "env-inactive")
        store.grant_environment("bob", "env-bob")

        catalog.bind("bind-active", "environment-check", "env-active")
        catalog.bind("bind-inactive", "environment-check", "env-inactive")
        monkeypatch.setenv("BOB_UPSTREAM_TOK", "tok-123456")
        catalog.bind_upstream(
            "secret-bob-binding", "bob-svc", "env-bob", "bob", "https://127.0.0.1:9443/mcp", "BOB_UPSTREAM_TOK"
        )
        with Session(store.engine) as db:
            binding_inactive = db.get(Binding, "bind-inactive")
        catalog.record_call(
            binding=binding_inactive,
            username="alice",
            http_method="POST",
            rpc_method="tools/call",
            tool_name="t1",
            status_code=200,
            duration_ms=5,
        )

        with Session(store.engine) as db, db.begin():
            db.execute(update(Environment).where(Environment.id == "env-inactive").values(active=False))

        listed_ids = [
            b["id"]
            for cat in catalog.list("alice", show_disabled=True)
            for svc in cat["services"]
            for b in svc["bindings"]
        ]
        assert listed_ids == ["bind-active"]
        assert catalog.calls("alice", "bind-inactive") is None

        # Seed a run for alice with request_id="alice-req-1"
        store.start_check("alice", "env-active", "alice-req-1")
        collections = MCPCollections(store.engine)

        # Probing existing foreign binding vs nonexistent binding with reused request_id must behave identically.
        for probe_binding in ("secret-bob-binding", "nonexistent-binding-xyz"):
            req = CollectionRequest(
                binding_id=probe_binding,
                expected_revision=1,
                tool="any_tool",
                arguments={},
                request_id="alice-req-1",
            )
            with pytest.raises( Exception ) as exc_info:
                collections.start("alice", req)
            assert "Request ID already used for a different run" in str(exc_info.value)
    finally:
        store.engine.dispose()


def test_mcp_proxy_midstream_error_and_gateway_malformed_or_unmatched_200(tmp_path: Path, monkeypatch):
    store = _init_store(tmp_path, "proxy_gw_r38.db")
    try:
        catalog = Catalog(store.engine)
        trace = MCPTrace(store.engine)
        store.add_user("alice", "alice-password")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW_REF")
        store.grant_environment("alice", "env1")
        monkeypatch.setenv("UPSTREAM_TOK", "tok-secret")
        catalog.bind_upstream("up-1", "svc-up", "env1", "alice", "https://upstream.example/mcp", "UPSTREAM_TOK")
        binding, upstream = catalog.resolve_upstream("alice", "up-1")
        _, cred = store.issue("alice", "mcp", environment_id="env1")
        identified = store.identify(_, "mcp") if False else SimpleNamespace(
            username="alice", environment_id="env1", digest="d1", expires_at=None
        )

        proxy_records = []

        def record_proxy_trace(username, env_id, tool_name, trace_id, status_code, duration_ms):
            proxy_records.append((tool_name, status_code))

        proxy = MCPProxy(catalog, call_trace=record_proxy_trace)

        class BrokenStreamResponse:
            status_code = 200
            is_success = True
            headers = {"content-type": "application/json"}

            async def aiter_bytes(self):
                yield b'{"partial":'
                raise httpx.ReadError("connection reset mid-stream")

            async def aclose(self):
                pass

        class FakeAsyncClient:
            def __init__(self, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                pass

            def build_request(self, method, url, headers=None, content=b""):
                return SimpleNamespace(method=method, url=url)

            async def send(self, req, stream=True):
                return BrokenStreamResponse()

        payload = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "demo_tool", "arguments": {"trace_id": "tr-stream"}},
        }).encode()

        async def run_relay():
            sent = []
            scope = {
                "type": "http", "method": "POST", "path": "/mcp", "raw_path": b"/mcp",
                "query_string": b"binding_id=up-1",
                "headers": [(b"content-type", b"application/json")],
            }
            called = False

            async def receive():
                nonlocal called
                if not called:
                    called = True
                    return {"type": "http.request", "body": payload, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            with patch("dybot.tools.mcp_proxy.httpx.AsyncClient", FakeAsyncClient):
                await proxy.relay(scope, receive, send, identified, binding, upstream)

        asyncio.run(run_relay())
        calls = catalog.calls("alice", "up-1")
        assert calls[0]["status_code"] == 502
        assert proxy_records == [("demo_tool", 502)]

        # Gateway _record_http_trace: non-JSON 200, id:null error, and bool id vs int id collision
        gw = MCPGateway(
            identify=store.identify,
            catalog=catalog,
            scope_for_environment=lambda u, e: None,
            trace=trace,
        )
        req_body = json.dumps([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "t_non_json", "arguments": {"trace_id": "tr-gw-1"}}},
        ]).encode()
        gw._record_http_trace(req_body, b"not-json", 200, identified, "env1", None, 12)

        req_null_err = json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "t_null_err", "arguments": {"trace_id": "tr-gw-2"}}}
        ).encode()
        resp_null_err = json.dumps(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        ).encode()
        gw._record_http_trace(req_null_err, resp_null_err, 200, identified, "env1", None, 8)

        req_bool_collision = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "t_bool", "arguments": {"trace_id": "tr-gw-3"}}}
        ).encode()
        resp_bool_collision = json.dumps([
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}},
            {"jsonrpc": "2.0", "id": True, "result": {"content": []}},
        ]).encode()
        gw._record_http_trace(req_bool_collision, resp_bool_collision, 200, identified, "env1", None, 5)

        ev1 = trace.read("alice", "env1", None, "tr-gw-1")
        assert ev1[0]["status"] == "error"
        ev2 = trace.read("alice", "env1", None, "tr-gw-2")
        assert ev2[0]["status"] == "error" and ev2[0]["error_code"] == -32600
        ev3 = trace.read("alice", "env1", None, "tr-gw-3")
        assert ev3[0]["status"] == "error" and ev3[0]["error_code"] == -32602

        # Admin CLI expected_revision int32 bounds & error handling
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers(dest="command")
        admin_mcp.register_commands(sub)
        with pytest.raises(SystemExit):
            parser.parse_args(["set-mcp-binding", "b1", "enabled", "999999999999"])
        args = parser.parse_args(["move-mcp-service", "missing-svc", "missing-cat"])
        with pytest.raises(SystemExit):
            admin_mcp.execute(args, store, parser)
    finally:
        store.engine.dispose()


# ---------------------------------------------------------------------------
# 2. Trace Module Regression Tests
# ---------------------------------------------------------------------------


def test_trace_ingest_blocks_forgery_and_trace_store_redacts_and_guards(tmp_path: Path, monkeypatch):
    store = _init_store(tmp_path, "trace_r38.db")
    try:
        ws_root = tmp_path / "workspaces"
        ws_root.mkdir()
        monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(ws_root))
        store.add_user("alice", "alice-password")
        store.add_environment("env-a", "Env A", "https://odoo.example.com", "db_a", "admin", "PW_REF")
        store.grant_environment("alice", "env-a")
        answers = ResearchAnswers(store.engine)
        answers.register_scope("scope-a", "proj-a", "env-a")
        answers.grant("scope-a", "alice", can_write=False)
        token, _ = store.issue("alice", "mcp", environment_id="env-a")

        with TestClient(create_app(store), base_url="https://testserver") as client:
            start_resp = client.post(
                "/dybot/mcp",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "dy_trace_start", "arguments": {"business_description": "Original legit desc"}},
                },
            )
            trace_id = json.loads(start_resp.json()["result"]["content"][0]["text"])["trace_id"]

            # Forging trace.start, http.tool_call, server write tools, or output must all be rejected with 422.
            for forged in (
                {"event": "trace.start", "tool": "dy_memory_read", "business_description": "ZZZZ_TAMPERED"},
                {"event": "http.tool_call", "tool": "dy_memory_read", "status": "ok"},
                {"event": "tool.end", "tool": "dy_odoo_record_create", "status": "ok"},
                {"event": "memory.read", "tool": "dy_memory_read", "status": "ok", "output": {"big": "data"}},
            ):
                r = client.post(
                    "/api/mcp-traces/events",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"trace_id": trace_id, "event": forged},
                )
                assert r.status_code == 422

            # Non-string trace_id in MCP tool call must fail cleanly as tool error, never SQLAlchemy InterfaceError.
            bad_tid = client.post(
                "/dybot/mcp",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "dy_trace_read", "arguments": {"trace_id": {"nested": 1}}},
                },
            ).json()["result"]
            assert bad_tid["isError"] is True

        mcp_trace = MCPTrace(store.engine)
        listed = mcp_trace.list("alice", environment_id="env-a")
        assert listed[0]["business_description"] == "Original legit desc"

        # MCPTrace.read preserves tool query offset under query_offset while setting sequence offset
        mcp_trace.append("alice", "env-a", "scope-a", trace_id, {
            "event": "odoo.query", "tool": "dy_odoo_search_read", "offset": 40, "limit": 20, "status": "ok",
        })
        events = mcp_trace.read("alice", "env-a", "scope-a", trace_id)
        query_ev = next(e for e in events if e.get("event") == "odoo.query")
        assert query_ev["query_offset"] == 40
        assert query_ev["offset"] == 1

        # RemoteTrace.cursor checks active_environment=True and TraceMetadata caps output size
        rt = RemoteTrace(store.engine)
        src_tok = "t" * 32
        rt.register("src-r38", "scope-a", "ws1", "alice", "rev1", src_tok)
        assert rt.cursor("src-r38", src_tok) == {"cursor": 0}
        with Session(store.engine) as db, db.begin():
            db.execute(update(Environment).where(Environment.id == "env-a").values(active=False))
        assert rt.cursor("src-r38", src_tok) is None

        with pytest.raises(ValidationError):
            TraceMetadata.model_validate({"event": "tool.result", "output": {"blob": "x" * (300 * 1024)}})

        assert mcp_trace.delete_many("alice", [{"environment_id": "env-a", "scope_id": "scope-a", "trace_id": trace_id}]) == 1
    finally:
        store.engine.dispose()

    # Local TraceStore: error_detail redaction, symlinked read() dir rejection, _prune() active vs .1 order
    ws = tmp_path / "local_ws"
    ws.mkdir()
    ts = LocalTraceStore(ws, root=tmp_path / "codex", max_bytes=600)
    p = ts.append("tr-redact", {
        "event": "tool.error", "status": "error",
        "error_detail": "Auth failed with Bearer secret-jwt-token-999 and password=my-pass",
    })
    raw_disk = p.read_text(encoding="utf-8")
    assert "secret-jwt-token-999" not in raw_disk
    assert "my-pass" not in raw_disk
    assert "[REDACTED]" in raw_disk

    # Equal st_mtime_ns: .1 backup must be pruned before active .jsonl
    ws_prune = tmp_path / "ws_prune"
    ws_prune.mkdir()
    ts_prune = LocalTraceStore(ws_prune, root=tmp_path / "codex_prune", max_bytes=350)
    ts_prune.directory.mkdir(parents=True, exist_ok=True)
    active = ts_prune.directory / "tr-rot.2026-12-06.jsonl"
    backup = ts_prune.directory / "tr-rot.2026-12-06.jsonl.1"
    backup.write_text('{"event":"old","padding":"' + ("a" * 180) + '"}\n', encoding="utf-8")
    active.write_text('{"event":"new","padding":"' + ("b" * 180) + '"}\n', encoding="utf-8")
    fixed_ns = 1_765_000_000_000_000_000
    os.utime(backup, ns=(fixed_ns, fixed_ns))
    os.utime(active, ns=(fixed_ns, fixed_ns))
    ts_prune._prune()
    assert active.exists() and not backup.exists()

    # Deeply nested output raises ValueError instead of RecursionError, and >2 MiB output truncates safely
    nested: object = "leaf"
    for _ in range(sys.getrecursionlimit() + 500):
        nested = [nested]
    with pytest.raises(ValueError, match="nesting|JSON"):
        sanitize_trace_event({"event": "tool.result", "output": nested})
    oversized = sanitize_trace_event({"event": "tool.result", "output": {"blob": "x" * (2 * 1024 * 1024 + 1024)}})
    assert oversized["content_truncated"] is True
    assert oversized["output"]["_truncated"] is True


def test_trace_store_read_and_sync_rotated_trace_reject_symlinks(tmp_path: Path):
    ws_sym = tmp_path / "ws_sym"
    ws_sym.mkdir()
    ts_sym = LocalTraceStore(ws_sym, root=tmp_path / "codex_sym")
    outside_dir = tmp_path / "outside_traces"
    outside_dir.mkdir()
    ts_sym.directory.parent.mkdir(parents=True, exist_ok=True)
    try:
        ts_sym.directory.symlink_to(outside_dir)
        sym_state = tmp_path / "state.symlink"
        target_state = tmp_path / "real_state.json"
        target_state.write_text("{}", encoding="utf-8")
        sym_state.symlink_to(target_state)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Symlink privilege unavailable on this Windows runner")
        raise
    with pytest.raises(ValueError, match="symlink"):
        ts_sym.read("tr-any")
    with pytest.raises(ValueError, match="symlink"):
        sync_rotated_trace(None, "src_1", tmp_path / "trace.jsonl", sym_state)


# ---------------------------------------------------------------------------
# 3. Runner & E2E Module Regression Tests
# ---------------------------------------------------------------------------


def test_e2e_unconfirmed_cleanup_on_timeout_and_cancel_and_write_slot_expiry(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "r38-enc-key")
    store = _init_store(tmp_path, "runner_r38.db")
    try:
        store.add_user("alice", "password123")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "")
        with Session(store.engine) as db, db.begin():
            db.get(Environment, "env1").password_ciphertext = encrypt_environment_password("env-secret-pw")
        store.grant_environment("alice", "env1")

        batches = Batches(store.engine)
        batches.set_case_edit_grant("env1", "alice", True)
        batches.register_database("env1", "phys_odoo_r38")
        cases = Cases(store.engine)
        cases.create("alice", "env1", CaseInput(id="c1", expected_revision=0, module="sale", steps="s1"))
        repos = Repositories(batches)
        repo = repos.ensure_default("alice", "env1")
        script = repos.save_script(
            "alice",
            repo["id"],
            RepositoryScriptSave(
                path="test_e2e.py",
                expected_revision=0,
                content=(
                    "import pytest\n"
                    "@pytest.mark.case('c1')\n"
                    "def test_x(record_assertion):\n"
                    "    record_assertion('e2e_passed', True)\n"
                ),
                cases=[CaseReference(case_id="c1", revision=1)],
            ),
        )

        # 1. Timed-out / mid-run cancelled / interrupted receipts all mark cleanup_ok=False
        assert e2e_completion(e2e_receipt(None, "a" * 64, started=True), b"", ())[0].cleanup_ok is False
        assert e2e_completion(e2e_receipt(None, "a" * 64, cancelled=True, started=True), b"", ())[0].cleanup_ok is False
        assert e2e_completion(e2e_receipt(None, "a" * 64, cancelled=True, started=False), b"", ())[0].cleanup_ok is True
        assert e2e_completion(e2e_receipt(2, "a" * 64, started=True), b"", ())[0].cleanup_ok is False

        # 2. Timed-out E2E run with max_retries=2 enters reconciling, retains WriteSlot, and does NOT retry on dirty DB!
        batches.start(
            "alice",
            [Target(environment_id="env1", script_id=script["script_id"], revision=script["script_revision"])],
            "req-timeout-r38",
            max_retries=2,
            timeout_seconds=1800,
        )
        claim = batches.claim_odoo_e2e_pytest("worker-1")
        assert claim is not None
        comp, _ = e2e_completion(e2e_receipt(None, "a" * 64, started=True), b"", ())
        batches.complete_odoo_e2e_pytest(claim, comp, b"timeout")
        with Session(store.engine) as db:
            run_row = db.get(Run, claim.run_id)
            slot_row = db.scalar(select(WriteSlot).where(WriteSlot.run_id == claim.run_id))
            assert run_row.status == "reconciling"
            assert slot_row is not None
        batches.complete_reconciliation(
            claim.run_id,
            claim.lease,
            Completion(outcome="execution_error", cleanup_ok=True, diagnostic="reconciled_after_timeout"),
        )

        # 3. Crashed E2E run with timeout_seconds=1800 reconciles immediately once WriteSlot expires
        batches.start(
            "alice",
            [Target(environment_id="env1", script_id=script["script_id"], revision=script["script_revision"])],
            "req-crash-timeout-r38",
            timeout_seconds=1800,
        )
        claim2 = batches.claim_odoo_e2e_pytest("worker-2")
        assert claim2 is not None
        with Session(store.engine) as db, db.begin():
            db.execute(update(WriteSlot).where(WriteSlot.run_id == claim2.run_id).values(expires_at=0))
        assert batches.pytest_should_stop(claim2) is True
        assert batches.expire_write_claims() == 1
        assert batches.get_run("alice", claim2.run_id)["status"] == "reconciling"
    finally:
        store.engine.dispose()


def test_role_password_ref_blocks_host_secrets_and_artifacts_redact_markdown(tmp_path: Path, monkeypatch):
    for forbidden in (
        "DYBOT_DATABASE_URL", "DYBOT_ENCRYPTION_KEY", "PYTHONPATH",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD", "PATH", "LD_PRELOAD", "NODE_OPTIONS",
    ):
        with pytest.raises(ValidationError):
            RoleSettings(role="attacker", login="u1", password_ref=forbidden)

    monkeypatch.setenv("DYBOT_DATABASE_URL", "postgresql://secret-db")
    monkeypatch.setenv("PYTHONPATH", "/evil/path")
    monkeypatch.setenv("SAFE_ROLE_PW", "role-secret-value-999")
    env_obj = SimpleNamespace(id="env1", url="https://odoo.example.com", database="db1",
                              login="admin", password_ciphertext=None)
    cfg = tmp_path / "cfg.json"
    child = _sanitized_env(
        env_obj,
        {
            "bad1": {"login": "u1", "password_ref": "DYBOT_DATABASE_URL"},
            "bad2": {"login": "u2", "password_ref": "PYTHONPATH"},
            "good": {"login": "u3", "password_ref": "SAFE_ROLE_PW"},
        },
        cfg,
    )
    assert "DYBOT_DATABASE_URL" not in child
    assert child["PYTHONPATH"] != "/evil/path"
    assert child["DYBOT_E2E_CONFIG"] == str(cfg)
    assert child["SAFE_ROLE_PW"] == "role-secret-value-999"

    # Markdown / extensionless extra_artifacts are redacted and _terminate_process_tree tolerates taskkill timeout.
    class FakePopen:
        def __init__(self, cmd, cwd, env, **kw):
            art_dir = Path(cwd).parent / "meta" / "artifacts"
            (art_dir / "notes.md").write_text(" leaked: role-secret-value-999 ", encoding="utf-8")
            (art_dir / "raw_dump").write_text(" dump: role-secret-value-999 ", encoding="utf-8")
            self.stdout = io.BytesIO(b"")
            self.args = cmd
            self.pid = 88888

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    pkg = b"def test_ok(): pass\n"
    extra: dict[str, bytes] = {}
    with patch("dybot.testbot.e2e_runner.subprocess.Popen", FakePopen):
        execute_odoo_e2e_pytest(
            pkg, sha256(pkg).hexdigest(), env_obj,
            roles={"good": {"login": "u3", "password_ref": "SAFE_ROLE_PW"}},
            reference="E2E-art", extra_artifacts=extra,
        )
    assert b"role-secret-value-999" not in extra["notes.md"]
    assert b"role-secret-value-999" not in extra["raw_dump"]

    killed = []

    class StuckProc:
        pid = 77777

        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("pytest", timeout or 1)

        def kill(self):
            killed.append(True)

    with patch("dybot.testbot.e2e_runner.os.name", "nt"), patch(
        "dybot.testbot.e2e_runner.subprocess.run",
        side_effect=subprocess.TimeoutExpired("taskkill", 10),
    ):
        _terminate_process_tree(StuckProc())  # type: ignore[arg-type]
    assert killed == [True]


def test_browser_role_company_none_and_session_password_isolation():
    env_obj = SimpleNamespace(
        url="https://odoo.example.com", database="db1", login="admin", password="admin-default-pw",
        password_ciphertext=None,
    )
    # Non-default login without explicit password must raise missing_credentials instead of sending admin's password.
    with pytest.raises(CheckError, match="missing_credentials"):
        with verified_odoo_session(SimpleNamespace(), env_obj, login="other_user", password=None):
            pass

    # verified_odoo_page with role_login and company_id=None succeeds when Odoo returns a valid [id, name] company.
    class FakePage:
        url = "https://odoo.example.com/web"

        def goto(self, url, timeout=None):
            self.url = url

    class FakeContext:
        def new_page(self):
            return FakePage()

        def close(self):
            pass

    class FakeBrowser:
        def new_context(self):
            return FakeContext()

    from contextlib import contextmanager

    @contextmanager
    def fake_rpc(env, *, login, password=None, **kw):
        yield 7, lambda model, method, args, kwargs=None: [{"id": 7, "company_id": [3, "HQ"]}]

    def fake_web_session(ctx, url, params):
        if url.endswith("/destroy"):
            return {}
        return {"uid": 7, "db": "db1", "company_id": 3, "username": "role_u"}

    with patch("dybot.testbot.browser.odoo_rpc", fake_rpc), patch(
        "dybot.testbot.browser._web_session", fake_web_session
    ), patch("dybot.testbot.browser._destroy_web_session", lambda *a: None):
        with verified_odoo_page(
            FakeBrowser(), env_obj, role_login="role_u", password="pw", company_id=None
        ) as page:
            assert page.url == "https://odoo.example.com/web"


# ---------------------------------------------------------------------------
# 4. Project Memory & Lock/Storage Regression Tests
# ---------------------------------------------------------------------------


def test_concurrent_workspace_memory_lock_and_basic_memory_utf8_paging(tmp_path: Path):
    _, PluginBasicMemoryAdapter, PluginWorkspaceMemory = _load_plugin_modules()

    # 1. Concurrent lock contention on Windows/POSIX must serialize cleanly without PermissionError.
    for label, wm_cls in (("engine", EngineWorkspaceMemory), ("plugin", PluginWorkspaceMemory)):
        ws = tmp_path / f"mem_{label}"
        ws.mkdir()
        wm = wm_cls(ws)
        barrier = threading.Barrier(4)
        errors: list[Exception] = []

        def worker(idx: int):
            try:
                barrier.wait(timeout=5)
                for step in range(4):
                    current = wm.read("preferences.md")
                    try:
                        wm.write(
                            "preferences.md",
                            f"worker-{idx}-{step}\n",
                            confirmed=True,
                            expected_content=current if current else None,
                        )
                    except ValueError:
                        # Optimistic concurrency conflict is expected; PermissionError/OSError is NOT!
                        pass
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == [], f"Unexpected lock errors in {label}: {errors}"
        assert wm.read("preferences.md").startswith("worker-")

    # 2. BasicMemoryAdapter decodes UTF-8 Chinese JSON and pages past excluded research-* results when module=None.
    for label, bm_cls in (("engine", EngineBasicMemoryAdapter), ("plugin", PluginBasicMemoryAdapter)):
        ws = tmp_path / f"bm_{label}"
        (ws / ".dy_superpowers").mkdir(parents=True)
        adapter = bm_cls(ws, command="fake-bm")
        calls: list[tuple[list[str], str | None]] = []

        def fake_subprocess_run(cmd, **kwargs):
            calls.append((cmd, kwargs.get("encoding")))
            if "search-notes" in cmd:
                page = int(cmd[cmd.index("--page") + 1])
                if page == 1:
                    rows = [{"path": f"research-drafts/note-{i}.md", "title": "草稿"} for i in range(20)]
                    out = json.dumps({"results": rows, "has_more": True}, ensure_ascii=False)
                else:
                    rows = [{"path": "decisions.md", "title": "中文架构决策：使用总账新界面"}]
                    out = json.dumps({"results": rows, "has_more": False}, ensure_ascii=False)
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=fake_subprocess_run):
            res = adapter.search("总账", module=None)
        assert res["available"] is True
        assert len(res["results"]) == 1
        assert res["results"][0]["title"] == "中文架构决策：使用总账新界面"
        assert all(enc == "utf-8" for _, enc in calls)


def test_scope_upload_integrity_409_and_project_memory_nul_guard(tmp_path: Path):
    store = _init_store(tmp_path, "proj_mem_r38.db")
    try:
        store.add_user("alice", "alice-password")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW_REF")
        store.grant_environment("alice", "env1")
        answers = ResearchAnswers(store.engine)
        answers.register_scope("scope-1", "proj-1", "env1")
        answers.grant("scope-1", "alice", can_write=True)

        pm = ProjectMemory(store.engine)
        pm.register_file("scope-1", "notes.md")
        assert pm.read("alice", "scope-1", "notes\x00.md") is None
        assert pm.read("alice", "scope\x00-1", "notes.md") is None
        with pytest.raises(ValueError, match="NUL"):
            pm.save(
                "alice", "scope-1", "notes.md",
                MemoryChange(request_id="req\x00bad", expected_revision=0, expected_content=None,
                             content="ok", confirmed=True),
            )

        with TestClient(create_app(store), base_url="https://testserver") as client:
            csrf = client.post("/api/session", json={"username": "alice", "password": "alice-password"}).json()["csrf_token"]
            with patch.object(ResearchAnswers, "upload", side_effect=ArtifactIntegrityError("corrupt blob")):
                resp = client.post(
                    "/api/plugin-scopes/scope-1/artifacts?name=doc.pdf",
                    headers={"X-CSRF-Token": csrf},
                    content=b"pdf-bytes",
                )
            assert resp.status_code == 409
    finally:
        store.engine.dispose()
