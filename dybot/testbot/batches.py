"""Register frozen test plans and archive results from a trusted executor."""

from dataclasses import dataclass
from hashlib import sha256
from time import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import ForeignKey, ForeignKeyConstraint, String, UniqueConstraint, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.artifacts import ArtifactService
from dybot.store import Base, Environment, EnvironmentGrant, Run, User
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence, RunInput, RunOutcome, canonical, evaluate_batch, render_html, render_junit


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
    executor: Mapped[str] = mapped_column(server_default="manual")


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
ODOO_CHECK = "odoo-readonly-check"
ODOO_CHECK_REVISION = "r1"
CHECK_CASE = "odoo-session"
CHECK_ASSERTION = "own-user-record"
CHECK_LEASE_SECONDS = 90


@dataclass(frozen=True)
class CheckClaim:
    run_id: str
    lease: str
    environment: Environment | None


def fingerprint(data):
    return sha256(canonical(data).encode()).hexdigest()


class Batches:
    def __init__(self, engine):
        self.engine = engine
        self.artifacts = ArtifactService(engine)
        self.insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[engine.dialect.name]

    def register_odoo_check(self):
        cases = (CasePlan(id=CHECK_CASE, revision=1, assertions=(
            AssertionPlan(id=CHECK_ASSERTION, expected=True),
        )),)
        digest = fingerprint({
            "executor": ODOO_CHECK,
            "revision": ODOO_CHECK_REVISION,
            "cases": cases_schema.dump_python(cases, mode="json"),
        })
        self._register_script(ODOO_CHECK, ODOO_CHECK_REVISION, digest, cases, ODOO_CHECK)

    def register_script(self, identifier, revision, digest, cases):
        self._register_script(identifier, revision, digest, cases, "manual")

    def _register_script(self, identifier, revision, digest, cases, executor):
        Target(environment_id="_", script_id=identifier, revision=revision)
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Expected a lowercase SHA-256 digest")
        if not cases or any(not case.assertions for case in cases):
            raise ValueError("Every registered case must have at least one assertion")
        # Reuse the report model's validation for duplicate case IDs.
        RunInput(environment_id="_", run_id="_", script_revision=revision, cases=cases, outcome="not_executed")
        serialized = cases_schema.dump_python(cases, mode="json")
        with Session(self.engine) as db, db.begin():
            db.execute(self.insert(Script).values(
                id=identifier, revision=revision, digest=digest, cases=serialized, executor=executor,
            ).on_conflict_do_nothing(index_elements=[Script.id, Script.revision]))
            existing = db.get(Script, (identifier, revision))
            if (existing.digest, existing.executor, canonical(existing.cases)) != (
                digest, executor, canonical(serialized),
            ):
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
            scripts = {}
            for target in ordered:
                script = db.get(Script, (target.script_id, target.revision))
                if script is None:
                    return None
                scripts[target] = script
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
                status = "test_queued" if scripts[target].executor == ODOO_CHECK else "awaiting_results"
                db.add(Run(id=run_id, environment_id=target.environment_id, username=username,
                           request_id=uuid4().hex, status=status, created_at=int(time())))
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

    def claim_odoo_check(self):
        now = int(time())
        lease = uuid4().hex
        eligible = or_(Run.status == "test_queued",
                       (Run.status == "test_running") & (Run.lease_until <= now))
        with Session(self.engine) as db, db.begin():
            candidate = (
                select(Run.id).join(BatchRun, BatchRun.run_id == Run.id)
                .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                .where(eligible, Script.executor == ODOO_CHECK)
                .order_by(Run.created_at, Run.id).limit(1)
                .with_for_update(of=Run, skip_locked=True).scalar_subquery()
            )
            run = db.scalars(update(Run).where(Run.id == candidate, eligible).values(
                status="test_running", lease_token=lease, lease_until=now + CHECK_LEASE_SECONDS,
            ).returning(Run)).one_or_none()
            if run is None:
                return None
            user = db.get(User, run.username)
            grant = db.get(EnvironmentGrant, (run.username, run.environment_id))
            environment = db.get(Environment, run.environment_id) if user.active and grant else None
            if environment is not None:
                db.expunge(environment)
            return CheckClaim(run.id, lease, environment)

    def complete_odoo_check(self, claim: CheckClaim, completion: Completion):
        with Session(self.engine) as db, db.begin():
            run = db.scalars(update(Run).where(
                Run.id == claim.run_id, Run.status == "test_running",
                Run.lease_token == claim.lease, Run.lease_until > int(time()),
            ).values(status="finished", lease_token=None, lease_until=None)
                .returning(Run)).one_or_none()
            if run is None:
                return None
            link = db.get(BatchRun, run.id)
            script = db.get(Script, (link.script_id, link.revision))
            if script.executor != ODOO_CHECK:
                raise BatchConflict("Run uses a different executor")
            return self._archive(db, run, link, script, completion)

    def complete(self, run_id, completion: Completion):
        digest = fingerprint(completion.model_dump(mode="json"))
        with Session(self.engine) as db, db.begin():
            link = db.get(BatchRun, run_id)
            if link is None:
                raise ValueError("Test run not found")
            script = db.get(Script, (link.script_id, link.revision))
            if script.executor != "manual":
                raise BatchConflict("This run requires completion by its Runner")
            run = db.scalars(update(Run).where(
                Run.id == run_id, Run.status == "awaiting_results",
            ).values(status="finished").returning(Run)).one_or_none()
            if run is None:
                db.refresh(link)
                if link.completion_digest != digest:
                    raise BatchConflict("Run already finalized with a different result")
                return db.get(Run, run_id).public()
            return self._archive(db, run, link, script, completion)

    def _archive(self, db, run, link, script, completion):
        outcome = RunInput(
            environment_id=run.environment_id, run_id=run.id, script_revision=script.revision,
            cases=cases_schema.validate_python(script.cases), reports_archived=True,
            **completion.model_dump(),
        )
        batch = evaluate_batch([outcome])
        self.artifacts.publish_in_session(db, run.id, "report.html", render_html(batch).encode())
        self.artifacts.publish_in_session(db, run.id, "report.junit.xml", render_junit(batch).encode())
        link.completion_digest = fingerprint(completion.model_dump(mode="json"))
        run.result = batch.runs[0].model_dump(mode="json")
        return run.public()
