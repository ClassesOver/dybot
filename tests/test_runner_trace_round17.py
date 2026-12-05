"""Regression tests for Round 17 runner/trace fixes."""

from __future__ import annotations

import os
from threading import Lock
from time import time
from types import SimpleNamespace

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from dybot.runtime.runner import _make_log_flusher
from dybot.runtime.store import Base, Run, Store
from dybot.testbot.batches import Batches, Target, WriteSlot
from dybot.testbot.reports import AssertionPlan, CasePlan


def _make_store(tmp_path):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt17.db'}"
    store = Store(url)
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "pw")
    store.add_environment("env_rt17", "Env RT17", "https://odoo.example.com", "db_rt17", "admin", "secret_pw")
    store.grant_environment("alice", "env_rt17")
    batches = Batches(store.engine)
    batches.register_database("env_rt17", "phys-rt17")
    batches.register_script("manual_script", "1", "a" * 64, (
        CasePlan(id="c1", revision=1, assertions=(AssertionPlan(id="a1", expected=True),)),
    ))
    return store, batches


def test_sweep_expired_leases_reloads_concurrently_renewed_slot(tmp_path):
    store, batches = _make_store(tmp_path)
    try:
        target = Target(environment_id="env_rt17", script_id="manual_script", revision="1")
        batch = batches.start("alice", [target], "req-sweep-renew")
        run_id = batch["runs"][0]["id"]
        batches.claim_write(run_id, reference="ref-1")

        now = int(time())
        with Session(store.engine) as db, db.begin():
            db.execute(update(WriteSlot).where(WriteSlot.run_id == run_id).values(expires_at=now - 10))

        orig_execute = Session.execute
        hook_fired = False
        ws_table = WriteSlot.__tablename__
        is_sqlite = store.engine.dialect.name == "sqlite"

        def hooked_execute(self, stmt, *args, **kwargs):
            nonlocal hook_fired
            res = orig_execute(self, stmt, *args, **kwargs)
            if not hook_fired and f"FROM {ws_table} JOIN runs" in str(stmt):
                hook_fired = True
                renew = update(WriteSlot).where(WriteSlot.run_id == run_id).values(expires_at=now + 600)
                if is_sqlite:
                    orig_execute(self, renew, execution_options={"synchronize_session": False})
                else:
                    with Session(store.engine) as db2, db2.begin():
                        db2.execute(renew)
            return res

        Session.execute = hooked_execute
        try:
            result = batches.sweep_expired_leases(now=now)
        finally:
            Session.execute = orig_execute

        assert hook_fired
        assert result == {"expired_cancellations": 0, "reconciling_marked": 0}
        with Session(store.engine) as db:
            run_after = db.get(Run, run_id)
            slot_after = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
            assert run_after.status == "awaiting_results"
            assert slot_after.expires_at == now + 600
    finally:
        store.engine.dispose()


def test_make_log_flusher_restores_utf8_decoder_state_on_transient_failure(tmp_path):
    store, batches = _make_store(tmp_path)
    try:
        target = Target(environment_id="env_rt17", script_id="manual_script", revision="1")
        batch = batches.start("alice", [target], "req-flusher-utf8")
        run_id = batch["runs"][0]["id"]
        claim = SimpleNamespace(run_id=run_id, attempt_id="2" * 32)

        # 16382 ASCII bytes + 3-byte UTF-8 char '中' splits the character across the 16384-byte chunk boundary.
        payload_text = "x" * 16382 + "中" + "y" * 10
        log_buf = bytearray(payload_text.encode("utf-8"))
        flusher = _make_log_flusher(batches, claim, log_buf, Lock())

        orig_append = batches.append_run_log
        failed = {"once": False}

        def flaky_append(*args, **kwargs):
            if not failed["once"]:
                failed["once"] = True
                raise RuntimeError("transient db error")
            return orig_append(*args, **kwargs)

        batches.append_run_log = flaky_append
        try:
            flusher()
            flusher(final=True)
        finally:
            batches.append_run_log = orig_append

        logs = batches.get_run_logs("alice", run_id)
        combined = "".join(item["content"] for item in logs["chunks"])
        assert combined == payload_text
        assert "\ufffd" not in combined
    finally:
        store.engine.dispose()


def test_pytest_should_stop_handles_none_lease_until():
    run = SimpleNamespace(status="test_running", lease_token="tok-1", lease_until=None)
    assert Batches._pytest_should_stop(run, "tok-1") is True
