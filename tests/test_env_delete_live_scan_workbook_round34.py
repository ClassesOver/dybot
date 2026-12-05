"""Regression tests for Round 34 fixes:
1. EnvironmentManagement.delete() registers all dependent tables (MCPTraceEvent,
   TraceSource, MemoryFile, WorkbookExport, BackupEvent, RestorePreview, Artifact,
   ResearchSelection) so cascade delete works even when dybot.api is not imported.
2. knowledge._live_scan_sources() skips symlinks and files escaping DY_HRP_SOURCE_ROOT.
3. qa_store.parse_qa_workbook() always closes the opened openpyxl workbook on error.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from dybot.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Environment, EnvironmentGrant, Store, User
from dybot.superpowers.engine import knowledge, qa_store, qa_workbook
from dybot.superpowers.tracing import MCPTrace


def _make_store(tmp_path):
    env_url = os.environ.get("DYBOT_DATABASE_URL")
    url = env_url or f"sqlite:///{tmp_path / 'round34.db'}"
    store = Store(url)
    if not env_url:
        Base.metadata.create_all(store.engine)
    return store, url


def test_environment_delete_cascades_trace_and_memory_without_api_import(tmp_path):
    store, db_url = _make_store(tmp_path)
    engine = store.engine
    try:
        with Session(engine) as db, db.begin():
            if db.get(User, "alice_r34") is None:
                db.add(User(username="alice_r34", active=True, password_hash="x"))
            if db.get(Environment, "env-r34-del") is None:
                db.add(Environment(
                    id="env-r34-del", name="Del Env", url="https://odoo.example.com",
                    database="db_del", login="admin", password_ref="PW_DEL", active=True,
                ))
            db.flush()
            if db.get(EnvironmentGrant, ("alice_r34", "env-r34-del")) is None:
                db.add(EnvironmentGrant(username="alice_r34", environment_id="env-r34-del"))

        ResearchAnswers(engine).register_scope("scope-r34-del", "proj-del", "env-r34-del", owner="alice_r34")
        pm = ProjectMemory(engine)
        pm.register_file("scope-r34-del", "notes.md")
        pm.save(
            "alice_r34", "scope-r34-del", "notes.md",
            MemoryChange(
                request_id="req-r34-mem", expected_revision=0, expected_content=None,
                content="project memory content", confirmed=True,
            ),
        )
        MCPTrace(engine).start("alice_r34", "env-r34-del", "scope-r34-del", "trace before delete")
    finally:
        engine.dispose()

    # Run EnvironmentManagement.delete in a clean subprocess without importing dybot.api.
    child_code = f"""
import sys
from dybot.runtime.store import Store
from dybot.envs_management.service import EnvironmentManagement
s = Store({db_url!r})
try:
    EnvironmentManagement(s.engine).delete('env-r34-del')
finally:
    s.engine.dispose()
"""
    res = subprocess.run(
        [sys.executable, "-c", child_code],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"

    verify_store = Store(db_url)
    try:
        with Session(verify_store.engine) as db:
            assert db.get(Environment, "env-r34-del") is None
    finally:
        verify_store.engine.dispose()


def test_live_scan_sources_skips_symlinks_outside_root(tmp_path, monkeypatch):
    src_root = tmp_path / "src"
    src_root.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET_CANARY_R34 = 'outside-secret'\n", encoding="utf-8")
    (src_root / "leak.py").symlink_to(outside)
    (src_root / "legit.py").write_text("LEGIT_CANARY_R34 = 'inside-ok'\n", encoding="utf-8")

    monkeypatch.setenv("DY_HRP_SOURCE_ROOT", str(src_root))

    leaked = knowledge._live_scan_sources("SECRET_CANARY_R34", None, 5)
    assert leaked == []

    legit = knowledge._live_scan_sources("LEGIT_CANARY_R34", None, 5)
    assert len(legit) == 1
    assert legit[0]["path"] == "legit.py"


def test_parse_qa_workbook_closes_book_on_validation_error(tmp_path, monkeypatch):
    dummy = tmp_path / "invalid.xlsx"
    dummy.write_bytes(b"placeholder")
    closed = []

    class _FakeBook:
        def close(self):
            closed.append(True)

    monkeypatch.setattr(qa_workbook, "metadata_from", lambda _path: (_FakeBook(), {"module": "expense", "format": "bad"}))

    with pytest.raises(ValueError):
        qa_store.parse_qa_workbook(tmp_path, dummy)

    assert closed == [True]
