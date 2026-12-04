from hashlib import sha256

from alembic import command
from alembic.config import Config
from sqlalchemy import event, update
from sqlalchemy.orm import Session

from dybot.artifacts import ArtifactService, Blob
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Run, Store
from dybot.testbot.batches import Batch, Batches, Completion, Target
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence
from dybot.testbot.retention import prune_history


def test_history_pruning_previews_and_preserves_references_and_live_runs(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'retention.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)

    @event.listens_for(store.engine, "connect")
    def enable_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    store.add_user("alice", "alice-password")
    store.add_environment("a", "A", "https://odoo.example", "db-a", "reader", "ODOO_PASSWORD")
    store.grant_environment("alice", "a")
    batches = Batches(store.engine)
    batches.register_script("retention", "r1", "e" * 64, (
        CasePlan(id="case", revision=1, assertions=(AssertionPlan(id="ok", expected=True),)),
    ))
    artifacts = ArtifactService(store.engine)

    def start(name, *, complete=True, artifact=None):
        batch = batches.start("alice", [Target(environment_id="a", script_id="retention", revision="r1")], name)
        run_id = batch["runs"][0]["id"]
        if artifact is not None:
            artifacts.publish(run_id, name + ".log", artifact)
        if complete:
            batches.complete(run_id, Completion(outcome="completed", cleanup_ok=True, evidence=(Evidence(
                case_id="case", assertion_id="ok", actual=True,
                source="verified_rpc", reference=name,
            ),)))
        return batch["id"], run_id

    shared_blob = b"shared retained artifact"
    old_reference, old_reference_run = start("old-reference")
    candidate, candidate_run = start("candidate", artifact=shared_blob)
    answers = ResearchAnswers(store.engine)
    answers.register_scope("retention", "project", "a")
    answers.grant("retention", "alice", True)
    research_blob = b"shared research attachment"
    attachment = answers.upload("alice", "retention", "attachment.txt", research_blob)
    artifacts.publish(candidate_run, "attachment.txt", research_blob)
    retained, retained_run = start("retained", artifact=shared_blob)
    _, newest_run = start("newest")
    child, child_run = start("child")
    live, live_run = start("live", complete=False)

    with Session(store.engine) as db, db.begin():
        for index, run_id in enumerate((old_reference_run, candidate_run, retained_run, newest_run, child_run)):
            db.execute(update(Run).where(Run.id == run_id).values(created_at=10_000 + index))
        db.get(Batch, child).rerun_of = old_reference
        db.execute(update(Run).where(Run.id == live_run).values(created_at=9_999))

    preview = prune_history(store.engine, keep_days=1, keep_min_batches=3, dry_run=True, now=100_000)
    assert preview["candidate_batches"] == [candidate]
    assert preview["candidate_runs"] == 1
    assert "referenced" in preview["protected"][old_reference]
    assert "in_flight" in preview["protected"][live]
    assert batches.get("alice", candidate) is not None

    result = prune_history(store.engine, keep_days=1, keep_min_batches=3, dry_run=False, now=100_000)
    assert result["deleted_batches"] == [candidate]
    assert result["deleted_runs"] == 1 and result["deleted_artifacts"] == 4
    assert batches.get("alice", candidate) is None
    assert batches.get("alice", retained) is not None
    assert batches.get("alice", old_reference) is not None
    assert batches.get("alice", live) is not None
    retained_log = next(item for item in artifacts.list("alice", retained_run) if item["name"] == "retained.log")
    assert artifacts.read("alice", retained_log["id"])[1] == shared_blob
    assert answers.download("alice", "retention", attachment["id"])[1] == research_blob
    assert store.get_run("alice", live_run)["status"] == "awaiting_results"
    assert store.get_run("alice", candidate_run) is None
    with Session(store.engine) as db:
        assert db.get(Blob, sha256(shared_blob).hexdigest()) is not None
