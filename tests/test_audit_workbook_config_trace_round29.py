"""Regression tests for Round 29: recovery inventory includes mcp_trace_events,
ResearchWorkbooks.export requires write access on an active environment, and
_handle_configuration_write traces odoo.configuration errors on OdooRPCError.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import AnswerChange, DataScope, ResearchAnswers, ScopeMember
from dybot.project_data.research_definition import Question, TemplateDefinition
from dybot.project_data.research_templates import ResearchTemplates
from dybot.project_data.research_workbooks import ResearchWorkbooks, WorkbookExport
from dybot.runtime.store import Environment, Store
from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError
from dybot.superpowers.engine.tools.configuration import _handle_configuration_write
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore
from dybot.workspace.backup import BackupEvent


def _db_url(tmp_path: Path) -> str:
    return os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'round29.db'}"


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


def test_recovery_inventory_includes_mcp_trace_events_in_fresh_process(tmp_path: Path):
    store = _init_store(tmp_path)
    url = str(store.engine.url)
    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "from sqlalchemy import create_engine; "
                "from dybot.workspace.recovery_audit import capture_recovery_inventory; "
                f"inv = capture_recovery_inventory(create_engine({url!r})); "
                "assert 'mcp_trace_events' in inv['sections'], list(inv['sections']); "
                "print('OK')"
            ),
        ],
        env=os.environ.copy(),
        text=True,
    )
    assert output.strip() == "OK"


def test_research_workbook_export_requires_write_permission_and_active_environment(tmp_path: Path):
    store = _init_store(tmp_path)
    store.add_user("writer", "password123")
    store.add_user("reader", "password123")
    store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "ODOO_PW")
    store.grant_environment("writer", "env1")
    store.grant_environment("reader", "env1")
    with Session(store.engine) as db, db.begin():
        db.add(DataScope(id="scope1", project="proj1", environment_id="env1"))
        db.flush()
        db.add(ScopeMember(scope_id="scope1", username="writer", can_write=True))
        db.add(ScopeMember(scope_id="scope1", username="reader", can_write=False))

    templates = ResearchTemplates(store.engine)
    defn = TemplateDefinition(title="T1", questions=(Question(id="q1", number="1", text="Question 1"),))
    rev = templates.publish("tpl1", "proj1", "sale", 0, defn)
    templates.activate("env1", "tpl1", rev, 0)

    answers = ResearchAnswers(store.engine)
    answers.save("writer", "scope1", "ans1", AnswerChange(request_id="r1", expected_revision=0, template_id="tpl1"))

    workbooks = ResearchWorkbooks(store.engine)

    # Read-only member must be rejected without writing WorkbookExport or BackupEvent.
    assert workbooks.export("reader", "scope1", "ans1") is None
    with Session(store.engine) as db:
        assert db.scalars(select(WorkbookExport)).all() == []
        assert len(db.scalars(select(BackupEvent).where(BackupEvent.scope_id == "scope1")).all()) == 1

    # Active writer succeeds.
    exported = workbooks.export("writer", "scope1", "ans1")
    assert exported is not None

    # Deactivating the environment blocks further exports.
    with Session(store.engine) as db, db.begin():
        db.get(Environment, "env1").active = False
    assert workbooks.export("writer", "scope1", "ans1") is None
    with Session(store.engine) as db:
        assert len(db.scalars(select(WorkbookExport)).all()) == 1


def test_configuration_write_emits_error_trace_on_odoo_rpc_error(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ts = TraceStore(ws, root=tmp_path / "codex")
    with patch(
        "dybot.superpowers.engine.tools.configuration.write_configuration",
        side_effect=OdooRPCError("rpc failed", category="权限拒绝", request_id=9),
    ):
        with pytest.raises(ToolRequestError) as exc_info:
            _handle_configuration_write(
                "dy_odoo_record_create",
                {"trace_id": "tr-cfg-err", "model": "res.partner", "values": {"name": "A"}},
                ws,
                ts,
                "span-cfg",
            )
        assert exc_info.value.code == -32603

    events = ts.read("tr-cfg-err")
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "odoo.configuration"
    assert ev["operation"] == "create"
    assert ev["status"] == "error"
    assert ev["model"] == "res.partner"
    assert ev["field_count"] == 1
    assert ev["category"] == "permission_denied"
    assert ev["request_id"] == 9
    assert ev["span_id"] == "span-cfg"
