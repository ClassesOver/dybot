"""Regression tests for Round 20 project memory fixes."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.plugin_management.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.plugin_management.project_data.research_answers import DataScope, ScopeMember
from dybot.runtime.store import Base, Environment, Store
from dybot.superpowers.engine.basic_memory import BasicMemoryAdapter as EngineBasicMemoryAdapter
from dybot.superpowers.engine.memory import WorkspaceMemory as EngineWorkspaceMemory

PLUGIN_SRC = str(Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src")
if PLUGIN_SRC not in sys.path:
    sys.path.insert(0, PLUGIN_SRC)

from dybot_memory.basic_memory import BasicMemoryAdapter as PluginBasicMemoryAdapter
from dybot_memory.memory import WorkspaceMemory as PluginWorkspaceMemory


@pytest.mark.parametrize("adapter_cls", [EngineBasicMemoryAdapter, PluginBasicMemoryAdapter])
def test_local_fallback_searches_module_markdown_files(tmp_path, adapter_cls):
    mod_dir = tmp_path / ".dy_superpowers" / "modules" / "expense"
    mod_dir.mkdir(parents=True)
    (mod_dir / "research.md").write_text("# 报销模块\n\n审批流使用二级会签\n", encoding="utf-8")
    other_dir = tmp_path / ".dy_superpowers" / "modules" / "sale"
    other_dir.mkdir(parents=True)
    (other_dir / "research.md").write_text("# 销售模块\n\n审批流使用二级会签\n", encoding="utf-8")

    adapter = adapter_cls(tmp_path, command="/nonexistent/basic-memory")
    result = adapter.search("二级会签", module="expense")
    assert result["backend"] == "local-fallback"
    assert result["available"] is False
    assert result["total_matches"] == 1
    assert result["results"] == [{"name": "research.md", "matches": ["审批流使用二级会签"], "module": "expense"}]


def test_project_memory_save_rejects_disabled_environment(tmp_path):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt20.db'}"
    store = Store(url)
    try:
        Base.metadata.create_all(store.engine)
        store.add_user("alice", "pw")
        store.add_environment("env_rt20", "Env RT20", "https://odoo.example.com", "db_rt20", "admin", "secret_pw")
        store.grant_environment("alice", "env_rt20")
        with Session(store.engine) as db, db.begin():
            db.add(DataScope(id="scope-rt20", project="proj-rt20", environment_id="env_rt20"))
            db.add(ScopeMember(scope_id="scope-rt20", username="alice", can_write=True, can_restore=True))

        pm = ProjectMemory(store.engine)
        pm.register_file("scope-rt20", "decisions.md")

        first = pm.save(
            "alice", "scope-rt20", "decisions.md",
            MemoryChange(request_id="req-1", expected_revision=0, expected_content=None,
                         content="initial decision", confirmed=True),
        )
        assert first is not None and first["revision"] == 1

        with Session(store.engine) as db, db.begin():
            db.execute(update(Environment).where(Environment.id == "env_rt20").values(active=False))

        blocked = pm.save(
            "alice", "scope-rt20", "decisions.md",
            MemoryChange(request_id="req-2", expected_revision=1, expected_content="initial decision",
                         content="should be blocked", confirmed=True),
        )
        assert blocked is None

        # Historical read remains available for authorized user.
        existing = pm.read("alice", "scope-rt20", "decisions.md")
        assert existing is not None and existing["revision"] == 1
    finally:
        store.engine.dispose()


@pytest.mark.parametrize("memory_cls", [EngineWorkspaceMemory, PluginWorkspaceMemory])
def test_workspace_memory_rejects_symlinks_and_nul_bytes(tmp_path, memory_cls):
    mem_dir = tmp_path / ".dy_superpowers"
    mem_dir.mkdir()
    decisions = mem_dir / "decisions.md"
    decisions.write_text("original decision", encoding="utf-8")
    prefs = mem_dir / "preferences.md"
    prefs.symlink_to(decisions)

    wm = memory_cls(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        wm.read("preferences.md")
    with pytest.raises(ValueError, match="symlink"):
        wm.write("preferences.md", "hijack", confirmed=True, expected_content="original decision")

    with pytest.raises(ValueError, match="NUL"):
        wm.write("profile.md", "hello\x00world", confirmed=True)
