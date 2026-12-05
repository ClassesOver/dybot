"""Regression tests for Round 35 fixes:
1. HTTP MCP superpowers inspection/configuration tools load bound OdooSettings.
2. inspection.validate_inspection handles missing/malformed/future confirmed_at without TypeError.
3. mcp-server TraceStore validates trace_id against TRACE_ID_PATTERN before HTTP requests.
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Environment, EnvironmentGrant, User, encrypt_environment_password
from dybot.superpowers.engine import inspection
from dybot.superpowers.routes import register_superpowers_routes
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.mcp_gateway import mcp_data_scope, mcp_environment, mcp_token_environment, mcp_user


def _load_plugin_server():
    server_path = Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src" / "server.py"
    spec = importlib.util.spec_from_file_location("dybot_plugin_mcp_server_r35", server_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_http_mcp_inspection_prepare_loads_bound_odoo_settings(tmp_path, monkeypatch):
    db_url = os.environ.get("DYBOT_DATABASE_URL") or f"sqlite:///{tmp_path / 'r35.db'}"
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(ws_root))
    for key in ("APP_URL", "DB_NAME", "APP_LOGIN", "APP_PASSWORD", "DY_ODOO_ENVIRONMENT"):
        monkeypatch.delenv(key, raising=False)

    engine = create_engine(db_url)
    if db_url.startswith("sqlite:"):
        Base.metadata.create_all(engine)

    with Session(engine) as db, db.begin():
        db.add(User(username="r35_alice", password_hash="x", active=True))
        db.add(Environment(
            id="r35_env1",
            name="R35 Env 1",
            url="https://odoo.example.com",
            database="odoo_r35_db",
            login="admin",
            password_ref="",
            password_ciphertext=encrypt_environment_password("secret_pw"),
            active=True,
        ))
        db.flush()
        db.add(EnvironmentGrant(username="r35_alice", environment_id="r35_env1"))

    answers = ResearchAnswers(engine)
    answers.register_scope("r35_scope1", "r35_proj1", "r35_env1", owner="r35_alice")
    trace = MCPTrace(engine)

    app = FastAPI()
    mcp = FastMCP("test-r35")
    register_superpowers_routes(app, mcp, engine=engine, trace=trace, web_user=lambda: None, identify=lambda t, k: None)

    t1 = mcp_user.set("r35_alice")
    t2 = mcp_environment.set("r35_env1")
    t3 = mcp_token_environment.set("r35_env1")
    t4 = mcp_data_scope.set("r35_scope1")
    try:
        start_res = json.loads(mcp._tool_manager._tools["dy_trace_start"].fn(business_description="round35 test"))
        tid = start_res["trace_id"]

        odoo_info = json.loads(mcp._tool_manager._tools["dy_odoo_environment_info"].fn(trace_id=tid))
        assert odoo_info["configured"] is True
        assert odoo_info["environment"] == "r35_env1"
        assert len(odoo_info["connection_fingerprint"]) == 64

        prep_res = json.loads(
            mcp._tool_manager._tools["dy_inspection_prepare"].fn(
                trace_id=tid,
                module="expense",
                scope="Test Scope",
            )
        )
        assert prep_res["basis"]["environment"] == "r35_env1"
        assert prep_res["basis"]["connection_fingerprint"] == odoo_info["connection_fingerprint"]
    finally:
        mcp_data_scope.reset(t4)
        mcp_token_environment.reset(t3)
        mcp_environment.reset(t2)
        mcp_user.reset(t1)
        engine.dispose()


@pytest.mark.parametrize("bad_confirmed_at", [None, "", "not-a-timestamp", "2099-01-01T00:00:00+00:00"])
def test_validate_inspection_handles_invalid_confirmed_at_without_typeerror(tmp_path, bad_confirmed_at):
    fake_state = {
        "module": "expense",
        "scope_id": "s1",
        "scope": "Test",
        "scope_mode": "single",
        "template_revision": "rev1",
        "answer_version": "v1",
        "attachment_integrity": {"valid": True, "errors": []},
        "attachment_changes": [],
        "questions": [{"question_id": "Q001", "question": "Q1", "attachment_names": []}],
        "records": [{
            "question_id": "Q001",
            "revision": 1,
            "answer": "yes",
            "confirmed_at": bad_confirmed_at,
            "research_complete": True,
            "attachments": [],
        }],
    }
    report = {
        "basis": {
            "module": "expense",
            "scope_id": "s1",
            "environment": "env1",
            "template_revision": "rev1",
            "answer_version": "v1",
            "connection_fingerprint": "a" * 64,
        },
        "expected_checks": 1,
        "summary": "summary text",
        "records": [{
            "question_id": "Q001",
            "configuration_requirement": {
                "required": False,
                "reason": "not needed",
                "source_refs": [{"kind": "answer", "question_id": "Q001", "revision": 1}],
            },
            "result": "无需配置",
            "verification_method": "review",
            "reason": "ok",
            "verified_at": "2026-01-01T00:00:00+00:00",
            "answer_revision": 1,
            "requirements": [{
                "requirement_id": "R1",
                "text": "no config needed",
                "result": "不适用",
                "verification_target": "configuration",
                "source_refs": [{"kind": "answer", "question_id": "Q001", "revision": 1}],
                "evidence_refs": [{"kind": "odoo", "reference": "ev1", "trace_id": "tr-1", "model": "res.company"}],
            }],
        }],
    }
    with patch.object(inspection, "read_inspection_qa", return_value=fake_state), \
         patch.object(
             inspection,
             "configured_environment_info",
             return_value={"configured": True, "environment": "env1", "connection_fingerprint": "a" * 64},
         ):
        result = inspection.validate_inspection(tmp_path, report)

    assert result["valid"] is False
    assert any(err["path"] == "records[0].verified_at" for err in result["errors"])
    assert any(err["path"] == "records[0].requirements[0]" for err in result["errors"])


def test_mcp_server_trace_store_rejects_path_traversal(tmp_path, monkeypatch):
    plugin_server = _load_plugin_server()
    captured = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            captured.append(("GET", self.path))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"[]")

        def do_POST(self):
            captured.append(("POST", self.path))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("DYBOT_MCP_BASE_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("DYBOT_MCP_TOKEN", "secret-bearer-token")
        store = plugin_server.TraceStore(tmp_path)
        for bad_id in ("../../api/admin/users", "../foo", "tr/1", "tr?x=1", "", None):
            assert store.read(bad_id) == []
            assert store.append(bad_id, {"event": "tool.end"}) is False
        assert captured == []

        assert store.read("tr-valid_123") == []
        assert captured == [("GET", "/api/mcp-traces/tr-valid_123?after=0")]
    finally:
        httpd.shutdown()
        httpd.server_close()
