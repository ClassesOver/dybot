"""Regression tests for Round 52 scheduled workflow isolation and webhook delivery NUL sanitization."""

from time import time
from uuid import uuid4

from sqlalchemy.orm import Session

from dybot.runtime.store import EnvironmentGrant
from dybot.testbot.batches import Batch, Batches, TestWebhookDelivery, TestWorkflow
from dybot.testbot.notifications import _deliver_with_retries
from dybot.testbot.repositories import (
    Repositories, RepositoryCreate, RepositoryScriptSave, WorkflowCreate,
)


def test_dispatch_due_schedules_isolates_failed_workflow_without_starving_queue(migrated_store):
    store = migrated_store
    batches = Batches(store.engine)
    repos = Repositories(batches)

    user = f"sched_u_{uuid4().hex[:8]}"
    env_id = f"sched-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "Sched Env", "https://odoo.example", "db1", "admin", "secret")
    store.grant_environment(user, env_id)
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, (user, env_id)).test_case_edit = True

    repo = repos.create(user, RepositoryCreate(environment_id=env_id, slug="sched-repo", name="Sched Repo"))
    script = repos.save_script(user, repo["id"], RepositoryScriptSave(
        path="tests/test_ok.py",
        content="def test_ok():\n    assert True\n",
        expected_revision=0,
    ))

    now = int(time())
    wf_bad = repos.create_workflow(user, repo["id"], WorkflowCreate(
        name="Bad WF", request_id=f"wf-bad-{uuid4().hex[:6]}",
        targets=[{"environment_id": env_id, "script_id": script["script_id"], "revision": script["script_revision"]}],
        schedule_interval_seconds=300,
    ))
    wf_good = repos.create_workflow(user, repo["id"], WorkflowCreate(
        name="Good WF", request_id=f"wf-good-{uuid4().hex[:6]}",
        targets=[{"environment_id": env_id, "script_id": script["script_id"], "revision": script["script_revision"]}],
        schedule_interval_seconds=300,
    ))

    slot_bad = now - 600
    slot_good = now - 300
    with Session(store.engine) as db, db.begin():
        db.get(TestWorkflow, wf_bad["id"]).next_run_at = slot_bad
        db.get(TestWorkflow, wf_good["id"]).next_run_at = slot_good
        db.add(Batch(
            id=uuid4().hex, username=user,
            request_id=f"ci-schedule:{wf_bad['id']}:{slot_bad}",
            request_digest="a" * 64,
        ))

    assert repos.dispatch_due_schedules(now=now) is True

    with Session(store.engine) as db:
        assert db.get(TestWorkflow, wf_bad["id"]).next_run_at > now
        assert db.get(TestWorkflow, wf_good["id"]).next_run_at > now
        assert db.query(Batch).filter_by(workflow_id=wf_bad["id"]).count() == 0
        assert db.query(Batch).filter_by(workflow_id=wf_good["id"]).count() == 1


def test_webhook_delivery_sanitizes_nul_in_error_message(migrated_store):
    store = migrated_store
    batches = Batches(store.engine)
    repos = Repositories(batches)

    user = f"wh_u_{uuid4().hex[:8]}"
    env_id = f"wh-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "WH Env", "https://odoo.example", "db1", "admin", "secret")
    store.grant_environment(user, env_id)
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, (user, env_id)).test_case_edit = True

    repo = repos.create(user, RepositoryCreate(environment_id=env_id, slug="wh-repo", name="WH Repo"))
    script = repos.save_script(user, repo["id"], RepositoryScriptSave(
        path="tests/test_ok.py",
        content="def test_ok():\n    assert True\n",
        expected_revision=0,
    ))
    wf = repos.create_workflow(user, repo["id"], WorkflowCreate(
        name="WH WF", request_id=f"wf-wh-{uuid4().hex[:6]}",
        targets=[{"environment_id": env_id, "script_id": script["script_id"], "revision": script["script_revision"]}],
    ))

    def failing_sender(url, body, headers):
        raise ValueError("bad\x00webhook\x00detail")

    record = _deliver_with_retries(
        store.engine,
        workflow_id=wf["id"],
        batch_id=None,
        event="workflow_test",
        kind="webhook",
        url="https://hooks.example.org/ci",
        body=b"{}",
        headers={"Content-Type": "application/json"},
        sender=failing_sender,
        max_attempts=1,
        retry_delays=(),
    )
    assert record["status"] == "failed"
    assert "\x00" not in record["error"]
    with Session(store.engine) as db:
        persisted = db.get(TestWebhookDelivery, record["id"])
    assert persisted is not None
    assert persisted.error == "ValueError: badwebhookdetail"
