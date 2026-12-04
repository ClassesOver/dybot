"""Preview and remove expired, unreferenced Testbot history."""

from collections import defaultdict
from time import time

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from dybot.artifacts import Artifact, Blob
from dybot.plugin_management.project_data.research_answers import ScopeArtifact
from dybot.plugin_management.tracing.remote_trace import TraceSource
from dybot.runtime.store import Run
from dybot.testbot.batches import (
    Batch, BatchRun, TestRunEvent, TestRunLogChunk, TestWebhookDelivery,
    WriteAttempt, WriteSlot,
)
from dybot.testbot.replica_records import ReplicaJob


def _chunks(values, size: int = 500):
    items = list(values)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _plan(db, cutoff, keep_min_batches, *, lock=False):
    statement = select(Batch, Run).join(BatchRun, BatchRun.batch_id == Batch.id).join(
        Run, Run.id == BatchRun.run_id,
    ).order_by(Batch.id, Run.id)
    if lock:
        statement = statement.with_for_update()
    grouped = {}
    for batch, run in db.execute(statement):
        entry = grouped.setdefault(batch.id, {
            "batch": batch, "created_at": run.created_at, "runs": [],
        })
        entry["created_at"] = max(entry["created_at"], run.created_at)
        entry["runs"].append(run)

    referenced_batches = set(db.scalars(select(Batch.rerun_of).where(Batch.rerun_of.is_not(None))))
    run_ids = {run.id for entry in grouped.values() for run in entry["runs"]}
    referenced_runs = set()
    for batch_chunk in _chunks(run_ids):
        referenced_runs.update(db.scalars(select(TraceSource.run_id).where(TraceSource.run_id.in_(batch_chunk))))

    scopes = defaultdict(list)
    for batch_id, entry in grouped.items():
        batch = entry["batch"]
        scopes[(batch.username, batch.workflow_id)].append((batch_id, entry))

    protected = {}
    candidates = []
    for items in scopes.values():
        items.sort(key=lambda item: (item[1]["created_at"], item[0]), reverse=True)
        minimum_ids = {batch_id for batch_id, _ in items[:keep_min_batches]}
        keep_ids = set(minimum_ids)
        latest_passed = next((batch_id for batch_id, entry in items
                              if entry["runs"] and all(
                                  run.status == "finished" and run.result
                                  and run.result.get("result") == "passed" for run in entry["runs"]
                              )), None)
        if latest_passed:
            keep_ids.add(latest_passed)

        for batch_id, entry in items:
            batch = entry["batch"]
            runs = entry["runs"]
            reasons = []
            if batch_id in keep_ids:
                reasons.append("keep_min_batches" if batch_id in minimum_ids else "latest_passed_baseline")
            if any(run.status != "finished" or run.result is None
                   for run in runs):
                reasons.append("in_flight")
            if batch_id in referenced_batches or any(run.id in referenced_runs for run in runs):
                reasons.append("referenced")
            if entry["created_at"] >= cutoff:
                reasons.append("within_keep_days")
            if reasons:
                protected[batch_id] = sorted(set(reasons))
            else:
                candidates.append({
                    "batch_id": batch_id,
                    "created_at": entry["created_at"],
                    "run_ids": [run.id for run in runs],
                })
    candidates.sort(key=lambda item: (item["created_at"], item["batch_id"]))
    return candidates, protected


def prune_history(engine, *, keep_days=90, keep_min_batches=20, dry_run=True, now=None):
    if keep_days < 1 or keep_min_batches < 1:
        raise ValueError("keep_days and keep_min_batches must be positive")
    cutoff = (int(time()) if now is None else now) - keep_days * 86400
    with Session(engine) as db:
        if dry_run:
            candidates, protected = _plan(db, cutoff, keep_min_batches)
            return {
                "dry_run": True,
                "cutoff": cutoff,
                "candidate_batches": [item["batch_id"] for item in candidates],
                "candidate_runs": sum(len(item["run_ids"]) for item in candidates),
                "protected": protected,
            }

    with Session(engine) as db, db.begin():
        candidates, protected = _plan(db, cutoff, keep_min_batches, lock=True)
        batch_ids = [item["batch_id"] for item in candidates]
        run_ids = [run_id for item in candidates for run_id in item["run_ids"]]
        artifact_rows = []
        for run_chunk in _chunks(run_ids):
            artifact_rows.extend(db.execute(select(Artifact.id, Artifact.sha256).where(
                Artifact.run_id.in_(run_chunk),
            )).all())
        artifact_hashes = {sha256 for _, sha256 in artifact_rows}

        for model in (WriteSlot, WriteAttempt, ReplicaJob, TestRunLogChunk, TestRunEvent, Artifact, BatchRun):
            for run_chunk in _chunks(run_ids):
                db.execute(delete(model).where(model.run_id.in_(run_chunk)))
        for batch_chunk in _chunks(batch_ids):
            db.execute(delete(TestWebhookDelivery).where(TestWebhookDelivery.batch_id.in_(batch_chunk)))
        for run_chunk in _chunks(run_ids):
            db.execute(delete(Run).where(Run.id.in_(run_chunk)))
        entries = {item["batch_id"]: item for item in candidates}
        for batch_id in sorted(batch_ids, key=lambda item: entries[item]["created_at"], reverse=True):
            db.execute(delete(Batch).where(Batch.id == batch_id))
        for hash_chunk in _chunks(sorted(artifact_hashes)):
            # Wait for concurrent foreign-key references before checking which blobs are unused.
            db.scalars(select(Blob.sha256).where(Blob.sha256.in_(hash_chunk))
                       .order_by(Blob.sha256).with_for_update()).all()
            db.execute(delete(Blob).where(
                Blob.sha256.in_(hash_chunk),
                ~select(Artifact.id).where(Artifact.sha256 == Blob.sha256).exists(),
                ~select(ScopeArtifact.id).where(ScopeArtifact.sha256 == Blob.sha256).exists(),
            ))

        return {
            "dry_run": False,
            "cutoff": cutoff,
            "deleted_batches": batch_ids,
            "deleted_runs": len(run_ids),
            "deleted_artifacts": len(artifact_rows),
            "protected": protected,
        }
