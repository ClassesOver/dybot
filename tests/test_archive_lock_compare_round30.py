"""Regression tests for Round 30: defusedxml DTD rejection in source_archive,
symlink rejection in record_lock / qa_save_control, and same-millisecond
baseline selection in Batches.compare().
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from defusedxml.common import DefusedXmlException
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.runtime.store import Store
from dybot.superpowers.engine import qa_save_control
from dybot.superpowers.engine.source_archive import _clean_asset, archive_source
from dybot.superpowers.engine.storage import record_lock
from dybot.testbot.batches import (
    CHECK_ASSERTION,
    CHECK_CASE,
    ODOO_CHECK,
    ODOO_CHECK_REVISION,
    Batches,
    Completion,
    Target,
    TestRunEvent,
)
from dybot.testbot.reports import Evidence
from dybot.testbot.repositories import Dispatch, Repositories, WorkflowCreate


def _db_url(tmp_path: Path) -> str:
    return os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'round30.db'}"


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


def test_source_archive_rejects_dtd_xml_assets(tmp_path: Path):
    xml_with_dtd = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>'
        b'<root><p>&lol2;</p></root>'
    )
    with pytest.raises(DefusedXmlException):
        _clean_asset({"name": "evil.xml", "data": xml_with_dtd}, [])

    ws = tmp_path / "ws"
    ws.mkdir()
    src = tmp_path / "doc.txt"
    src.write_text("source", encoding="utf-8")

    def fake_extractor(_path):
        return {
            "units": [{"id": "u1", "kind": "text", "locator": "p1", "content": "hello"}],
            "assets": [{"name": "evil.xml", "locator": "a1", "data": xml_with_dtd}],
            "inventory": {},
            "issues": [],
        }

    manifest = archive_source(ws, src, "expense", extractor=fake_extractor)
    assert manifest["status"] == "partial"
    assert list((ws / manifest["path"] / "assets").iterdir()) == []
    issues_path = ws / manifest["path"] / "issues.json"
    assert "asset_text_redaction_failed" in issues_path.read_text(encoding="utf-8")


def test_record_lock_and_qa_save_control_reject_symlinks(tmp_path: Path):
    plugin_src = str(Path("plugins/dybot/mcp-server/src").resolve())
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    from dybot_memory.storage import record_lock as plugin_record_lock

    outside = tmp_path / "outside.txt"
    outside.write_text("original", encoding="utf-8")

    for label, lock_fn in (("engine", record_lock), ("plugin", plugin_record_lock)):
        target = tmp_path / f"{label}.json"
        os.symlink(outside, tmp_path / f"{label}.json.lock")
        with pytest.raises(ValueError, match="lock file cannot be a symlink"):
            with lock_fn(target):
                pass

    owner_target = tmp_path / "save.json"
    os.symlink(outside, tmp_path / "save.owner")
    with pytest.raises(ValueError, match="符号链接"):
        with qa_save_control._owner(owner_target):
            pass

    ws = tmp_path / "ws_save"
    saves_dir = ws / ".dy_superpowers" / "research-saves" / "expense"
    saves_dir.mkdir(parents=True)
    os.symlink(outside, saves_dir / "linked.json")
    assert qa_save_control.active_for_draft(ws, "expense", "draft-1") is False


def test_batches_compare_finds_prior_passing_batch_in_same_millisecond(tmp_path: Path):
    store = _init_store(tmp_path)
    store.add_user("alice", "password123")
    store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "ODOO_PW")
    store.grant_environment("alice", "env1")

    batches = Batches(store.engine)
    batches.set_case_edit_grant("env1", "alice", True)
    batches.register_odoo_check()
    repos = Repositories(batches)
    repo = repos.ensure_default("alice", "env1")
    wf = repos.create_workflow(
        "alice",
        repo["id"],
        WorkflowCreate(
            name="wf1",
            request_id="wf-req-1",
            targets=[Target(environment_id="env1", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION)],
        ),
    )
    b1 = repos.dispatch("alice", wf["id"], Dispatch(request_id="d1"))
    b2 = repos.dispatch("alice", wf["id"], Dispatch(request_id="d2"))
    first, second = (b1, b2) if b1["id"] < b2["id"] else (b2, b1)
    with Session(store.engine) as db, db.begin():
        db.execute(
            update(TestRunEvent).where(TestRunEvent.kind == "run_created").values(occurred_at_ms=1700000000000)
        )

    for _ in range(2):
        claim = batches.claim_odoo_check("r1")
        assert claim is not None
        if claim.batch_id == first["id"]:
            batches.complete_odoo_check(
                claim,
                Completion(
                    outcome="completed",
                    cleanup_ok=True,
                    evidence=(
                        Evidence(
                            case_id=CHECK_CASE,
                            assertion_id=CHECK_ASSERTION,
                            actual=True,
                            source="verified_rpc",
                            reference="res.users:1",
                        ),
                    ),
                ),
            )
        else:
            batches.complete_odoo_check(claim, Completion(outcome="execution_error", diagnostic="boom"))

    diff = batches.compare("alice", second["id"])
    assert diff["baseline_batch_id"] == first["id"]
    assert len(diff["unverified"]) == 1
