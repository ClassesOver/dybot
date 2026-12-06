"""Regression tests for Round 39 fixes across MCP, Trace, Runner, Scheduler, Project Data, and Workspace Backups."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import ArtifactIntegrityError
from dybot.project_data.research_answers import ResearchAnswers
from dybot.project_data.research_workbooks import ResearchWorkbooks
from dybot.runtime.runner import CheckError, odoo_base_url
from dybot.runtime.store import Store
from dybot.superpowers.engine.trace import sanitize_trace_event
from dybot.testbot.batches import Batches
from dybot.testbot.scheduler import TestbotScheduler, scheduler_interval
from dybot.tools.catalog import Catalog, Upstream
from dybot.tools.mcp_collection import MCPCollections
from dybot.tools.mcp_contract import discover_resources, discover_tools, validate_upstream
from dybot.tracing.remote_trace import RemoteTrace
from dybot.tracing.runner import trace_base_url
from dybot.workspace.backup import WorkspaceBackups
from dybot.workspace.backup_runner import write_atomic


def _init_store(tmp_path: Path, name: str = "round39.db") -> Store:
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


def test_validate_upstream_blocks_sensitive_token_refs_and_invalid_ports():
    for forbidden_ref in (
        "DYBOT_ENCRYPTION_KEY", "DYBOT_DATABASE_URL", "DYBOT_MCP_TOKEN",
        "DATABASE_URL", "SECRET_KEY", "PATH", "AWS_SECRET_ACCESS_KEY", "PYTHONPATH",
    ):
        with pytest.raises(ValueError):
            validate_upstream("https://upstream.example/mcp", forbidden_ref)

    for bad_endpoint in (
        "https://upstream.example:99999/mcp",
        "https://upstream.example:abc/mcp",
        "http://127.0.0.1:99999/mcp",
    ):
        with pytest.raises(ValueError):
            validate_upstream(bad_endpoint, "MY_UPSTREAM_TOKEN")

    validate_upstream("https://upstream.example:8443/mcp", "MY_UPSTREAM_TOKEN")
    validate_upstream("http://127.0.0.1:8080/mcp", "MY_UPSTREAM_TOKEN")


def test_discover_tools_and_resources_enforce_pagination_limits():
    class InfiniteSession:
        def __init__(self):
            self.counter = 0

        async def list_tools(self, cursor=None):
            self.counter += 1
            return SimpleNamespace(
                tools=[SimpleNamespace(name=f"t{self.counter}", inputSchema={}, outputSchema={})],
                nextCursor=f"c{self.counter}",
            )

        async def list_resources(self, cursor=None):
            self.counter += 1
            return SimpleNamespace(
                resources=[SimpleNamespace(uri=f"file:///r{self.counter}.json", model_dump=lambda **kw: {"uri": f"file:///r{self.counter}.json"})],
                nextCursor=f"c{self.counter}",
            )

    caps = SimpleNamespace(tools=object(), resources=object())
    with pytest.raises(ValueError, match="pagination limit"):
        asyncio.run(discover_tools(InfiniteSession(), caps))
    with pytest.raises(ValueError, match="pagination limit"):
        asyncio.run(discover_resources(InfiniteSession(), caps))


def test_collection_resource_skips_discover_tools_and_rejects_nan_json(tmp_path: Path):
    store = _init_store(tmp_path, "coll_r39.db")
    try:
        collections = MCPCollections(store.engine)
        called = {"tools": 0}

        class ResourceOnlySession:
            async def list_tools(self, cursor=None):
                called["tools"] += 1
                raise RuntimeError("tools not supported")

            async def list_resources(self, cursor=None):
                return SimpleNamespace(
                    resources=[SimpleNamespace(
                        uri="file:///report.json",
                        model_dump=lambda **kw: {"uri": "file:///report.json", "mimeType": "application/json"},
                    )],
                    nextCursor=None,
                )

            async def read_resource(self, uri):
                return SimpleNamespace(
                    contents=[SimpleNamespace(uri=str(uri), text='{"amount": NaN}')]
                )

        @asynccontextmanager
        async def fake_session(*a, **kw):
            yield ResourceOnlySession(), SimpleNamespace(tools=None, resources=object())

        from dybot.tools.mcp_contract import resource_schema_digest
        digest = resource_schema_digest({"file:///report.json": {"uri": "file:///report.json", "mimeType": "application/json"}})
        fake_run = SimpleNamespace(
            id="r1", binding_id="b1", binding_revision=1,
            tool_collection={
                "kind": "resource",
                "resource_uri": "file:///report.json",
                "schema_digest": digest,
                "fields": ["amount"],
                "resource_metadata": {"mimeType": "application/json"},
            },
        )
        with patch("dybot.tools.mcp_collection.upstream_session", fake_session), patch.object(
            collections, "_execution_route", return_value=(None, ("https://u.example/mcp", "TOK"))
        ):
            status, issue, content = asyncio.run(collections._collect(fake_run, ("https://u.example/mcp", "TOK"), "lease1"))
        assert called["tools"] == 0
        assert (status, issue, content) == ("failed", "resource_content_invalid", None)

        # Catalog.configure_resource_collection handles resource_catalog=None with ValueError (not TypeError)
        catalog = Catalog(store.engine)
        store.add_user("alice", "pw")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW")
        store.grant_environment("alice", "env1")
        catalog.bind_upstream("b-res", "svc-res", "env1", "alice", "https://u.example/mcp", "SAFE_TOK")
        with Session(store.engine) as db, db.begin():
            up = db.get(Upstream, ("b-res", "alice"))
            up.resource_schema_digest = "a" * 64
            up.resource_catalog = None
        with pytest.raises(ValueError, match="Discover the private MCP resource contract first"):
            catalog.configure_resource_collection("b-res", "alice", 1, "file:///x.json", ["a"])
    finally:
        store.engine.dispose()


def test_trace_sanitization_depth_and_nan_and_url_port_and_nul_guards(tmp_path: Path):
    # 1. Deeply nested research_content & NaN in research_content/domain do not crash or emit NaN.
    nested: object = "leaf"
    for _ in range(100):
        nested = [nested]
    ev_deep = sanitize_trace_event({"event": "research.write", "research_content": nested})
    assert "research_content" not in ev_deep
    assert ev_deep.get("content_truncated") is True

    ev_nan = sanitize_trace_event({
        "event": "research.write",
        "research_content": {"score": float("nan"), "password": "secret-val"},
        "domain": [["amount", "=", float("inf")]],
    })
    assert "NaN" not in ev_nan["research_content"]
    assert "secret-val" not in ev_nan["research_content"]
    assert ev_nan.get("domain_truncated") is True
    assert "domain" not in ev_nan

    # 2. Invalid ports rejected by both odoo_base_url and trace_base_url
    for bad_url in ("http://localhost:99999", "http://127.0.0.1:99999", "https://odoo.example.com:99999"):
        with pytest.raises(CheckError, match="invalid_endpoint"):
            odoo_base_url(bad_url)
        with pytest.raises(CheckError, match="invalid_endpoint"):
            trace_base_url(bad_url)

    # 3. RemoteTrace.read / list_sources guard against NUL bytes and enforce list limit
    store = _init_store(tmp_path, "trace_r39.db")
    try:
        rt = RemoteTrace(store.engine)
        assert rt.read("alice", "src\x001", "tr-1", 0, 10) is None
        assert rt.read("alice", "src1", "tr\x001", 0, 10) is None
        assert rt.list_sources("alice", scope_id="scope\x001") == []
        assert rt.list_sources("alice", environment_id="env\x001") == []
    finally:
        store.engine.dispose()


def test_scheduler_from_env_rejects_non_finite_interval_and_clamps_negative_retention(tmp_path: Path, monkeypatch):
    store = _init_store(tmp_path, "sched_r39.db")
    try:
        batches = Batches(store.engine)
        for bad in ("inf", "nan", "-inf"):
            monkeypatch.setenv("DYBOT_TESTBOT_SCHEDULER_INTERVAL", bad)
            with pytest.raises(ValueError, match="finite"):
                scheduler_interval()

        monkeypatch.setenv("DYBOT_TESTBOT_SCHEDULER_INTERVAL", "15")
        monkeypatch.setenv("DYBOT_TESTBOT_RETENTION_DAYS", "-5")
        monkeypatch.setenv("DYBOT_TESTBOT_RETENTION_MIN_BATCHES", "0")
        sched = TestbotScheduler.from_env(batches)
        assert sched is not None
        assert sched.retention_keep_days is None
        assert sched.retention_keep_min_batches == 1
    finally:
        store.engine.dispose()


def test_project_data_workbook_integrity_409_and_backup_nul_guard(tmp_path: Path):
    store = _init_store(tmp_path, "proj_r39.db")
    try:
        store.add_user("alice", "alice-password")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW")
        store.grant_environment("alice", "env1")
        answers = ResearchAnswers(store.engine)
        answers.register_scope("scope-1", "proj-1", "env1")
        answers.grant("scope-1", "alice", can_write=True)

        backups = WorkspaceBackups(store.engine)
        assert backups.next("scope\x001", "t" * 32, "") is None
        assert backups.blob("scope\x001", 1, "a" * 64, "t" * 32) is None
        assert backups.blob("scope-1", 1, "a\x00" + "a" * 62, "t" * 32) is None
        assert backups.acknowledge("scope\x001", 1, "a" * 64, "t" * 32) is None

        with TestClient(create_app(store), base_url="https://testserver") as client:
            csrf = client.post("/api/session", json={"username": "alice", "password": "alice-password"}).json()["csrf_token"]
            with patch.object(ResearchWorkbooks, "export", side_effect=ArtifactIntegrityError("corrupt blob")):
                resp = client.post(
                    "/api/plugin-scopes/scope-1/answers/ans-1/workbook",
                    headers={"X-CSRF-Token": csrf},
                )
            assert resp.status_code == 409

        # write_atomic works normally on regular paths
        out_file = tmp_path / "backup_entry.json"
        write_atomic(out_file, b'{"ok":true}')
        assert out_file.read_bytes() == b'{"ok":true}'
    finally:
        store.engine.dispose()
