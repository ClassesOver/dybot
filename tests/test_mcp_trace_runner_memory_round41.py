"""Regression tests for Round 41 fixes across session routes, McpServerAdapter,
ArtifactService, ResearchWorkbooks, and ResearchAnswers.
"""

from __future__ import annotations

import asyncio
import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.artifacts import ArtifactService
from dybot.project_data.research_answers import ResearchAnswers
from dybot.project_data.research_workbooks import read_workbook, render_workbook
from dybot.runtime.store import Store
from dybot.tools.core import FunctionContext, FunctionDefinition, FunctionRegistry, FunctionResult
from dybot.tools.mcp_server import McpServerAdapter


def _init_store(tmp_path: Path, name: str = "round41.db") -> Store:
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


def test_session_routes_no_store_and_422_on_int32_token_expiry(tmp_path: Path):
    store = _init_store(tmp_path, "sess_r41.db")
    try:
        store.add_user("alice", "alice-password")
        store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "PW")
        store.grant_environment("alice", "env1")

        with TestClient(create_app(store), base_url="https://testserver") as client:
            with patch("dybot.runtime.store.time.time", return_value=2_000_000_000):
                login_resp = client.post("/api/session", json={"username": "alice", "password": "alice-password"})
                assert login_resp.status_code == 200
                assert "no-store" in login_resp.headers.get("cache-control", "")
                csrf = login_resp.json()["csrf_token"]

                sess_resp = client.get("/api/session")
                assert sess_resp.status_code == 200
                assert "no-store" in sess_resp.headers.get("cache-control", "")

                # Post-2028 timestamp where expires_in_days=3650 overflows 32-bit int
                tok_resp = client.post(
                    "/api/environments/env1/mcp-tokens",
                    headers={"X-CSRF-Token": csrf},
                    json={"expires_in_days": 3650},
                )
                assert tok_resp.status_code == 422
    finally:
        store.engine.dispose()


def test_mcp_server_adapter_rejects_nan_structured_content():
    registry = FunctionRegistry()
    registry.register(FunctionDefinition(
        name="nan_fn", description="returns nan", input_schema={"type": "object"},
        output_schema={"type": "object"}, publish=True,
    ), lambda *a, **kw: None)

    class FakeService:
        def __init__(self, reg):
            self.registry = reg

        async def invoke(self, name, arguments, context, published_only=True):
            return FunctionResult(content=(), structured_content={"score": float("nan")})

    adapter = McpServerAdapter(
        FakeService(registry),
        lambda: FunctionContext(subject="alice", environment_id="env1"),
        name="test-adapter",
    )
    res = asyncio.run(adapter.call_tool("nan_fn", {}))
    assert res.isError is True
    assert res.content[0].text == "invalid_result"


def test_workbook_rejects_nan_and_zip_bomb_and_handles_empty_cells():
    questions = [{"id": "q1", "number": "1", "text": "Question 1"}]
    answer = SimpleNamespace(items={"q1": {"value": "yes", "attachments": []}})
    xlsx = render_workbook("exp-1", answer, questions)
    parsed = read_workbook(xlsx, "exp-1", questions)
    assert parsed == {"q1": {"value": "yes", "attachments": []}}

    # Inject NaN into the answer JSON cell
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(xlsx))
    book["Answers"]["D2"] = "NaN"
    buf = io.BytesIO()
    book.save(buf)
    with pytest.raises(ValueError, match="Non-standard JSON constant"):
        read_workbook(buf.getvalue(), "exp-1", questions)

    # Zip entry count bomb (>200 entries) rejected
    bomb = io.BytesIO()
    with ZipFile(bomb, "w") as zf:
        for i in range(205):
            zf.writestr(f"e{i}.txt", b"")
    with pytest.raises(ValueError, match="too many archive entries"):
        read_workbook(bomb.getvalue(), "exp-1", questions)


def test_artifacts_and_research_answers_guard_nul_bytes(tmp_path: Path):
    store = _init_store(tmp_path, "nul_r41.db")
    try:
        arts = ArtifactService(store.engine)
        assert arts.list("alice", "run\x001") is None
        assert arts.read("alice", "art\x001") is None

        ans = ResearchAnswers(store.engine)
        assert ans.read("alice", "scope\x001", "a1") is None
        assert ans.read("alice", "scope1", "a\x001") is None
        assert ans.list("alice", "scope\x001") is None
        assert ans.history("alice", "scope\x001", "a1") is None
        assert ans.download("alice", "scope\x001", "art1") is None
        assert ans.download("alice", "scope1", "art\x001") is None
    finally:
        store.engine.dispose()
