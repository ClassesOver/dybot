"""Regression tests for Round 22 workspace / trace / backup fixes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.plugin_management.project_data.research_answers import DataScope, ScopeMember
from dybot.plugin_management.workspace.backup import BackupConflict, WorkspaceBackups
from dybot.runtime.store import Environment, Store
from dybot.superpowers.engine.trace import TraceStore
from dybot.superpowers.workspace import workspace_access_for_scope


def test_workspace_access_for_scope_blocks_writes_on_disabled_environment(tmp_path, monkeypatch):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt22.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(ws_root))

    store = Store(url)
    try:
        store.add_user("alice", "pw")
        store.add_environment("env_rt22", "Env RT22", "https://odoo.example.com", "db_rt22", "admin", "secret_pw")
        store.grant_environment("alice", "env_rt22")
        with Session(store.engine) as db, db.begin():
            db.add(DataScope(id="scope-rt22", project="proj-rt22", environment_id="env_rt22"))
            db.add(ScopeMember(scope_id="scope-rt22", username="alice", can_write=True, can_restore=True))

        ws_path, can_write = workspace_access_for_scope(store.engine, "alice", "env_rt22", "scope-rt22", write=True)
        assert ws_path.name == "scope-rt22" and can_write is True

        with Session(store.engine) as db, db.begin():
            db.execute(update(Environment).where(Environment.id == "env_rt22").values(active=False))

        with pytest.raises(ValueError, match="Project data scope not found"):
            workspace_access_for_scope(store.engine, "alice", "env_rt22", "scope-rt22", write=True)

        # Read-only historical access remains allowed.
        ro_path, _ = workspace_access_for_scope(store.engine, "alice", "env_rt22", "scope-rt22", write=False)
        assert ro_path.name == "scope-rt22"
    finally:
        store.engine.dispose()


def test_trace_store_read_handles_naive_timestamps_and_skips_symlinks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    root = tmp_path / "codex"
    ts = TraceStore(ws, root=root)
    ts.append("tr-mix", {"event": "tool.start", "tool": "dy_memory_read", "status": "running"})

    trace_file = next(ts.directory.glob("tr-mix.*.jsonl"))
    with trace_file.open("a", encoding="utf-8") as fh:
        fh.write('{"event":"custom","timestamp":"2026-12-05T12:00:00","trace_id":"tr-mix"}\n')

    # Add a symlinked trace file that must be ignored by read().
    external = tmp_path / "external.jsonl"
    external.write_text('{"event":"leaked","timestamp":"2026-12-05T12:00:05Z","trace_id":"tr-mix"}\n', encoding="utf-8")
    (ts.directory / "tr-mix.2026-12-04.jsonl").symlink_to(external)

    records = ts.read("tr-mix")
    events = [item.get("event") for item in records]
    assert "tool.start" in events
    assert "custom" in events
    assert "leaked" not in events


def test_workspace_backups_blob_and_acknowledge_bound_sequence(tmp_path, monkeypatch):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt22_bk.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")

    store = Store(url)
    try:
        store.add_user("alice", "pw")
        store.add_environment("env_rt22", "Env RT22", "https://odoo.example.com", "db_rt22", "admin", "secret_pw")
        with Session(store.engine) as db, db.begin():
            db.add(DataScope(id="scope-rt22", project="proj-rt22", environment_id="env_rt22"))

        backups = WorkspaceBackups(store.engine)
        backups.register("scope-rt22", "runner-1", "t" * 40)

        assert backups.blob("scope-rt22", 2147483648, "a" * 64, "t" * 40) is None
        assert backups.blob("scope-rt22", 0, "a" * 64, "t" * 40) is None

        with pytest.raises(BackupConflict, match="sequence"):
            backups.acknowledge("scope-rt22", 2147483648, "a" * 64, "t" * 40)
        with pytest.raises(BackupConflict, match="sequence"):
            backups.acknowledge("scope-rt22", 0, "a" * 64, "t" * 40)
    finally:
        store.engine.dispose()
