"""Regression tests for Round 23 runner / store / Odoo JSON-RPC fixes."""

from __future__ import annotations

import os
import time

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.runtime.store import Run, Store
from dybot.superpowers.engine.odoo_jsonrpc import OdooRPCError, OdooReadClient, OdooSettings


def test_finish_check_rejects_expired_lease_and_store_enforces_user_active(tmp_path, monkeypatch):
    url = os.environ.get("DYBOT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'rt23.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")

    store = Store(url)
    try:
        store.add_user("alice", "pw")
        store.add_environment("env_rt23", "Env RT23", "https://odoo.example.com", "db_rt23", "admin", "secret_pw")
        store.grant_environment("alice", "env_rt23")

        started = store.start_check("alice", "env_rt23", "req-exp-1")
        assert started is not None
        run_id, lease, env, issue = store.claim_check()
        assert run_id == started["id"] and env is not None and issue is None

        # Expire the lease and verify finish_check() refuses to overwrite the run.
        with Session(store.engine) as db, db.begin():
            db.execute(update(Run).where(Run.id == run_id).values(lease_until=int(time.time()) - 60))

        store.finish_check(run_id, lease, "succeeded", {"uid": 2})
        still_running = store.get_run("alice", run_id)
        assert still_running is not None
        assert still_running["status"] == "running"
        assert still_running["result"] is None

        # Re-claiming with a valid lease allows finish_check() to succeed.
        reclaimed_id, new_lease, _, _ = store.claim_check()
        assert reclaimed_id == run_id and new_lease != lease
        store.finish_check(reclaimed_id, new_lease, "succeeded", {"uid": 2})
        finished = store.get_run("alice", run_id)
        assert finished is not None and finished["status"] == "succeeded"

        # Disabling the user blocks environments(), get_run(), and start_check().
        store.disable_user("alice")
        assert store.environments("alice") == []
        assert store.get_run("alice", run_id) is None
        assert store.start_check("alice", "env_rt23", "req-disabled-user") is None
    finally:
        store.engine.dispose()


def test_odoo_read_client_rejects_boolean_jsonrpc_id(monkeypatch):
    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"jsonrpc": "2.0", "id": True, "result": 7}

    class FakeSession:
        trust_env = True

        def post(self, *args, **kwargs):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setenv("APP_URL", "https://odoo.example.com")
    settings = OdooSettings(url="https://odoo.example.com", database="db", username="u", password="p")
    with pytest.raises(OdooRPCError, match="格式无效"):
        OdooReadClient(settings, session_factory=FakeSession)
