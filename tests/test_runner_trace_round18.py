"""Regression tests for Round 18 runner/trace fixes."""

from __future__ import annotations

import os
import pytest

from dybot.runtime.store import Base, Store
from dybot.superpowers.tracing import MCPTrace
from dybot.testbot.batches import Batches, Target
from dybot.testbot.reports import AssertionPlan, CasePlan


def _make_store(tmp_path):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt18.db'}"
    store = Store(url)
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "pw")
    store.add_environment("env_rt18", "Env RT18", "https://odoo.example.com", "db_rt18", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt18")
    return store


def test_mcp_trace_enforces_environment_grant_and_user_active_when_scope_is_none(tmp_path):
    store = _make_store(tmp_path)
    try:
        trace = MCPTrace(store.engine)
        trace.record_http_call("alice", "env_rt18", None, "tr-env-only", "odoo_search", "ok", 25)
        trace.record_http_call("alice", None, None, "tr-local-only", "local_tool", "ok", 10)

        assert len(trace.list("alice", environment_id="env_rt18")) == 1
        assert len(trace.read("alice", "env_rt18", None, "tr-env-only", exact_context=True)) == 1
        assert len(trace.read("alice", None, None, "tr-env-only", exact_context=False)) == 1

        # Revoking the environment grant blocks list, read (exact and non-exact), and delete.
        store.revoke_environment("alice", "env_rt18")
        assert trace.list("alice", environment_id="env_rt18") == []
        assert trace.read("alice", "env_rt18", None, "tr-env-only", exact_context=True) == []
        assert trace.read("alice", None, None, "tr-env-only", exact_context=False) == []
        assert trace.delete("alice", "env_rt18", None, "tr-env-only") is False

        # Unscoped trace remains readable while user is active, then blocked when disabled.
        assert len(trace.list("alice", trace_id="tr-local-only")) == 1
        assert len(trace.read("alice", None, None, "tr-local-only", exact_context=True)) == 1

        store.disable_user("alice")
        assert trace.list("alice") == []
        assert trace.read("alice", None, None, "tr-local-only", exact_context=True) == []
        assert trace.delete("alice", None, None, "tr-local-only") is False
    finally:
        store.engine.dispose()


def test_append_run_log_skips_empty_utf8_truncation_and_bounds_sequence(tmp_path):
    store = _make_store(tmp_path)
    try:
        batches = Batches(store.engine)
        batches.register_script("manual_script", "1", "a" * 64, (
            CasePlan(id="c1", revision=1, assertions=(AssertionPlan(id="a1", expected=True),)),
        ))
        target = Target(environment_id="env_rt18", script_id="manual_script", revision="1")
        batch = batches.start("alice", [target], "req-rt18-log")
        run_id = batch["runs"][0]["id"]

        r1 = batches.append_run_log(run_id, "a" * 32, 1, "x" * (512 * 1024 - 1))
        assert r1["accepted"] is True and r1["truncated"] is False

        # Remaining budget is 1 byte, smaller than a 3-byte UTF-8 char; must reject instead of inserting empty chunks.
        r2 = batches.append_run_log(run_id, "a" * 32, 2, "中文日志A")
        r3 = batches.append_run_log(run_id, "a" * 32, 3, "中文日志B")
        assert r2 == {"accepted": False, "duplicate": False, "truncated": True, "sequence": 2}
        assert r3 == {"accepted": False, "duplicate": False, "truncated": True, "sequence": 3}

        logs = batches.get_run_logs("alice", run_id)
        assert logs["latest_sequence"] == 1
        assert all(chunk["content"] != "" for chunk in logs["chunks"])

        with pytest.raises(ValueError, match="sequence"):
            batches.append_run_log(run_id, "a" * 32, 2147483648, "overflow")
    finally:
        store.engine.dispose()


def test_list_batches_bounds_offset(tmp_path):
    store = _make_store(tmp_path)
    try:
        batches = Batches(store.engine)
        with pytest.raises(ValueError, match="offset"):
            batches.list_batches("alice", offset=2**63)
        with pytest.raises(ValueError, match="offset"):
            batches.list_batches("alice", offset=2147483648)
        assert batches.list_batches("alice", offset=0) == []
    finally:
        store.engine.dispose()
