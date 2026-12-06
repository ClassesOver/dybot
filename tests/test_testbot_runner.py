import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.artifacts import ArtifactService
from dybot.runtime.runner import run_test_once
from dybot.runtime.store import Run, Store
from dybot.testbot.batches import Batches, Completion, ODOO_CHECK, ODOO_CHECK_REVISION, Target


def test_builtin_testbot_executes_and_archives_only_with_current_lease(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_RUNNER_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'runner.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_environment("a", "A", "https://odoo.example", "a", "readonly", "ODOO_PASSWORD")
    store.grant_environment("alice", "a")
    batches = Batches(store.engine)
    batches.register_odoo_check()
    target = Target(environment_id="a", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION)

    def start(key):
        batch = batches.start("alice", [target], key)
        assert batch["runs"][0]["status"] == "test_queued"
        return batch["id"], batch["runs"][0]["id"]

    batch_id, run_id = start("first")
    assert store.claim_check() is None
    if url.startswith("postgresql"):
        barrier = Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            return Batches(store.engine).claim_odoo_check()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim), pool.submit(claim)]
            claims = [result for future in futures if (result := future.result(timeout=10))]
        assert len(claims) == 1
        stale = claims[0]
    else:
        stale = batches.claim_odoo_check()
    assert stale.run_id == run_id
    assert batches.claim_odoo_check() is None
    with Session(store.engine) as db, db.begin():
        db.execute(update(Run).where(Run.id == run_id).values(lease_until=0))
    assert batches.complete_odoo_check(stale, Completion(outcome="execution_error")) is None
    assert run_test_once(store, probe=lambda environment: {"uid": 7})
    assert not run_test_once(store, probe=lambda environment: {"uid": 8})
    batch = batches.get("alice", batch_id)
    assert batch["all_passed"]
    evidence = batch["runs"][0]["result"]["cases"][0]["assertions"][0]["evidence"]
    assert evidence["reference"] == "res.users:7"
    assert len(ArtifactService(store.engine).list("alice", run_id)) == 2

    failed_batch, _ = start("missing-secret")
    monkeypatch.delenv("ODOO_PASSWORD", raising=False)
    assert run_test_once(store)
    failed = batches.get("alice", failed_batch)
    assert not failed["all_passed"]
    assert failed["runs"][0]["result"]["diagnostic"] == "missing_credentials"

    _, revoked = start("revoked")
    store.disable_user("alice")

    def unexpected_probe(_):
        raise AssertionError("Revoked account must not reach Odoo")

    assert run_test_once(store, probe=unexpected_probe)
    assert store.get_run("alice", revoked) is None
    with Session(store.engine) as db:
        assert db.get(Run, revoked).result["result"] == "not_executed"
