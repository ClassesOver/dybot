"""Regression tests for Round 43 fixes:
1. HTTP Superpowers MCP preserves/validates caller trace_context.environment instead of overwriting mismatch.
2. dy_odoo_record_create/update validate trace_context.environment and connection_fingerprint.
3. PublishAccount.password_ref blocks sensitive host env vars at model and runtime layers.
4. RemoteEmbedder enforces SSRF/endpoint origin validation; SemanticIndex rejects symlinks and escapes SQLite URIs.
5. knowledge.read("live:...") enforces relative path, symlink, suffix allowlist, and 2 MiB size limit.
6. issue_tracking/inspection/knowledge tools cap recursion depth, QA windows, and map KeyError to -32602.
7. dy_trace_event blocks odoo.configuration and inspection.* server audit events and requires TRACE_CODE_PATTERN.
8. inspection.report.export_pdf trace result ('已生成'/'已存在') is preserved by sanitize_trace_event.
9. Testbot webhook test rate limit is isolated per user so unauthorized callers cannot lock out owners.
10. Testbot cases reject NUL bytes and MCP delete/restore enforce int32 revision bounds.
11. Environment create/update validate URL/fields, PUT catches EnvironmentValidationError -> 422, plugin validates DYBOT_PUBLIC_HOST.
12. QA workbook _load enforces ZIP entry/unpacked-size bounds; qa_imports caps file size & symlinks; HTTP import rejects drive-relative/backslash/NUL paths.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dybot.api import create_app
from dybot.envs_management.service import EnvironmentManagement, EnvironmentValidationError
from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Store
from dybot.superpowers.engine import configuration, knowledge, qa_imports, qa_workbook
from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError, OdooSettings, settings_scope
from dybot.superpowers.engine.semantic import RemoteEmbedder, SemanticIndex, SemanticUnavailable
from dybot.superpowers.engine.tools.inspection import _handle_inspection_prepare
from dybot.superpowers.engine.tools.issue_tracking import _handle_issue_platform_search_read
from dybot.superpowers.engine.tools.knowledge import (
    MAX_QA_SEARCH_WINDOWS,
    _handle_knowledge_read,
    _handle_knowledge_search,
)
from dybot.superpowers.engine.tools.memory import _handle_trace_event
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore, sanitize_trace_event
from dybot.testbot.case_store import CaseImportError, CaseInput, CaseUpdateRequest, Cases
from dybot.wkf.odoo import PublishAccount, PublicationUnavailable, _resolve_publisher_password


def _make_store_and_app(tmp_path: Path, monkeypatch):
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(workspaces))
    monkeypatch.setenv("DYBOT_ENV_SECRET_KEY", "test-secret-key-round43")
    store = Store(f"sqlite:///{tmp_path / 'round43.db'}")
    app = create_app(store)
    Base.metadata.create_all(store.engine)
    store.add_user("admin", "admin-password-1234")
    store.set_environment_admin("admin", True)
    store.add_user("alice", "alice-password-1234")
    store.add_user("mallory", "mallory-password-1234")
    store.add_environment("env-a", "Env A", "https://odoo-a.example:443", "db-a", "odoo", "PW_A")
    store.grant_environment("alice", "env-a")
    ResearchAnswers(store.engine).register_scope("scope-a", "proj-a", "env-a", owner="alice")
    return store, app, workspaces


def _mcp_call(client: TestClient, token: str, name: str, arguments: dict, req_id: int = 1):
    return client.post(
        "/dybot/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )


def _start_trace(client: TestClient, token: str, req_id: int = 1) -> str:
    resp = _mcp_call(client, token, "dy_trace_start", {"business_description": "round43 test"}, req_id=req_id)
    assert resp.status_code == 200
    payload = resp.json()
    text = payload["result"]["content"][0]["text"]
    return json.loads(text)["trace_id"]


def test_http_superpowers_rejects_mismatched_trace_context_environment_and_drive_relative_import(
    tmp_path: Path, monkeypatch
):
    store, app, _ = _make_store_and_app(tmp_path, monkeypatch)
    token, _ = store.issue("alice", "mcp", environment_id="env-a")

    with TestClient(app, base_url="https://testserver") as client:
        trace_id = _start_trace(client, token, req_id=1)

        mismatch = _mcp_call(
            client,
            token,
            "dy_odoo_environment_info",
            {"trace_id": trace_id, "trace_context": {"environment": "env-prod"}},
            req_id=2,
        )
        assert mismatch.status_code == 200
        body = mismatch.json()
        assert body["result"]["isError"] is True
        assert "environment" in body["result"]["content"][0]["text"]

        for bad_path in ("C:secret.csv", r"sub\secret.csv", "a\x00.csv"):
            bad_imp = _mcp_call(
                client,
                token,
                "dy_research_answers_import",
                {"trace_id": trace_id, "path": bad_path, "mode": "attachment_only"},
                req_id=3,
            )
            assert bad_imp.status_code == 200
            imp_body = bad_imp.json()
            assert imp_body["result"]["isError"] is True
            assert "relative" in imp_body["result"]["content"][0]["text"]


def test_configuration_write_validates_environment_and_connection_fingerprint(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = OdooSettings("https://odoo.example:443", "db1", "user1", "pw1", trust_configured_endpoint=True)
    base_args = {
        "trace_id": "tr-1",
        "environment": {"url": "https://odoo.example:443", "database": "db1"},
        "model": "res.partner",
        "company_id": 1,
        "values": {"name": "Test"},
        "idempotency_key": "idem-1",
        "confirmed": False,
        "dry_run": True,
    }
    with settings_scope(settings, "env-a"):
        with pytest.raises(OdooConfigurationError, match="trace_context.environment"):
            configuration.write_configuration(
                ws, "create", {**base_args, "trace_context": {"environment": "env-other"}}
            )
        with pytest.raises(OdooConfigurationError, match="连接身份已变化"):
            configuration.write_configuration(
                ws, "create", {**base_args, "trace_context": {"connection_fingerprint": "deadbeef" * 8}}
            )


def test_wkf_publisher_password_ref_blocks_sensitive_host_env_vars(monkeypatch):
    for forbidden in (
        "DYBOT_SESSION_SECRET",
        "DYBOT_ENV_SECRET_KEY",
        "DYBOT_DATABASE_URL",
        "DATABASE_URL",
        "SECRET_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "PATH",
        "PYTHONPATH",
    ):
        with pytest.raises(ValidationError):
            PublishAccount(login="pub", password_ref=forbidden)

        monkeypatch.setenv(forbidden, "top-secret-value")
        legacy = SimpleNamespace(login="pub", password_ref=forbidden)
        with pytest.raises(PublicationUnavailable, match="Invalid publisher password_ref"):
            _resolve_publisher_password(legacy)

    monkeypatch.setenv("CUSTOM_ODOO_PUB_PW", "ok-pub-secret")
    valid = PublishAccount(login="pub", password_ref="CUSTOM_ODOO_PUB_PW")
    assert _resolve_publisher_password(valid) == "ok-pub-secret"


def test_remote_embedder_blocks_ssrf_and_semantic_index_handles_special_uri_chars(tmp_path: Path):
    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://[::ffff:169.254.169.254]/v1/embeddings",
        "http://0.0.0.0:8080/v1/embeddings",
        "https://user:pass@embed.example.com/v1/embeddings",
        "https://embed.example.com:99999/v1/embeddings",
        "https://embed.example.com/v1/embeddings?x=1",
    ):
        with pytest.raises(SemanticUnavailable, match="地址无效"):
            RemoteEmbedder(bad_url, "tok", "model-1")

    assert RemoteEmbedder("https://embed.example.com/v1/embeddings", "tok", "model-1").model == "model-1"

    # Special chars (# and spaces) in path should not break read-only SQLite URI parsing.
    special_dir = tmp_path / "dir #1 %20"
    special_dir.mkdir()
    db_path = special_dir / "sem #1.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE metadata (key TEXT, value TEXT)")
    conn.execute("INSERT INTO metadata VALUES ('format', 'wrong-format')")
    conn.commit()
    conn.close()
    # Should open cleanly and fail on format version (not URI/corruption error).
    with pytest.raises(SemanticUnavailable, match="版本不符"):
        SemanticIndex(db_path)


def test_semantic_index_rejects_symlink_db(tmp_path: Path):
    real_db = tmp_path / "real.db"
    real_db.write_bytes(b"placeholder")
    link_db = tmp_path / "link.db"
    try:
        link_db.symlink_to(real_db)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise
    with pytest.raises(SemanticUnavailable, match="符号链接"):
        SemanticIndex(link_db)


def test_knowledge_live_read_enforces_allowlist_and_size_limit(tmp_path: Path, monkeypatch):
    src_root = tmp_path / "src"
    src_root.mkdir()
    secret_env = src_root / ".env"
    secret_env.write_text("SECRET=123\n", encoding="utf-8")
    env_digest = hashlib.sha256(b"SECRET=123\n").hexdigest()
    env_payload = base64.urlsafe_b64encode(json.dumps(".env").encode()).decode().rstrip("=")

    big_py = src_root / "huge.py"
    big_content = b"x" * (2 * 1024 * 1024 + 10)
    big_py.write_bytes(big_content)
    big_digest = hashlib.sha256(big_content).hexdigest()
    big_payload = base64.urlsafe_b64encode(json.dumps("huge.py").encode()).decode().rstrip("=")

    ok_py = src_root / "ok.py"
    ok_py.write_text("VALUE = 1\n", encoding="utf-8")
    ok_digest = hashlib.sha256(b"VALUE = 1\n").hexdigest()
    ok_payload = base64.urlsafe_b64encode(json.dumps("ok.py").encode()).decode().rstrip("=")

    monkeypatch.setenv("DY_HRP_SOURCE_ROOT", str(src_root))

    assert knowledge.read(f"live:{env_digest}:{env_payload}")["found"] is False
    assert knowledge.read(f"live:{big_digest}:{big_payload}")["found"] is False
    ok_result = knowledge.read(f"live:{ok_digest}:{ok_payload}")
    assert ok_result["found"] is True
    assert ok_result["content"] == "VALUE = 1\n"


def test_domain_tools_handle_deep_nesting_keyerror_and_qa_window_cap(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    deep: list = ["a", "=", 1]
    for _ in range(30):
        deep = [deep]
    with pytest.raises(ToolRequestError) as exc_deep:
        _handle_issue_platform_search_read(
            "dy_issue_platform_search_read",
            {"trace_id": "tr-1", "model_name": "issue.item", "fields": ["id"], "domain": deep},
            ws,
            store,
            "sp-1",
        )
    assert exc_deep.value.code == -32602

    for handler, tool_name in (
        (_handle_issue_platform_search_read, "dy_issue_platform_search_read"),
        (_handle_inspection_prepare, "dy_inspection_prepare"),
        (_handle_knowledge_read, "dy_knowledge_read"),
    ):
        with pytest.raises(ToolRequestError) as exc_missing:
            handler(tool_name, {"trace_id": "tr-1"}, ws, store, "sp-1")
        assert exc_missing.value.code == -32602

    # Verify QA multi-window search caps windows at MAX_QA_SEARCH_WINDOWS.
    import dybot.superpowers.engine.tools.knowledge as k_tool

    long_context = "A" * (512 * (MAX_QA_SEARCH_WINDOWS + 10))
    basis = {
        "module": "expense",
        "scope_id": "sc1",
        "answer_version": "v1",
        "question_ids": ["Q1"],
        "template_revision": "rev1",
        "answer_revisions": {"Q1": "r1"},
        "readiness": {"Q1": "ready"},
    }
    monkeypatch.setattr(k_tool, "_qa_search_inputs", lambda _ws, _args: ("费用", long_context, "path", basis))
    monkeypatch.setattr(
        k_tool,
        "read_qa",
        lambda _ws, _m, _s: {"answer_version": "v1", "template_revision": "rev1", "attachment_changes": []},
    )
    search_calls = []

    def fake_search(q, **kw):
        search_calls.append(kw.get("context"))
        return {"results": [], "count": 0, "semantic": {"status": "skipped"}, "lexical": {"status": "ok"}}

    monkeypatch.setattr(k_tool.knowledge_lib, "search", fake_search)
    res = _handle_knowledge_search(
        "dy_knowledge_search",
        {"trace_id": "tr-1", "qa_module": "expense", "scope_id": "sc1", "question_id": "Q1"},
        ws,
        store,
        "sp-1",
    )
    assert len(search_calls) == MAX_QA_SEARCH_WINDOWS
    assert res["qa_window_count"] == MAX_QA_SEARCH_WINDOWS
    assert res["qa_windows_truncated"] is True


def test_dy_trace_event_blocks_configuration_inspection_events_and_malformed_names(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    for forbidden in (
        "odoo.configuration",
        "inspection.validate",
        "inspection.report.save",
        "inspection.report.read",
        "inspection.report.export_pdf",
        "odoo.query ",
        "invalid event name",
    ):
        with pytest.raises(ToolRequestError) as exc:
            _handle_trace_event("dy_trace_event", {"trace_id": "tr-1", "event": {"event": forbidden}}, ws, store, "sp-1")
        assert exc.value.code == -32602

    # Valid custom event still succeeds.
    ok = _handle_trace_event("dy_trace_event", {"trace_id": "tr-1", "event": {"event": "custom.note"}}, ws, store, "sp-1")
    assert ok["stored"] is True

    # export_pdf trace results ('已生成', '已存在') are preserved by sanitize_trace_event.
    for val in ("已生成", "已存在"):
        sanitized = sanitize_trace_event({"event": "inspection.report.export_pdf", "result": val})
        assert sanitized["result"] == val


def test_webhook_test_rate_limit_isolated_per_user(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DYBOT_WEBHOOK_TEST_RATE_LIMIT", "2")
    store, app, _ = _make_store_and_app(tmp_path, monkeypatch)

    with TestClient(app, base_url="https://testserver") as client:
        # Mallory logs in and spams webhook/test for a workflow ID she cannot access.
        assert client.post("/api/session", json={"username": "mallory", "password": "mallory-password-1234"}).status_code == 200
        csrf_m = client.get("/api/session").json()["csrf_token"]
        headers_m = {"X-CSRF-Token": csrf_m}
        assert client.post("/api/test-workflows/wf-target/webhook/test", headers=headers_m).status_code == 404
        assert client.post("/api/test-workflows/wf-target/webhook/test", headers=headers_m).status_code == 404
        assert client.post("/api/test-workflows/wf-target/webhook/test", headers=headers_m).status_code == 429

        # Alice logs in cleanly and must NOT be rate-limited by Mallory's calls.
        assert client.post("/api/session", json={"username": "alice", "password": "alice-password-1234"}).status_code == 200
        csrf_a = client.get("/api/session").json()["csrf_token"]
        resp_a = client.post("/api/test-workflows/wf-target/webhook/test", headers={"X-CSRF-Token": csrf_a})
        assert resp_a.status_code == 404


def test_testbot_cases_reject_nul_and_int32_overflow(tmp_path: Path, monkeypatch):
    store, _, _ = _make_store_and_app(tmp_path, monkeypatch)
    cases = Cases(store.engine)

    with pytest.raises(ValidationError):
        CaseInput(id="c\x001", expected_revision=0, module="m", steps="do thing")
    with pytest.raises(ValidationError):
        CaseUpdateRequest(expected_revision=1, steps="bad\x00step")

    assert cases.get("alice", "env-a", "c\x001") is None
    with pytest.raises(CaseImportError):
        cases.delete("alice", "env-a", "c1", 2147483647)
    with pytest.raises(CaseImportError):
        cases.restore("alice", "env-a", "c1", 2147483647, 1)


def test_environment_create_update_validation_and_public_host_sanitization(tmp_path: Path, monkeypatch):
    store, app, _ = _make_store_and_app(tmp_path, monkeypatch)
    mgmt = EnvironmentManagement(store.engine)

    with pytest.raises(EnvironmentValidationError):
        mgmt.create({
            "id": "env-bad", "name": "Bad", "url": "javascript:alert(1)",
            "database": "db", "login": "u", "password": "pw",
        })

    with TestClient(app, base_url="https://testserver") as client:
        assert client.post("/api/session", json={"username": "admin", "password": "admin-password-1234"}).status_code == 200
        csrf = client.get("/api/session").json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}

        # PUT /api/admin/environments/{id} returns 422 (not 500) on invalid URL or NUL.
        bad_update = client.put(
            "/api/admin/environments/env-a",
            headers=headers,
            json={
                "name": "Env A",
                "url": "javascript:alert(1)",
                "database": "db-a",
                "login": "odoo",
                "active": True,
            },
        )
        assert bad_update.status_code == 422

        # DYBOT_PUBLIC_HOST containing newline must not inject into plugin .env.
        monkeypatch.setenv("DYBOT_PUBLIC_HOST", "https://good.example\nEVIL=1")
        bad_plugin = client.get("/api/admin/dybot-plugin")
        assert bad_plugin.status_code == 500


def test_qa_workbook_zip_bomb_and_qa_imports_size_guards(tmp_path: Path):
    # 1. ZIP bomb with > 200 entries rejected by qa_workbook._load before openpyxl opens it.
    many_entries = io.BytesIO()
    with zipfile.ZipFile(many_entries, "w", zipfile.ZIP_DEFLATED) as zf:
        for idx in range(205):
            zf.writestr(f"e{idx}.xml", "x")
    many_entries.seek(0)
    with pytest.raises(ValueError, match="安全上限"):
        qa_workbook._load(many_entries)

    # 2. ZIP bomb with unpacked size > 32 MiB rejected before openpyxl opens it.
    huge_unpacked = io.BytesIO()
    with zipfile.ZipFile(huge_unpacked, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * (33 * 1024 * 1024))
    huge_unpacked.seek(0)
    with pytest.raises(ValueError, match="安全上限"):
        qa_workbook._load(huge_unpacked)

    # 3. qa_imports rejects oversized files (> 16 MiB) and NUL paths.
    ws = tmp_path / "ws"
    ws.mkdir()
    big_csv = ws / "huge.csv"
    big_csv.write_bytes(b"a,b\n" + b"1,2\n" * (4 * 1024 * 1024 + 100))
    with pytest.raises(ValueError, match="16 MiB"):
        qa_imports.import_upload(ws, "huge.csv", mode="attachment_only")
    with pytest.raises(ValueError, match="导入路径无效"):
        qa_imports.import_upload(ws, "a\x00.csv", mode="attachment_only")
