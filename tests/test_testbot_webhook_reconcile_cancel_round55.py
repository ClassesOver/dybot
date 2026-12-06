"""Regression tests for Round 55 Testbot webhook secret clearing, admin reconcile 422, and cancel expiry."""

from time import time
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.runtime.store import EnvironmentGrant, Run
from dybot.testbot.batches import Batches, Target, TestWorkflow, WriteSlot
from dybot.testbot.repositories import (
    Repositories, RepositoryCreate, RepositoryScriptSave, WorkflowCreate, WorkflowUpdate,
)


def _setup_repo_and_script(store):
    batches = Batches(store.engine)
    repos = Repositories(batches)
    admin = f"tb55_u_{uuid4().hex[:8]}"
    env_id = f"tb55-env-{uuid4().hex[:8]}"
    store.add_user(admin, "password123456")
    store.set_environment_admin(admin, True)
    store.add_environment(env_id, "TB55 Env", "https://odoo.example", "db1", "admin", "secret")
    store.grant_environment(admin, env_id)
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, (admin, env_id)).test_case_edit = True
    repo = repos.create(admin, RepositoryCreate(environment_id=env_id, slug="tb55-repo", name="TB55 Repo"))
    script = repos.save_script(admin, repo["id"], RepositoryScriptSave(
        path="tests/test_ok.py",
        content="def test_ok():\n    assert True\n",
        expected_revision=0,
    ))
    return admin, env_id, batches, repos, repo, script


def test_update_workflow_clears_webhook_secret_on_explicit_none_or_url_change(migrated_store):
    admin, env_id, _, repos, repo, script = _setup_repo_and_script(migrated_store)
    targets = [{"environment_id": env_id, "script_id": script["script_id"], "revision": script["script_revision"]}]

    wf = repos.create_workflow(admin, repo["id"], WorkflowCreate(
        name="WH WF", request_id=f"wf-{uuid4().hex[:8]}", targets=targets,
        webhook={"url": "https://old.example/hook", "kind": "webhook", "secret_ref": "OLD_HOOK_SECRET"},
    ))

    # Same URL, secret_ref omitted -> preserves existing secret_ref
    r2 = repos.update_workflow(admin, wf["id"], WorkflowUpdate(
        expected_revision=1, name="WH WF", targets=targets,
        webhook={"url": "https://old.example/hook", "kind": "wecom"},
    ))
    assert r2["webhook"]["signed"] is True

    # Same URL, explicit secret_ref=None -> clears secret_ref
    r3 = repos.update_workflow(admin, wf["id"], WorkflowUpdate(
        expected_revision=2, name="WH WF", targets=targets,
        webhook={"url": "https://old.example/hook", "kind": "wecom", "secret_ref": None},
    ))
    assert r3["webhook"]["signed"] is False

    # Re-attach secret, then change URL without secret_ref -> clears old secret so it cannot leak to new host
    repos.update_workflow(admin, wf["id"], WorkflowUpdate(
        expected_revision=3, name="WH WF", targets=targets,
        webhook={"url": "https://old.example/hook", "kind": "webhook", "secret_ref": "OLD_HOOK_SECRET"},
    ))
    r5 = repos.update_workflow(admin, wf["id"], WorkflowUpdate(
        expected_revision=4, name="WH WF", targets=targets,
        webhook={"url": "https://new.example/hook", "kind": "webhook"},
    ))
    assert r5["webhook"]["signed"] is False
    with Session(migrated_store.engine) as db:
        assert db.get(TestWorkflow, wf["id"]).webhook_secret_ref is None


def test_admin_reconcile_returns_422_on_unplanned_evidence(migrated_store):
    admin, env_id, batches, _, _, script = _setup_repo_and_script(migrated_store)
    target = Target(environment_id=env_id, script_id=script["script_id"], revision=script["script_revision"])
    batch = batches.start(admin, [target], f"rec-{uuid4().hex[:8]}")
    run_id = batch["runs"][0]["id"]
    with Session(migrated_store.engine) as db, db.begin():
        run = db.get(Run, run_id)
        run.status = "reconciling"
        db.add(WriteSlot(
            physical_database=f"pdb-{uuid4().hex[:8]}",
            run_id=run_id,
            reference="REF-55",
            token="tok-" + uuid4().hex,
            expires_at=int(time()) + 60,
        ))

    app = create_app(migrated_store)
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as client:
        login = client.post("/api/session", json={"username": admin, "password": "password123456"})
        csrf = login.json()["csrf_token"]
        resp = client.post(
            f"/api/admin/test-runs/{run_id}/reconcile",
            headers={"X-CSRF-Token": csrf},
            json={
                "outcome": "completed",
                "cleanup_ok": True,
                "evidence": [{
                    "case_id": "NO-SUCH-CASE",
                    "assertion_id": "a1",
                    "actual": True,
                    "source": "verified_pytest",
                    "reference": "pytest:bad",
                }],
            },
        )
        assert resp.status_code == 422


def test_expire_pytest_cancellations_handles_null_lease_token(migrated_store):
    admin, env_id, batches, _, _, script = _setup_repo_and_script(migrated_store)
    target = Target(environment_id=env_id, script_id=script["script_id"], revision=script["script_revision"])
    batch = batches.start(admin, [target], f"can-{uuid4().hex[:8]}")
    run_id = batch["runs"][0]["id"]
    with Session(migrated_store.engine) as db, db.begin():
        run = db.get(Run, run_id)
        run.status = "test_cancelling"
        run.lease_token = None
        run.lease_until = int(time()) - 10

    assert batches.expire_pytest_cancellations() == 1
    with Session(migrated_store.engine) as db:
        refreshed = db.get(Run, run_id)
        assert refreshed.status == "finished"
        assert refreshed.result["diagnostic"] == "pytest_cancellation_unconfirmed"
