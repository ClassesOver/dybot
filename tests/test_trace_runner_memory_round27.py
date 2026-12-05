"""Regression tests for Round 27: trace non-finite floats, E2E cleanup_ok=False reconciliation,
E2E artifact symlink/bounded-read safety, and WorkspaceMemory lock-file symlink rejection.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session

from dybot.runtime.store import Run, Store
from dybot.superpowers.engine.memory import WorkspaceMemory
from dybot.superpowers.engine.trace import TraceStore, sanitize_trace_event
from dybot.superpowers.tracing import MCPTrace
from dybot.testbot.batches import Batches, CaseReference, Target, WriteSlot
from dybot.testbot.case_store import CaseInput, Cases
from dybot.testbot.e2e_runner import e2e_completion, execute_odoo_e2e_pytest
from dybot.testbot.repositories import Repositories, RepositoryScriptSave


def _db_url(tmp_path: Path) -> str:
    return os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'round27.db'}"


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


def test_trace_sanitizes_non_finite_floats_for_postgres_and_jsonl(tmp_path: Path):
    store = _init_store(tmp_path)
    store.add_user("alice", "password123")
    store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "ODOO_PW")
    store.grant_environment("alice", "env1")

    trace = MCPTrace(store.engine)
    trace_id = trace.start("alice", "env1", None, "Non-finite float handling")
    trace.append(
        "alice", "env1", None, trace_id,
        {
            "event": "tool.result",
            "tool": "t1",
            "status": "ok",
            "duration_ms": float("nan"),
            "percentage": float("inf"),
            "output": {"score": float("inf"), "items": [float("-inf"), 1.25]},
        },
    )
    events = trace.read("alice", "env1", None, trace_id)
    result_event = next(e for e in events if e.get("event") == "tool.result")
    assert "duration_ms" not in result_event
    assert "percentage" not in result_event
    assert result_event["output"] == {"score": None, "items": [None, 1.25]}

    # Local TraceStore also writes valid RFC 8259 JSON with no NaN/Infinity tokens.
    ws = tmp_path / "ws"
    ws.mkdir()
    local_store = TraceStore(ws, root=tmp_path / "codex")
    path = local_store.append(
        "tr-local-nan",
        {
            "event": "tool.result",
            "tool": "t1",
            "status": "ok",
            "duration_ms": float("nan"),
            "output": {"x": float("nan")},
        },
    )
    raw = path.read_text(encoding="utf-8")
    assert "NaN" not in raw and "Infinity" not in raw
    parsed = json.loads(raw.splitlines()[0])
    assert "duration_ms" not in parsed
    assert parsed["output"] == {"x": None}

    sanitized = sanitize_trace_event({"event": "custom", "duration_ms": float("-inf"), "count": 3, "valid": True})
    assert "duration_ms" not in sanitized
    assert sanitized["count"] == 3
    assert sanitized["valid"] is True


def test_e2e_unconfirmed_cleanup_keeps_write_slot_and_requires_reconciliation(tmp_path: Path):
    store = _init_store(tmp_path)
    store.add_user("alice", "password123")
    store.add_environment("env1", "Env 1", "https://odoo.example.com", "db1", "admin", "ODOO_PW")
    store.grant_environment("alice", "env1")

    batches = Batches(store.engine)
    batches.set_case_edit_grant("env1", "alice", True)
    batches.register_database("env1", "odoo_prod_phys")
    cases = Cases(store.engine)
    cases.create("alice", "env1", CaseInput(id="c1", expected_revision=0, module="sale", steps="step1"))
    repos = Repositories(batches)
    repo = repos.ensure_default("alice", "env1")
    script = repos.save_script(
        "alice",
        repo["id"],
        RepositoryScriptSave(
            path="test_e2e.py",
            expected_revision=0,
            content=(
                "import pytest\n"
                "@pytest.mark.case('c1')\n"
                "def test_x(record_assertion):\n"
                "    record_assertion('e2e_passed', True)\n"
            ),
            cases=[CaseReference(case_id="c1", revision=1)],
        ),
    )
    batches.start(
        "alice",
        [Target(environment_id="env1", script_id=script["script_id"], revision=script["script_revision"])],
        "req-e2e-reconcile",
        max_retries=2,
    )
    claim = batches.claim_odoo_e2e_pytest("runner-1")
    assert claim is not None

    completion, _ = e2e_completion(None, b"", ())
    assert completion.cleanup_ok is False
    batches.complete_odoo_e2e_pytest(claim, completion, b"runner crashed")

    with Session(store.engine) as db:
        run_after = db.get(Run, claim.run_id)
        slot_after = db.scalar(select(WriteSlot).where(WriteSlot.run_id == claim.run_id))
        assert run_after.status == "reconciling"
        assert run_after.lease_token is None
        assert run_after.lease_until is None
        assert slot_after is not None

    events = batches.get_events("alice", claim.run_id)["events"]
    kinds = [ev["kind"] for ev in events]
    assert "reconciliation_requested" in kinds
    assert "physical_database_claim_released" not in kinds
    assert "retry_scheduled" not in kinds


def test_e2e_runner_ignores_symlinked_artifacts_and_redacts_across_512k_boundary(tmp_path: Path):
    secret_file = tmp_path / "host_secret.txt"
    secret_file.write_text("TOP_SECRET_HOST_DATA", encoding="utf-8")
    secret_value = "SUPER_SECRET_PASSWORD_123456"

    class FakePopen:
        def __init__(self, cmd, cwd, env, **kw):
            meta_dir = Path(cwd).parent / "meta"
            art_dir = meta_dir / "artifacts"
            os.symlink(secret_file, art_dir / "leak.txt")
            # Place secret straddling the 512 KiB boundary in a text artifact.
            prefix = b"A" * (512 * 1024 - 10)
            (art_dir / "boundary.log").write_bytes(prefix + secret_value.encode("utf-8") + b"TAIL")
            self.stdout = io.BytesIO(b"")
            self.args = cmd
            self.pid = 99999

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    pkg = b"def test_ok(): pass\n"
    env_obj = SimpleNamespace(
        id="env1", url="https://odoo.example.com", database="db1", login="admin", password_ref="TEST_PW",
    )
    extra: dict[str, bytes] = {}
    with patch.dict(os.environ, {"TEST_PW": secret_value}), patch(
        "dybot.testbot.e2e_runner.subprocess.Popen", FakePopen
    ):
        receipt = execute_odoo_e2e_pytest(
            pkg,
            sha256(pkg).hexdigest(),
            env_obj,
            roles={"r1": {"login": "u1", "password_ref": "TEST_PW"}},
            reference="E2E-symlink-test",
            extra_artifacts=extra,
        )
    assert receipt["outcome"] == "passed"
    assert "leak.txt" not in extra
    assert "boundary.log" in extra
    assert len(extra["boundary.log"]) == 512 * 1024
    assert b"SUPER_SECR" not in extra["boundary.log"]
    assert extra["boundary.log"].endswith(b"*" * 10)


def test_workspace_memory_rejects_symlinked_lock_file_in_engine_and_plugin(tmp_path: Path):
    plugin_mem_path = Path("plugins/dybot/mcp-server/src/dybot_memory/memory.py").resolve()
    spec = importlib.util.spec_from_file_location("plugin_dybot_memory_r27", plugin_mem_path)
    # Load plugin package cleanly via sys.path so relative imports resolve.
    import sys

    plugin_src = str(Path("plugins/dybot/mcp-server/src").resolve())
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    from dybot_memory.memory import WorkspaceMemory as PluginWorkspaceMemory

    for label, cls in (("engine", WorkspaceMemory), ("plugin", PluginWorkspaceMemory)):
        ws = tmp_path / f"ws_{label}"
        (ws / ".dy_superpowers").mkdir(parents=True)
        outside = tmp_path / f"outside_{label}.txt"
        outside.write_text("original", encoding="utf-8")
        os.symlink(outside, ws / ".dy_superpowers" / "preferences.md.lock")
        wm = cls(ws)
        with pytest.raises(ValueError, match="lock file cannot be a symlink"):
            wm.write("preferences.md", "hello", confirmed=True)
