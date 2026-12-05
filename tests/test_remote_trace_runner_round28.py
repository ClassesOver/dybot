"""Regression tests for Round 28: RemoteTrace non-finite float rejection,
trace/backup runner symlink & trust_env hardening, and issue_tracking error tracing & long trace_id.
"""

from __future__ import annotations

import inspect
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import DataScope, ScopeMember
from dybot.runtime.store import Store
from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
from dybot.superpowers.engine.tools.issue_tracking import (
    _handle_issue_platform_search_read,
    resolve_module_owners,
)
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore
from dybot.tracing import runner as trace_runner
from dybot.tracing.remote_trace import RemoteTrace, TraceMetadata, TraceUpload, TraceUploadLine
from dybot.workspace import backup_runner


def _db_url(tmp_path: Path) -> str:
    return os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'round28.db'}"


def _init_store(tmp_path: Path) -> Store:
    url = _db_url(tmp_path)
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


def test_remote_trace_rejects_non_finite_output_and_normalizes_jsonl_constants(tmp_path: Path):
    # Direct model validation must reject NaN/Infinity in output.
    with pytest.raises(ValidationError):
        TraceMetadata(event="tool.result", trace_id="tr1", output={"score": float("nan")})
    with pytest.raises(ValidationError):
        TraceMetadata(event="tool.result", trace_id="tr1", output=[float("inf")])

    # Runner JSONL parser normalizes NaN/Infinity constants to None so PostgreSQL ingest succeeds.
    parsed = trace_runner.trace_metadata(
        b'{"event":"tool.result","trace_id":"tr1","output":{"score":NaN,"bound":Infinity}}\n'
    )
    assert parsed is not None
    assert parsed["output"] == {"score": None, "bound": None}

    store = _init_store(tmp_path)
    store.add_user("alice", "password123")
    store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "ODOO_PW")
    store.grant_environment("alice", "env1")
    with Session(store.engine) as db, db.begin():
        db.add(DataScope(id="scope1", project="proj1", environment_id="env1"))
        db.flush()
        db.add(ScopeMember(scope_id="scope1", username="alice", can_write=True))

    rt = RemoteTrace(store.engine)
    token = "t" * 40
    rt.register("src1", "scope1", "ws1", "alice", "r1", token)
    batch = TraceUpload(lines=[TraceUploadLine(offset=0, end=80, event=TraceMetadata(**parsed))])
    result = rt.ingest("src1", token, batch)
    assert result == {"cursor": 80}
    read_back = rt.read("alice", "src1", "tr1", 0, 10)
    assert read_back["events"][0]["output"] == {"score": None, "bound": None}


def test_sync_rotated_trace_skips_symlinks_and_runners_disable_trust_env(tmp_path: Path):
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"event":"secret.leak","trace_id":"tr_leak"}\n', encoding="utf-8")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    log_path = log_dir / "app.jsonl"
    os.symlink(outside, log_dir / "app.jsonl.1")

    uploaded = []

    class FakeResp:
        def __init__(self, data):
            self._d = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._d

    class FakeClient:
        def get(self, url):
            return FakeResp({"cursor": 0})

        def post(self, url, json):
            if url.endswith("/generations"):
                return FakeResp({"source_id": "gen1"})
            uploaded.append(json)
            return FakeResp({"cursor": json["lines"][-1]["end"]})

        def put(self, url, json):
            return FakeResp({})

    cursors = trace_runner.sync_rotated_trace(FakeClient(), "src1", log_path, tmp_path / "state.json")
    assert cursors == {}
    assert uploaded == []

    # Both CLI runners must pass trust_env=False to httpx.Client.
    assert "trust_env=False" in inspect.getsource(trace_runner.main)
    assert "trust_env=False" in inspect.getsource(backup_runner.main)


def test_issue_tracking_records_error_trace_and_handles_max_length_trace_id(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ts = TraceStore(ws, root=tmp_path / "codex")
    env_vars = {
        "ISSUE_TRACKING_URL": "https://issue.example.com",
        "ISSUE_TRACKING_DB_NAME": "db",
        "ISSUE_TRACKING_USER": "u",
        "ISSUE_TRACKING_PASSWORD": "p",
    }
    with patch.dict(os.environ, env_vars), patch(
        "dybot.superpowers.engine.tools.issue_tracking.OdooReadClient",
        side_effect=OdooRPCError("timeout", category="请求超时", request_id=7),
    ):
        with pytest.raises(ToolRequestError) as exc_info:
            _handle_issue_platform_search_read(
                "issue_platform_search_read",
                {"trace_id": "tr-issue-err", "model_name": "issue.tracking.project", "fields": ["id"]},
                ws,
                ts,
                "span1",
            )
        assert exc_info.value.code == -32603

    events = ts.read("tr-issue-err")
    assert [e["event"] for e in events] == ["issue_tracking.query", "issue_tracking.error"]
    assert events[1]["status"] == "error"
    assert events[1]["category"] == "timeout"
    assert events[1]["request_id"] == 7

    long_tid = "t" * 124
    with patch.dict(os.environ, env_vars), patch(
        "dybot.superpowers.engine.tools.issue_tracking.OdooReadClient",
    ) as mock_cls:
        mock_cls.return_value.search_read.side_effect = [
            [{"id": 1, "name": "P1", "line_module_ids": [10]}],
            [{"id": 10, "module_id": [1, "总账"], "person_in_charge_id": [2, "张三"]}],
        ]
        owners = resolve_module_owners(ws, "bot1", ["general-ledger"], long_tid, ts)
    assert owners == {"general-ledger": "张三"}
    long_events = ts.read(long_tid)
    assert [e["event"] for e in long_events] == [
        "issue_tracking.query",
        "issue_tracking.read",
        "issue_tracking.query",
        "issue_tracking.read",
    ]
    assert {e["span_id"] for e in long_events} == {"project", "module-lines"}
