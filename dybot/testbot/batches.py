"""Register frozen test plans and archive results from a trusted executor."""

from hashlib import sha256
from time import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import ForeignKey, ForeignKeyConstraint, String, UniqueConstraint, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.artifacts import ArtifactService
from dybot.store import Base, EnvironmentGrant, Run
from dybot.testbot.reports import CasePlan, Evidence, RunInput, RunOutcome, canonical, evaluate_batch, render_html, render_junit


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    environment_id: str = Field(min_length=1, max_length=80)
    script_id: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=80)


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(min_length=1, max_length=32)
    request_id: str = Field(min_length=1, max_length=120)


class Completion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: RunOutcome
    cleanup_ok: bool = False
    diagnostic: str = Field(default="", max_length=4000)
    evidence: tuple[Evidence, ...] = Field(default=(), max_length=10000)


class Batch(Base):
    __tablename__ = "test_batches"
    __table_args__ = (UniqueConstraint("username", "request_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    request_digest: Mapped[str] = mapped_column(String(64))


class Script(Base):
    __tablename__ = "test_script_revisions"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[str] = mapped_column(String(80), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    cases: Mapped[list] = mapped_column(JSON)


class BatchRun(Base):
    __tablename__ = "test_batch_runs"
    __table_args__ = (ForeignKeyConstraint(["script_id", "revision"], ["test_script_revisions.id", "test_script_revisions.revision"]),)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("test_batches.id"), index=True)
    script_id: Mapped[str] = mapped_column(String(80))
    revision: Mapped[str] = mapped_column(String(80))
    completion_digest: Mapped[str | None] = mapped_column(String(64))


class BatchConflict(ValueError):
    pass


cases_schema = TypeAdapter(tuple[CasePlan, ...])


def fingerprint(data):
    return sha256(canonical(data).encode()).hexdigest()


class Batches:
    def __init__(self, engine):
        self.engine = engine
        self.artifacts = ArtifactService(engine)
        self.insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[engine.dialect.name]

    def register_script(self, identifier, revision, digest, cases):
        Target(environment_id="_", script_id=identifier, revision=revision)
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Expected a lowercase SHA-256 digest")
        if not cases or any(not case.assertions for case in cases):
            raise ValueError("Every registered case must have at least one assertion")
        # Reuse the report model's validation for duplicate case IDs.
        RunInput(environment_id="_", run_id="_", script_revision=revision, cases=cases, outcome="not_executed")
        serialized = cases_schema.dump_python(cases, mode="json")
        with Session(self.engine) as db, db.begin():
            db.execute(self.insert(Script).values(id=identifier, revision=revision, digest=digest, cases=serialized)
                       .on_conflict_do_nothing(index_elements=[Script.id, Script.revision]))
            existing = db.get(Script, (identifier, revision))
            if (existing.digest, canonical(existing.cases)) != (digest, canonical(serialized)):
                raise BatchConflict("Script revision already has a different snapshot")

    def start(self, username, targets, request_id, bound_environment=None):
        BatchRequest(targets=targets, request_id=request_id)
        ordered = sorted(targets, key=lambda target: (target.environment_id, target.script_id, target.revision))
        if len(set(ordered)) != len(ordered):
            raise ValueError("Duplicate test batch target")
        environments = {item.environment_id for item in targets}
        if bound_environment is not None and environments != {bound_environment}:
            return None
        digest = fingerprint([target.model_dump() for target in ordered])
        identifier = uuid4().hex
        with Session(self.engine) as db, db.begin():
            grants = set(db.scalars(select(EnvironmentGrant.environment_id).where(
                EnvironmentGrant.username == username, EnvironmentGrant.environment_id.in_(environments),
            )))
            if grants != environments:
                return None
            for target in ordered:
                if db.get(Script, (target.script_id, target.revision)) is None:
                    return None
            inserted = db.scalar(self.insert(Batch).values(
                id=identifier, username=username, request_id=request_id, request_digest=digest,
            ).on_conflict_do_nothing(index_elements=[Batch.username, Batch.request_id]).returning(Batch.id))
            if inserted is None:
                batch = db.scalars(select(Batch).where(Batch.username == username,
                                                     Batch.request_id == request_id)).one()
                if batch.request_digest != digest:
                    raise BatchConflict("Request ID already used for different batch targets")
                return self._get(db, username, batch.id, bound_environment)
            for target in ordered:
                run_id = uuid4().hex
                db.add(Run(id=run_id, environment_id=target.environment_id, username=username,
                           request_id=uuid4().hex, status="awaiting_results", created_at=int(time())))
                db.flush()
                db.add(BatchRun(run_id=run_id, batch_id=identifier, script_id=target.script_id,
                                revision=target.revision))
            db.flush()
            return self._get(db, username, identifier, bound_environment)

    def get(self, username, batch_id, bound_environment=None):
        with Session(self.engine) as db:
            return self._get(db, username, batch_id, bound_environment)

    @staticmethod
    def _get(db, username, batch_id, bound_environment):
        rows = db.execute(
            select(Run, Script, EnvironmentGrant.environment_id)
            .join(BatchRun, BatchRun.run_id == Run.id)
            .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
            .outerjoin(EnvironmentGrant, (EnvironmentGrant.environment_id == Run.environment_id)
                       & (EnvironmentGrant.username == username))
            .where(BatchRun.batch_id == batch_id)
            .order_by(Run.environment_id, Script.id, Script.revision)
        ).all()
        if not rows or any(grant is None or (bound_environment is not None and grant != bound_environment)
                           for _, _, grant in rows):
            return None
        runs = [{**run.public(), "script_id": script.id, "revision": script.revision,
                 "script_digest": script.digest} for run, script, _ in rows]
        return {"id": batch_id, "runs": runs,
                "all_passed": all(run["result"] and run["result"]["result"] == "passed" for run in runs)}

    def complete(self, run_id, completion: Completion):
        digest = fingerprint(completion.model_dump(mode="json"))
        with Session(self.engine) as db, db.begin():
            claimed = db.scalar(update(BatchRun).where(
                BatchRun.run_id == run_id, BatchRun.completion_digest.is_(None),
            ).values(completion_digest=digest).returning(BatchRun.run_id))
            link = db.get(BatchRun, run_id)
            if link is None:
                raise ValueError("Test run not found")
            run = db.get(Run, run_id)
            if claimed is None:
                if link.completion_digest != digest:
                    raise BatchConflict("Run already finalized with a different result")
                return run.public()
            script = db.get(Script, (link.script_id, link.revision))
            outcome = RunInput(
                environment_id=run.environment_id, run_id=run_id, script_revision=script.revision,
                cases=cases_schema.validate_python(script.cases), reports_archived=True,
                **completion.model_dump(),
            )
            batch = evaluate_batch([outcome])
            self.artifacts.publish_in_session(db, run_id, "report.html", render_html(batch).encode())
            self.artifacts.publish_in_session(db, run_id, "report.junit.xml", render_junit(batch).encode())
            run.status = "finished"
            run.result = batch.runs[0].model_dump(mode="json")
            return run.public()
