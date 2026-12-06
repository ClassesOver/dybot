"""Round 45 regression tests covering MCP, Trace, Runner, Project Memory, and Research Sources."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from dybot.project_data.project_memory import MemoryChange, MemoryConflict, MemoryRevision, ProjectMemory
from dybot.project_data.research_answers import ResearchAnswers
from dybot.project_data.research_workbooks import ResearchWorkbooks
from dybot.routes.runtime import CheckRequest
from dybot.routes.session import EnvironmentTokenRequest, Login, RevokeRequest
from dybot.runtime.store import Base, Store
from dybot.superpowers.engine import document_extract, source_archive, zoekt_service
from dybot.superpowers.engine.basic_memory import BasicMemoryAdapter
from dybot.testbot.browser import verified_run_page
from dybot.testbot.e2e_runner import execute_odoo_e2e_pytest
from dybot.runtime.runner import CheckError
from dybot.tools.catalog import Catalog
from dybot.tools.mcp_contract import upstream_session
from dybot.tools.mcp_gateway import MCPGateway
from dybot.tools.mcp_proxy import MCPProxy


def _load_research_sources():
    script = Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "skills" / "module-research" / "scripts" / "research_sources.py"
    spec = importlib.util.spec_from_file_location("research_sources_r45", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_store(tmp_path: Path) -> Store:
    store = Store(f"sqlite:///{(tmp_path / 'r45.db').as_posix()}")
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "pw")
    store.add_environment("env-a", "Env A", "https://odoo.example.com", "db_a", "admin", "ODOO_PW")
    store.grant_environment("alice", "env-a")
    return store


def test_research_sources_blocks_traversal_cycles_and_zip_bombs(tmp_path: Path):
    rs = _load_research_sources()
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET", encoding="utf-8")

    work = tmp_path / "work"
    work.mkdir()
    qa = work / "qa.md"
    qa.write_text(
        f"问：测试越界\n答：已确认\n附件：../secret.txt\n附件：{secret}\n附件：C:secret.txt\n\n"
        "问：测试自引用\n答：已确认\n附件：qa.md\n",
        encoding="utf-8",
    )
    parsed = rs.parse_source(qa, "expense")
    codes = [item["code"] for item in parsed["issues"]]
    assert codes.count("attachment_rejected") == 3
    assert "attachment_cycle_or_depth_exceeded" in codes
    # Ensure secret content never leaked into parsed records or detail_refs.
    assert "TOP_SECRET" not in json.dumps(parsed, ensure_ascii=False)

    # Oversized XLSX ZIP bomb is rejected before openpyxl loads it.
    bomb = work / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/big.xml", b"0" * (rs.MAX_XLSX_UNPACKED_BYTES + 1024))
    with pytest.raises(ValueError, match="32 MiB"):
        rs.parse_xlsx(bomb, "expense")


def test_document_extract_and_source_archive_hardening(tmp_path: Path, monkeypatch):
    # 1. ZIP bomb rejected by _validate_zip_package
    bomb = tmp_path / "bomb.docx"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", b"A" * (document_extract.MAX_ZIP_UNPACKED_BYTES + 1024))
    with pytest.raises(ValueError, match="64 MiB"):
        document_extract._validate_zip_package(bomb)

    # 2. _sanitized_ocr_env strips host secrets
    monkeypatch.setenv("DYBOT_DATABASE_URL", "postgres://secret")
    monkeypatch.setenv("DYBOT_MCP_TOKEN", "secret-token")
    env = document_extract._sanitized_ocr_env()
    assert "DYBOT_DATABASE_URL" not in env
    assert "DYBOT_MCP_TOKEN" not in env

    # 3. source_archive._safe rejects drive-relative, backslash, and NUL
    ws = tmp_path / "ws"
    ws.mkdir()
    with pytest.raises(ValueError):
        source_archive._safe(ws, "C:evil.txt")
    with pytest.raises(ValueError):
        source_archive._safe(ws, r"a\b.txt")
    with pytest.raises(ValueError):
        source_archive._safe(ws, "a\x00b.txt")

    # 4. source_archive.archive_source rejects oversized files
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 16)
    monkeypatch.setattr(source_archive, "MAX_SOURCE_ARCHIVE_BYTES", 8)
    with pytest.raises(ValueError, match="32 MiB"):
        source_archive.archive_source(ws, big, "expense")


def test_basic_memory_sanitizes_subprocess_env_in_both_copies(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DYBOT_DATABASE_URL", "postgres://top-secret")
    monkeypatch.setenv("DYBOT_MCP_TOKEN", "mcp-secret")
    monkeypatch.setenv("APP_PASSWORD", "odoo-secret")

    env = BasicMemoryAdapter(tmp_path)._environment()
    assert "DYBOT_DATABASE_URL" not in env
    assert "DYBOT_MCP_TOKEN" not in env
    assert "APP_PASSWORD" not in env
    assert env["BASIC_MEMORY_MCP_PROJECT"] == "dy-superpowers"

    # Verify plugin copy stays identical to engine copy
    repo_root = Path(__file__).resolve().parents[1]
    engine_src = (repo_root / "dybot/superpowers/engine/basic_memory.py").read_text(encoding="utf-8")
    plugin_src = (repo_root / "plugins/dybot/mcp-server/src/dybot_memory/basic_memory.py").read_text(encoding="utf-8")
    assert engine_src == plugin_src


def test_mcp_upstream_token_ref_runtime_guard_and_gateway_trace_sanitization(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://secret")

    # 1. upstream_session refuses forbidden token_ref at runtime
    async def _run():
        async with upstream_session("https://upstream.example.com/mcp", "DATABASE_URL"):
            pass

    with pytest.raises(ValueError, match="Upstream credential unavailable"):
        asyncio.run(_run())

    # 2. MCPProxy.relay refuses forbidden token_ref at runtime with 503
    store = _make_store(tmp_path)
    catalog = Catalog(store.engine)
    proxy = MCPProxy(catalog)
    binding = SimpleNamespace(id="b1", service_id="s1", environment_id="env-a", revision=1)
    upstream = SimpleNamespace(endpoint="https://upstream.example.com/mcp", token_ref="DATABASE_URL")
    credential = SimpleNamespace(username="alice", digest="dig", expires_at=None)
    sent = []

    async def _receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def _send(msg):
        sent.append(msg)

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}
    with patch.object(proxy, "_record_call", return_value=None):
        asyncio.run(proxy.relay(scope, _receive, _send, credential, binding, upstream))
    assert sent[0]["status"] == 503

    # 3. MCPGateway._record_http_trace sanitizes NUL and oversized tool names
    recorded = []
    trace_stub = SimpleNamespace(record_http_call=lambda *args, **kwargs: recorded.append((args, kwargs)))
    gw = MCPGateway(identify=lambda *a: None, catalog=catalog, scope_for_environment=lambda *a: None, trace=trace_stub)
    req_body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "a" * 120 + "\x00bad", "arguments": {"trace_id": "t\x001"}},
    }).encode()
    resp_body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode()
    gw._record_http_trace(req_body, resp_body, 200, credential, "env-a", None, 10)
    assert len(recorded) == 1
    args, _ = recorded[0]
    assert args[3] is None  # trace_id with NUL rejected
    assert len(args[4]) == 80 and "\x00" not in args[4]


def test_browser_role_password_ref_guard_and_e2e_rpc_line_limit(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://secret")
    batches = MagicMock()
    env = SimpleNamespace(id="env-a", url="https://odoo.example.com", database="db_a", login="admin", password_ciphertext=None)
    account = SimpleNamespace(login="role1", password_ciphertext=None, password_ref="DATABASE_URL", company_id=1)
    batches.browser_target.return_value = (env, account)
    with pytest.raises(CheckError, match="invalid_environment_credentials"):
        verified_run_page(MagicMock(), batches, "run-1", "accountant")

    # E2E rpc.jsonl oversized line is skipped safely without crashing
    rpc_calls = []
    script = (
        "import json, os\n"
        "from pathlib import Path\n"
        "def test_ok():\n"
        "    # Write one huge malformed line and one valid JSON line\n"
        "    import conftest\n"
        "    p = Path(conftest._RUNTIME['rpc_log_path'])\n"
        "    p.write_text('x' * 100000 + '\\n' + json.dumps({'service': 'object', 'status': 'ok'}) + '\\n', encoding='utf-8')\n"
        "    assert True\n"
    ).encode("utf-8")
    import hashlib
    digest = hashlib.sha256(script).hexdigest()
    receipt = execute_odoo_e2e_pytest(
        script,
        digest,
        env,
        roles={},
        reference="ref-r45",
        timeout=30,
        rpc_calls=rpc_calls,
    )
    assert receipt["outcome"] == "passed"
    assert rpc_calls == [{"service": "object", "status": "ok"}]


def test_zoekt_stop_process_falls_back_to_kill_on_timeout():
    proc = MagicMock()
    proc.poll.return_value = None
    proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="zoekt", timeout=3), 0]
    zoekt_service._stop_process(proc)
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert proc.wait.call_count == 2


def test_project_memory_workbooks_store_and_route_models_guards(tmp_path: Path):
    store = _make_store(tmp_path)
    answers = ResearchAnswers(store.engine)
    memory = ProjectMemory(store.engine)
    workbooks = ResearchWorkbooks(store.engine)

    # MemoryChange strict bool/int checks
    with pytest.raises(ValidationError):
        MemoryChange(request_id="r1", expected_revision=0, expected_content=None, content="x", confirmed="true")
    with pytest.raises(ValidationError):
        MemoryChange(request_id="r1", expected_revision=True, expected_content=None, content="x", confirmed=True)

    # NUL guards on ProjectMemory & ResearchWorkbooks & Store
    assert memory.read("alice", "scope-1", "notes.md", environment_id="env\x00a") is None
    assert memory.read("alice", "scope-1", "notes.md", revision=True) is None
    assert memory.list_files("alice", "scope-1", environment_id="env\x00a") is None
    assert memory.changes("alice", "scope-1", 0, 10, environment_id="env\x00a") is None
    assert workbooks.export("alice", "scope\x001", "ans-1") is None
    assert workbooks.stage("alice", "scope-1", "exp\x001", "art-1", "req-1") is None
    with pytest.raises(ValueError, match="NUL"):
        workbooks.stage("alice", "scope-1", "exp-1", "art-1", "req\x001")

    assert store.list_environment_tokens("alice", "env\x00a") == []
    store.revoke_environment_token("alice", "env\x00a", "tok\x001")

    # Sequence int32 limit guard on ProjectMemory.save
    answers.register_scope("scope-1", "project-1", "env-a")
    answers.grant("scope-1", "alice", True)
    memory.register_file("scope-1", "notes.md")
    with Session(store.engine) as db, db.begin():
        db.add(MemoryRevision(
            scope_id="scope-1",
            filename="notes.md",
            revision=1,
            sequence=2147483647,
            parent_revision=None,
            content="v1",
            sha256="a" * 64,
            username="alice",
            request_id="seed-max",
            request_digest="b" * 64,
        ))
        from dybot.project_data.project_memory import MemoryFile
        db.get(MemoryFile, ("scope-1", "notes.md")).latest = 1
    with pytest.raises(MemoryConflict, match="limit"):
        memory.save(
            "alice",
            "scope-1",
            "notes.md",
            MemoryChange(request_id="r-over", expected_revision=1, expected_content="v1", content="v2", confirmed=True),
        )

    # Route request models forbid extra fields, bool-as-int, and NUL
    with pytest.raises(ValidationError):
        Login(username="alice", password="pw", extra=1)
    with pytest.raises(ValidationError):
        RevokeRequest(token="tok", extra=1)
    with pytest.raises(ValidationError):
        EnvironmentTokenRequest(expires_in_days=True)
    with pytest.raises(ValidationError):
        EnvironmentTokenRequest(expires_in_days=1, extra=1)
    with pytest.raises(ValidationError):
        CheckRequest(request_id="req\x001")
    with pytest.raises(ValidationError):
        CheckRequest(request_id="req-1", extra=1)
