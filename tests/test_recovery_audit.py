import sqlite3

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.wkfbot.drafts import Workflow
from dybot.wkfbot.odoo import ApprovalPublication
from dybot.artifacts import ArtifactIntegrityError, ArtifactService, Blob
from dybot.plugin_management.workspace.recovery_audit import capture_recovery_inventory, compare_recovery_inventory
from dybot.plugin_management.project_data.research_definition import TemplateDefinition
from dybot.plugin_management.project_data.research_templates import ResearchSelection, ResearchTemplates
from dybot.runtime.store import Base, Store, User
from dybot.testbot.batches import AssertionPlan, Batches, CasePlan, Target
from dybot.testbot.replica_records import ReplicaJob


def test_recovery_inventory_compares_postgres_indexes_when_captured():
    legacy = {"format": 2, "schema": [], "sections": {}, "reconcile": {}}
    index = {"definition": "CREATE INDEX ix_runs_status ON runs (status)", "valid": True, "ready": True}
    expected = {**legacy, "postgres_indexes": {"ix_runs_status": index}}
    assert compare_recovery_inventory(expected, expected)["matches"]
    assert compare_recovery_inventory(legacy, expected)["differences"] == ["postgres_indexes"]
    for indexes in ({}, {"ix_runs_status": {**index, "valid": False}}):
        current = {**legacy, "postgres_indexes": indexes}
        assert compare_recovery_inventory(expected, current)["differences"] == ["postgres_indexes"]


def test_recovery_inventory_matches_backup_and_detects_changes(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    restored = tmp_path / "restored.db"
    url = f"sqlite:///{source}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "db", "reader", "PASSWORD")
    store.grant_environment("alice", "a")
    run = store.start_check("alice", "a", "recovery-check")
    artifact = ArtifactService(store.engine).publish(run["id"], "report.txt", b"original")
    batches = Batches(store.engine)
    batches.register_database("a", "physical-a")
    batches.register_script("recovery-write", "r1", "b" * 64, (CasePlan(
        id="write-check", revision=1, assertions=(AssertionPlan(id="result", expected=True),),
    ),))
    write_batch = batches.start("alice", [Target(
        environment_id="a", script_id="recovery-write", revision="r1",
    )], "recovery-write")
    write_run_id = write_batch["runs"][0]["id"]
    batches.claim_write(write_run_id, "recovery-reference")
    replica_run_id = write_run_id
    prepare_id = "a" * 32
    with Session(store.engine) as db, db.begin():
        db.add(ReplicaJob(
            id=prepare_id, run_id=replica_run_id, operation="prepare", release="release-1",
            status="queued", receipt=None, manifest=None, remote_url=None,
        ))
    templates = ResearchTemplates(store.engine)
    definition = TemplateDefinition.model_validate({
        "title": "Survey", "questions": [{"id": "q1", "number": "1", "text": "Question"}],
    })
    templates.publish("survey", "project", "survey", 0, definition)
    templates.activate("a", "survey", 1, 0)
    with Session(store.engine) as db, db.begin():
        db.add(Workflow(id="approval-fixture", environment_id="a", name="Review",
                        model_name="purchase.order", current_revision=2))
        db.add(ApprovalPublication(
            workflow_id="approval-fixture", revision=2, environment_id="a",
            model_name="purchase.order", snapshot_id=81, status="published",
            definition="{}", actor="alice", request_id="pub-2", staging={},
        ))
    expected = capture_recovery_inventory(store.engine)
    assert set(expected["sections"]) == set(Base.metadata.tables)
    assert {"credentials", "environment_grants", "trace_sources", "workspace_backup_events",
            "plugin_draft_revisions", "test_case_revisions", "approval_publications"} <= set(expected["sections"])
    assert expected["reconcile"]["approval_publications"] == [{
        "workflow_id": "approval-fixture", "revision": 2, "environment_id": "a",
        "model_name": "purchase.order", "snapshot_id": 81, "status": "published",
    }]
    assert expected["reconcile"]["replica_jobs"] == [{
        "id": prepare_id, "run_id": replica_run_id, "operation": "prepare",
        "release": "release-1", "status": "queued",
    }]
    assert expected["reconcile"]["write_slots"][0]["physical_database"] == "physical-a"
    assert expected["reconcile"]["write_slots"][0]["run_id"] == write_run_id
    assert expected["sections"]["artifact_blobs"]["count"] == 1
    assert expected["sections"]["research_template_artifacts"]["count"] > 0
    workflows = expected["reconcile"]["approval_workflows"]
    assert workflows == [{
        "id": "approval-fixture", "environment_id": "a", "model_name": "purchase.order", "current_revision": 2,
    }]

    with sqlite3.connect(source) as original, sqlite3.connect(restored) as destination:
        original.backup(destination)
    recovered = Store(f"sqlite:///{restored}")
    current = capture_recovery_inventory(recovered.engine)
    assert compare_recovery_inventory(expected, current)["matches"]
    legacy = {
        **expected,
        "reconcile": {
            **{k: v for k, v in expected["reconcile"].items() if k != "approval_publications"},
            "approval_workflows": [
                {key: value for key, value in workflows[0].items() if key != "model_name"},
            ],
        },
    }
    result = compare_recovery_inventory(legacy, current)
    assert result["differences"] == ["reconcile"]
    assert result["reconcile"]["approval_workflows"] == workflows
    with Session(recovered.engine) as db, db.begin():
        db.get(Workflow, "approval-fixture").model_name = "sale.order"
    changed = capture_recovery_inventory(recovered.engine)
    assert compare_recovery_inventory(expected, changed)["differences"] == ["approval_workflows", "reconcile"]
    assert compare_recovery_inventory(legacy, changed)["differences"] == ["approval_workflows", "reconcile"]
    with Session(recovered.engine) as db, db.begin():
        db.get(Workflow, "approval-fixture").model_name = "purchase.order"
    with Session(recovered.engine) as db, db.begin():
        db.get(ReplicaJob, prepare_id).status = "running"
    shifted = compare_recovery_inventory(expected, capture_recovery_inventory(recovered.engine))
    assert shifted["differences"] == ["test_replica_jobs", "reconcile"]
    assert shifted["reconcile"]["replica_jobs"][0]["status"] == "running"
    with Session(recovered.engine) as db, db.begin():
        db.execute(update(User).where(User.username == "alice").values(active=False))
    assert compare_recovery_inventory(expected, capture_recovery_inventory(recovered.engine))["differences"] == [
        "test_replica_jobs", "users", "reconcile",
    ]
    with Session(recovered.engine) as db, db.begin():
        db.execute(update(User).where(User.username == "alice").values(active=True))
    with Session(recovered.engine) as db, db.begin():
        db.execute(update(ResearchSelection).values(sequence=2))
    assert compare_recovery_inventory(expected, capture_recovery_inventory(recovered.engine))["differences"] == [
        "research_template_selections", "test_replica_jobs", "reconcile",
    ]

    with Session(recovered.engine) as db, db.begin():
        job = db.get(ReplicaJob, prepare_id)
        job.status = "succeeded"
        job.receipt = {"database": "replica-db"}
    inventory = capture_recovery_inventory(recovered.engine)
    assert inventory["reconcile"]["replica_jobs"] == []
    assert inventory["reconcile"]["replicas_pending_cleanup"] == [{
        "prepare_job_id": prepare_id, "run_id": replica_run_id, "environment_id": "a",
        "release": "release-1", "database": "replica-db", "reclaim_job_id": None, "reclaim_status": None,
    }]
    reclaim_id = "b" * 32
    with Session(recovered.engine) as db, db.begin():
        db.add(ReplicaJob(
            id=reclaim_id, run_id=replica_run_id, operation="reclaim", release="release-1",
            status="running", receipt=None, manifest=None, remote_url=None,
        ))
    outstanding = capture_recovery_inventory(recovered.engine)["reconcile"]["replicas_pending_cleanup"]
    assert (outstanding[0]["reclaim_job_id"], outstanding[0]["reclaim_status"]) == (reclaim_id, "running")
    with Session(recovered.engine) as db, db.begin():
        job = db.get(ReplicaJob, reclaim_id)
        job.status = "succeeded"
        job.receipt = {"database_removed": True, "filestore_removed": True}
    assert capture_recovery_inventory(recovered.engine)["reconcile"]["replicas_pending_cleanup"] == []

    with Session(recovered.engine) as db, db.begin():
        db.execute(update(Blob).where(Blob.sha256 == artifact["sha256"]).values(content=b"damaged"))
    with pytest.raises(ArtifactIntegrityError, match="artifact_blobs.*failed digest verification"):
        capture_recovery_inventory(recovered.engine)


def test_recovery_inventory_verifies_repository_script_digests_and_active_leases(tmp_path, monkeypatch):
    from dybot.runtime.store import EnvironmentGrant
    from dybot.testbot.batches import Script
    from dybot.testbot.repositories import Dispatch, Repositories, RepositoryCreate, RepositoryScriptSave, WorkflowCreate

    url = f"sqlite:///{tmp_path / 'repo_recovery.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "db", "reader", "PASSWORD")
    store.grant_environment("alice", "a")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("alice", "a")).test_case_edit = True

    batches = Batches(store.engine)
    repos = Repositories(batches)
    repo = repos.create("alice", RepositoryCreate(environment_id="a", slug="ci", name="CI"))
    saved = repos.save_script("alice", repo["id"], RepositoryScriptSave(
        path="tests/test_smoke.py", expected_revision=0, content="def test_ok():\n    assert 1 == 1\n",
    ))
    wf = repos.create_workflow("alice", repo["id"], WorkflowCreate(
        name="Smoke", request_id="wf-rec",
        targets=[Target(environment_id="a", script_id=saved["script_id"], revision="r1")],
    ))
    dispatched = repos.dispatch("alice", wf["id"], Dispatch(request_id="disp-rec"))
    job = batches.claim_repository_pytest("local")
    assert job.run_id == dispatched["runs"][0]["id"]
    repos.cancel("alice", wf["id"], dispatched["id"])

    inv = capture_recovery_inventory(store.engine)
    table_name = Script.__table__.name
    assert inv["sections"][table_name]["count"] == 1
    assert "content_sha256" in inv["sections"][table_name]
    assert inv["reconcile"]["active_test_leases"] == [{
        "run_id": job.run_id,
        "environment_id": "a",
        "status": "test_cancelling",
        "lease_until": inv["reconcile"]["active_test_leases"][0]["lease_until"],
    }]

    with Session(store.engine) as db, db.begin():
        db.execute(update(Script).where(Script.id == saved["script_id"]).values(content="def test_tampered(): pass\n"))
    with pytest.raises(ArtifactIntegrityError, match=f"{table_name}.*failed digest verification"):
        capture_recovery_inventory(store.engine)
