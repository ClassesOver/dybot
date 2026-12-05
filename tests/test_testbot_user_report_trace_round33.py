"""Regression tests for Round 33 fixes:
1. test_batch_start and test_run_start raise ValueError('Environment not found') when
   resolve_odoo_user returns None (instead of TypeError or silently dropping odoo_user).
2. dy_inspection_report_save forwards caller trace_id and store to save_delivery ->
   resolve_module_owners so issue_tracking.* events land in the caller's trace store.
3. reports._delivery_directory and reports._registered_pdf skip symlinked directories/files.
"""

import hashlib
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Environment, EnvironmentGrant, Store, User
from dybot.superpowers.engine import qa_store, reports
from dybot.superpowers.engine.tools import inspection as inspection_tools
from dybot.superpowers.engine.tools import issue_tracking
from dybot.superpowers.tracing import MCPTrace
from dybot.testbot.batches import Batches
from dybot.testbot.case_store import Cases
from dybot.testbot.routes import McpRunTarget, register_testbot_routes
from dybot.tools.mcp_gateway import bound_environment, mcp_binding, mcp_environment, mcp_user


def _make_store(tmp_path):
    env_url = os.environ.get("DYBOT_DATABASE_URL")
    url = env_url or f"sqlite:///{tmp_path / 'round33.db'}"
    store = Store(url)
    if not env_url:
        Base.metadata.create_all(store.engine)
    return store


def test_testbot_mcp_odoo_user_missing_environment_raises_value_error(tmp_path):
    store = _make_store(tmp_path)
    engine = store.engine
    try:
        with Session(engine) as db, db.begin():
            if db.get(User, "alice_r33") is None:
                db.add(User(username="alice_r33", active=True, password_hash="x"))
            if db.get(Environment, "env-r33-inactive") is None:
                db.add(Environment(
                    id="env-r33-inactive", name="Inactive", url="https://odoo.example.com",
                    database="db1", login="admin", password_ref="PW1", active=False,
                ))
            db.flush()
            if db.get(EnvironmentGrant, ("alice_r33", "env-r33-inactive")) is None:
                db.add(EnvironmentGrant(username="alice_r33", environment_id="env-r33-inactive"))

        batches = Batches(engine)
        cases = Cases(engine)
        app = FastAPI()
        mcp = FastMCP("test-r33")
        register_testbot_routes(
            app, mcp, batches=batches, cases=cases,
            web_user=lambda: None, web_write=lambda: None,
            mcp_user=mcp_user, mcp_binding=mcp_binding, bound_environment=bound_environment,
        )

        called_start = False
        orig_start = batches.start

        def fail_if_called(*args, **kwargs):
            nonlocal called_start
            called_start = True
            return orig_start(*args, **kwargs)

        batches.start = fail_if_called

        t_u = mcp_user.set("alice_r33")
        t_e = mcp_environment.set(None)
        try:
            batch_fn = mcp._tool_manager._tools["test_batch_start"].fn
            with pytest.raises(ValueError, match="Environment not found"):
                batch_fn(
                    targets=[McpRunTarget(
                        environment_id="env-r33-inactive", script_id="s1", revision="r1", odoo_user="bob",
                    )],
                    request_id="req-r33-batch",
                )

            run_fn = mcp._tool_manager._tools["test_run_start"].fn
            with pytest.raises(ValueError, match="Environment not found"):
                run_fn(
                    script_id="s1", script_revision="r1", request_id="req-r33-run",
                    environment_id="env-r33-inactive", odoo_user="bob",
                )
            assert not called_start
        finally:
            batches.start = orig_start
            mcp_environment.reset(t_e)
            mcp_user.reset(t_u)
    finally:
        engine.dispose()


def test_inspection_report_save_forwards_trace_id_and_store_to_module_owners(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    engine = store.engine
    try:
        with Session(engine) as db, db.begin():
            if db.get(User, "alice_r33_trace") is None:
                db.add(User(username="alice_r33_trace", active=True, password_hash="x"))
            if db.get(Environment, "env-r33-trace") is None:
                db.add(Environment(
                    id="env-r33-trace", name="Trace Env", url="https://odoo-tr.example.com",
                    database="db_tr", login="admin", password_ref="PW_TR", active=True,
                ))
            db.flush()
            if db.get(EnvironmentGrant, ("alice_r33_trace", "env-r33-trace")) is None:
                db.add(EnvironmentGrant(username="alice_r33_trace", environment_id="env-r33-trace"))

        answers = ResearchAnswers(engine)
        answers.register_scope("scope-r33-tr", "proj-tr", "env-r33-trace", owner="alice_r33_trace")
        mcp_trace = MCPTrace(engine)
        tid = mcp_trace.start("alice_r33_trace", "env-r33-trace", "scope-r33-tr", "Inspection report save")

        class _DBTraceStore:
            def append(self, trace_id, event):
                mcp_trace.append("alice_r33_trace", "env-r33-trace", "scope-r33-tr", trace_id, event)

        captured = {}

        def fake_resolve_module_owners(workspace, bot_id, modules, trace_id, trace_store, **kwargs):
            captured["trace_id"] = trace_id
            captured["store"] = trace_store
            trace_store.append(trace_id, {
                "event": "issue_tracking.read", "tool": "issue_platform_search_read",
                "status": "ok", "model": "issue.tracking.project", "count": 1,
            })
            raise ValueError("stop-after-owner-check")

        monkeypatch.setenv("FEISHU_CODEX_BOT_ID", "bot-r33-123")
        monkeypatch.setattr(issue_tracking, "resolve_module_owners", fake_resolve_module_owners)

        db_store = _DBTraceStore()
        with pytest.raises(Exception, match="stop-after-owner-check"):
            inspection_tools._handle_inspection_report_save(
                "dy_inspection_report_save",
                {
                    "trace_id": tid,
                    "project_name": "DemoProj",
                    "report": {"basis": {"module": "expense", "environment": "env-r33-trace"}},
                },
                tmp_path,
                db_store,
                "span-r33",
            )

        assert captured["trace_id"] == tid
        assert captured["store"] is db_store
        events = mcp_trace.read("alice_r33_trace", "env-r33-trace", "scope-r33-tr", tid)
        assert any(e.get("event") == "issue_tracking.read" and e.get("model") == "issue.tracking.project" for e in events)
        assert not (tmp_path / ".dy_superpowers" / "traces").exists()
    finally:
        engine.dispose()


def test_reports_delivery_directory_and_registered_pdf_skip_symlinks(tmp_path):
    mod_dir = tmp_path / ".dy_superpowers" / "reports" / "expense"
    valid_dir = mod_dir / "2026-12-05" / "rep-r33"
    valid_dir.mkdir(parents=True)
    snapshot_bytes = b'{"format":"dy-inspection-report-v25"}'
    (valid_dir / "snapshot.json").write_bytes(snapshot_bytes)

    outside_dir = tmp_path / "outside-date"
    outside_dir.mkdir()
    (mod_dir / "2026-12-01").symlink_to(outside_dir)

    root, found = reports._delivery_directory(tmp_path, "expense", "rep-r33")
    assert root == tmp_path.resolve()
    assert found == valid_dir.resolve()

    registry = reports._pdf_registry(root, found)
    registry.mkdir(parents=True)
    outside_json = tmp_path / "outside-reg.json"
    outside_json.write_text("{}", encoding="utf-8")
    (registry / "000-symlink.json").symlink_to(outside_json)

    pdf_digest = "a" * 64
    valid_reg = qa_store._envelope({
        "filename": "rep-r33.pdf",
        "sha256": pdf_digest,
        "snapshot_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
    })
    (registry / "zzz-valid.json").write_text(qa_store._json(valid_reg), encoding="utf-8")

    assert reports._registered_pdf(root, found, "rep-r33.pdf", pdf_digest) is True
