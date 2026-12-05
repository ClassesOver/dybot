"""Regression tests for Round 26 MCP / trace consistency fixes."""

from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from sqlalchemy.orm import Session

from dybot.plugin_management.project_data.research_answers import DataScope, ScopeMember
from dybot.runtime.store import Store
from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
from dybot.superpowers.engine.tools import runtime as tools_runtime
from dybot.superpowers.routes import register_superpowers_routes
from dybot.superpowers.runtime import execute_tool
from dybot.superpowers.tracing import MCPTrace
from dybot.testbot.batches import Batches, Target, TestRunEvent
from dybot.testbot.reports import AssertionPlan, CasePlan
from dybot.tools.mcp_gateway import mcp_data_scope, mcp_environment, mcp_token_environment, mcp_user


def _setup_store(tmp_path, monkeypatch, filename="rt26.db"):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / filename}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "pw")
    store.add_environment("env_rt26", "Env RT26", "https://odoo.example.com", "db_rt26", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt26")
    return store


@pytest.mark.parametrize("tool_name,args", [
    ("dy_odoo_module_info", {"trace_id": "tr-mod-1", "module": "sale"}),
    ("dy_odoo_module_list_installed", {"trace_id": "tr-mod-2", "offset": 0}),
])
def test_odoo_module_tools_emit_odoo_query_and_odoo_error(tmp_path, monkeypatch, tool_name, args):
    recorded = []

    class CaptureStore:
        def append(self, trace_id, event):
            recorded.append(event)

    class FailingOdooClient:
        def module_records(self, *a, **kw):
            raise OdooRPCError("timeout", category="请求超时", request_id=1)

    monkeypatch.setattr(tools_runtime, "odoo_client", lambda ws: FailingOdooClient())
    result, error = execute_tool(tool_name, args, tmp_path, CaptureStore())
    assert result is None and error is not None
    event_names = [ev["event"] for ev in recorded]
    assert "odoo.query" in event_names
    assert "odoo.error" in event_names


def test_batches_get_events_duration_matches_get_trace_for_e2e_attempts(tmp_path, monkeypatch):
    store = _setup_store(tmp_path, monkeypatch)
    try:
        batches = Batches(store.engine)
        batches.register_script("s1", "1", "a" * 64, (
            CasePlan(id="c1", revision=1, assertions=(AssertionPlan(id="a1", expected=True),)),
        ))
        batch = batches.start("alice", [Target(environment_id="env_rt26", script_id="s1", revision="1")], "req-rt26")
        run_id = batch["runs"][0]["id"]
        att_id = "f" * 32
        with Session(store.engine) as db, db.begin():
            db.add_all([
                TestRunEvent(id="e1", run_id=run_id, sequence=10, occurred_at_ms=1000, kind="runner_claimed", attempt_id=att_id, details={"attempt_number": 1}),
                TestRunEvent(id="e2", run_id=run_id, sequence=11, occurred_at_ms=1400, kind="write_package_started", attempt_id=att_id, details={}),
                TestRunEvent(id="e3", run_id=run_id, sequence=12, occurred_at_ms=1700, kind="retry_scheduled", attempt_id=att_id, details={"retry_number": 1, "max_retries": 2}),
                TestRunEvent(id="e4", run_id=run_id, sequence=13, occurred_at_ms=2000, kind="run_finished", attempt_id=att_id, details={"result": "passed"}),
            ])

        trace_out = batches.get_trace("alice", batch["id"])
        events_out = batches.get_events("alice", run_id)
        trace_dur = trace_out["runs"][0]["attempts"][0]["duration_ms"]
        by_kind = {ev["kind"]: ev["details"].get("attempt_duration_ms") for ev in events_out["events"]}
        assert trace_dur == 1000
        assert by_kind["run_finished"] == 1000
        assert by_kind["retry_scheduled"] == 700
    finally:
        store.engine.dispose()


def test_superpowers_invoke_rejects_non_string_and_non_dict_arguments_cleanly(tmp_path, monkeypatch):
    store = _setup_store(tmp_path, monkeypatch, filename="rt26_sp.db")
    try:
        with Session(store.engine) as db, db.begin():
            db.add(DataScope(id="scope-rt26", project="proj-rt26", environment_id="env_rt26"))
            db.add(ScopeMember(scope_id="scope-rt26", username="alice", can_write=True, can_restore=True))

        ws_root = tmp_path / "workspaces"
        ws_root.mkdir()
        monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(ws_root))
        app = FastAPI()
        mcp = FastMCP("test")
        sp_trace = MCPTrace(store.engine)
        register_superpowers_routes(app, mcp, engine=store.engine, trace=sp_trace, web_user=lambda: None, identify=lambda *a: None)

        t_u = mcp_user.set("alice")
        t_e = mcp_environment.set("env_rt26")
        t_te = mcp_token_environment.set("env_rt26")
        t_s = mcp_data_scope.set("scope-rt26")
        try:
            tid = sp_trace.start("alice", "env_rt26", "scope-rt26", "repro 3")
            fn_start = mcp._tool_manager._tools["dy_trace_start"].fn
            with pytest.raises(ValueError, match="Business description"):
                fn_start(business_description=123)

            fn_read = mcp._tool_manager._tools["dy_trace_read"].fn
            with pytest.raises(ValueError, match="Invalid trace_context"):
                fn_read(trace_id=tid, trace_context="not-a-dict")

            if "dy_research_answers_import" in mcp._tool_manager._tools:
                fn_imp = mcp._tool_manager._tools["dy_research_answers_import"].fn
                with pytest.raises(ValueError, match="Import path"):
                    fn_imp(trace_id=tid, path=123)
        finally:
            mcp_data_scope.reset(t_s)
            mcp_token_environment.reset(t_te)
            mcp_environment.reset(t_e)
            mcp_user.reset(t_u)
    finally:
        store.engine.dispose()
