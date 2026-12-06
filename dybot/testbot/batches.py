"""Register frozen test plans and archive results from a trusted executor."""

from dataclasses import dataclass
from hashlib import sha256
from secrets import compare_digest, token_hex
from time import time, time_ns
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from sqlalchemy import BigInteger, ForeignKey, ForeignKeyConstraint, Index, LargeBinary, String, Text, UniqueConstraint, delete, event, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.artifacts import Artifact, ArtifactService
from dybot.tools.catalog import Binding as _McpBinding  # noqa: F401 — register FK target for Run.binding_id
from dybot.runtime.store import (
    ENVIRONMENT_PASSWORD_REF, Base, Environment, EnvironmentGrant, Run, User,
    check_binding, check_binding_changed, encrypt_environment_password, run_visible_to,
)
from dybot.testbot.case_store import CaseRevision
from dybot.testbot.reports import (
    AssertionPlan, CasePlan, Evidence, RunInput, RunOutcome, canonical, case_plan_for_revision,
    evaluate_batch, render_html, render_junit,
)


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    environment_id: str = Field(min_length=1, max_length=80)
    script_id: str = Field(min_length=1, max_length=80)
    revision: str = Field(min_length=1, max_length=80)
    stage: int = Field(default=1, strict=True, ge=1, le=16)
    odoo_user_uid: int | None = Field(default=None, exclude=True, strict=True, ge=1)
    odoo_user_login: str | None = Field(default=None, exclude=True, min_length=1, max_length=254)

    def snapshot(self) -> dict[str, object]:
        base: dict[str, object] = {
            "environment_id": self.environment_id,
            "script_id": self.script_id,
            "revision": self.revision,
        }
        if self.stage != 1:
            base["stage"] = self.stage
        if self.odoo_user_uid is not None:
            base["odoo_user_uid"] = self.odoo_user_uid
            base["odoo_user_login"] = self.odoo_user_login
        return base


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(min_length=1, max_length=32)
    request_id: str = Field(min_length=1, max_length=120)
    fail_fast: bool = False
    timeout_seconds: int | None = Field(default=None, strict=True, ge=10, le=1800)
    max_retries: int = Field(default=0, strict=True, ge=0, le=2)


class CaseReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str = Field(min_length=1, max_length=80)
    revision: int = Field(strict=True, ge=1, le=2147483647)


class ScriptSubmission(Target):
    stage: int = Field(default=1, exclude=True)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    cases: list[CaseReference] = Field(min_length=1, max_length=1000)


ROLE_ENCRYPTED_PASSWORD_REF = "DYBOT_E2E_ROLE_PASSWORD"


class RoleSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: str = Field(min_length=1, max_length=120)
    login: str = Field(min_length=1, max_length=254)
    password: str | None = Field(default=None, min_length=1, max_length=1024)
    use_environment_password: bool = False
    password_ref: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    company_id: int | None = Field(default=None, strict=True, ge=1, le=2147483647)

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from dybot.testbot.e2e_runner import is_allowed_role_password_ref
        if not is_allowed_role_password_ref(value):
            raise ValueError("password_ref cannot reference reserved or system environment variables")
        return value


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
    workflow_id: Mapped[str | None] = mapped_column(ForeignKey("test_workflows.id", name="fk_test_batch_workflow"), index=True)
    rerun_of: Mapped[str | None] = mapped_column(ForeignKey("test_batches.id", name="fk_test_batch_rerun"))
    rerun_scope: Mapped[str | None] = mapped_column(String(16))
    workflow_source: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    workflow_revision: Mapped[int | None]
    fail_fast: Mapped[bool] = mapped_column(default=False, server_default="false")
    timeout_seconds: Mapped[int | None]
    max_retries: Mapped[int] = mapped_column(default=0, server_default="0")
    notified_conclusion: Mapped[str | None] = mapped_column(String(24))


class TestWorkflow(Base):
    __test__ = False
    __tablename__ = "test_workflows"
    __table_args__ = (UniqueConstraint("username", "request_id", name="uq_test_workflow_request"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    repository_id: Mapped[str] = mapped_column(ForeignKey("test_repositories.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    targets: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[int]
    revision: Mapped[int] = mapped_column(server_default="1")
    creation_digest: Mapped[str | None] = mapped_column(String(64))
    schedule_interval_seconds: Mapped[int | None]
    next_run_at: Mapped[int | None] = mapped_column(index=True)
    last_scheduled_at: Mapped[int | None]
    trigger_token_digest: Mapped[str | None] = mapped_column(String(64))
    fail_fast: Mapped[bool] = mapped_column(default=False, server_default="false")
    timeout_seconds: Mapped[int | None]
    max_retries: Mapped[int] = mapped_column(default=0, server_default="0")
    webhook_url: Mapped[str | None] = mapped_column(String(500))
    webhook_kind: Mapped[str | None] = mapped_column(String(24))
    webhook_secret_ref: Mapped[str | None] = mapped_column(String(128))

    def public(self):
        return {
            "id": self.id,
            "repository_id": self.repository_id,
            "name": self.name,
            "targets": self.targets,
            "created_by": self.username,
            "created_at": self.created_at,
            "revision": self.revision,
            "schedule_interval_seconds": self.schedule_interval_seconds,
            "next_run_at": self.next_run_at,
            "last_scheduled_at": self.last_scheduled_at,
            "trigger_enabled": bool(self.trigger_token_digest),
            "fail_fast": bool(self.fail_fast),
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries or 0,
            "webhook": (
                {
                    "url": self.webhook_url,
                    "kind": self.webhook_kind or "webhook",
                    "signed": bool(self.webhook_secret_ref),
                }
                if self.webhook_url else None
            ),
        }


class TestRepository(Base):
    __test__ = False
    __tablename__ = "test_repositories"
    __table_args__ = (UniqueConstraint("environment_id", "slug", name="uq_test_repository_slug"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    slug: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(120))
    revision: Mapped[int]
    active: Mapped[bool]

    def public(self):
        return {key: getattr(self, key) for key in ("id", "environment_id", "slug", "name", "revision", "active")}


class RepositoryScript(Base):
    __tablename__ = "test_repository_scripts"
    __table_args__ = (UniqueConstraint("repository_id", "path", name="uq_test_repository_script_path"),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    repository_id: Mapped[str] = mapped_column(ForeignKey("test_repositories.id"))
    path: Mapped[str] = mapped_column(String(240))
    current_revision: Mapped[int]
    active: Mapped[bool]


class Script(Base):
    __tablename__ = "test_script_revisions"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[str] = mapped_column(String(80), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    cases: Mapped[list] = mapped_column(JSON)
    executor: Mapped[str] = mapped_column(server_default="manual")
    environment_id: Mapped[str | None] = mapped_column(ForeignKey("environments.id", name="fk_test_script_environment"))
    replica_manifest: Mapped[dict | None] = mapped_column(JSON)
    content: Mapped[str | None] = mapped_column(String)


class BatchRun(Base):
    __tablename__ = "test_batch_runs"
    __table_args__ = (ForeignKeyConstraint(["script_id", "revision"], ["test_script_revisions.id", "test_script_revisions.revision"]),)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("test_batches.id"), index=True)
    script_id: Mapped[str] = mapped_column(String(80))
    revision: Mapped[str] = mapped_column(String(80))
    completion_digest: Mapped[str | None] = mapped_column(String(64))
    stage: Mapped[int] = mapped_column(default=1, server_default="1")
    retry_count: Mapped[int] = mapped_column(default=0, server_default="0")
    odoo_user_uid: Mapped[int | None] = mapped_column(nullable=True)
    odoo_user_login: Mapped[str | None] = mapped_column(String(254), nullable=True)


class TestRunEvent(Base):
    __test__ = False
    __tablename__ = "test_run_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_test_run_events_run_sequence"),
        Index("ix_test_run_events_run_time", "run_id", "occurred_at_ms"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False)
    sequence: Mapped[int] = mapped_column()
    occurred_at_ms: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(String(48))
    attempt_id: Mapped[str | None] = mapped_column(String(32))
    details: Mapped[dict] = mapped_column(JSON)

    def public(self):
        return {
            "sequence": self.sequence,
            "occurred_at_ms": self.occurred_at_ms,
            "kind": self.kind,
            "attempt_id": self.attempt_id,
            "details": self.details,
        }


class TestRunLogChunk(Base):
    __test__ = False
    __tablename__ = "test_run_log_chunks"
    __table_args__ = (
        UniqueConstraint("run_id", "attempt_id", "sequence", name="uq_test_run_log_chunks_attempt_seq"),
        Index("ix_test_run_log_chunks_run_seq", "run_id", "sequence"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(32), nullable=False)
    sequence: Mapped[int] = mapped_column(nullable=False)
    offset_bytes: Mapped[int] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

    def public(self):
        return {
            "sequence": self.sequence,
            "attempt_id": self.attempt_id,
            "offset_bytes": self.offset_bytes,
            "content": self.content,
            "created_at": self.created_at,
        }


class TestWebhookDelivery(Base):
    __test__ = False
    __tablename__ = "test_webhook_deliveries"
    __table_args__ = (
        Index("ix_test_webhook_deliveries_workflow_time", "workflow_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("test_workflows.id"), nullable=False)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("test_batches.id"), nullable=True)
    event: Mapped[str] = mapped_column(String(32), nullable=False)
    webhook_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    http_status: Mapped[int | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(String(240), nullable=True)
    created_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    delivered_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    def public(self):
        return {
            "id": self.id,
            "workflow_id": self.workflow_id,
            "batch_id": self.batch_id,
            "event": self.event,
            "webhook_kind": self.webhook_kind,
            "attempts": self.attempts,
            "status": self.status,
            "http_status": self.http_status,
            "error": self.error,
            "created_at": self.created_at,
            "delivered_at": self.delivered_at,
        }


class EnvironmentRole(Base):
    __tablename__ = "test_environment_roles"
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(120), primary_key=True)
    login: Mapped[str] = mapped_column(String(254))
    password_ref: Mapped[str] = mapped_column(String(128))
    password_ciphertext: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    company_id: Mapped[int | None] = mapped_column(nullable=True)


class EnvironmentDatabase(Base):
    __tablename__ = "test_environment_databases"
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    physical_database: Mapped[str] = mapped_column(String(120))


class WriteSlot(Base):
    __tablename__ = "test_write_slots"
    physical_database: Mapped[str] = mapped_column(String(120), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("test_batch_runs.run_id"), unique=True)
    reference: Mapped[str] = mapped_column(String(200))
    token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[int] = mapped_column(index=True, server_default="0")


class WriteAttempt(Base):
    __tablename__ = "test_write_attempts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("test_batch_runs.run_id"))
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    started: Mapped[bool] = mapped_column(server_default="false")


class BatchConflict(ValueError):
    pass


CI_SYSTEM_REQUEST_PREFIXES = ("ci-schedule:", "ci-trigger:")


cases_schema = TypeAdapter(tuple[CasePlan, ...])
ODOO_CHECK = "odoo-readonly-check"
REPOSITORY_PYTEST = "repository-pytest"
ODOO_E2E_PYTEST = "odoo-e2e-pytest"
PYTEST_EXECUTORS = (REPOSITORY_PYTEST, ODOO_E2E_PYTEST)
QUEUED_EXECUTORS = (ODOO_CHECK, REPOSITORY_PYTEST, ODOO_E2E_PYTEST)
ODOO_CHECK_REVISION = "r1"
CHECK_CASE = "odoo-session"
CHECK_ASSERTION = "own-user-record"
CHECK_LEASE_SECONDS = 90
WRITE_LEASE_SECONDS = 90


MAX_RPC_EVENTS = 200
EXPECTED_REPORTS = ("report.html", "report.junit.xml")
PENDING_STATUSES = ("test_staged", "test_queued", "test_running", "test_cancelling", "awaiting_results")
_identifier = r"^[A-Za-z_][A-Za-z0-9_]*$"


class RpcCall(BaseModel):
    """Whitelisted timing summary of one Odoo RPC; never carries request or response bodies."""
    model_config = ConfigDict(extra="forbid")
    service: str = Field(max_length=40, pattern=_identifier)
    method: str = Field(max_length=80, pattern=_identifier)
    model: str | None = Field(default=None, max_length=120, pattern=r"^[a-z0-9_.]+$")
    operation: str | None = Field(default=None, max_length=80, pattern=_identifier)
    span_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    started_at_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    status: Literal["ok", "error"]
    error_stage: Literal["transport", "http", "protocol", "remote"] | None = None
    http_status: int | None = Field(default=None, ge=100, le=599)
    retried: bool = False


@dataclass(frozen=True)
class CheckClaim:
    run_id: str
    lease: str
    environment: Environment | None
    diagnostic: str = ""
    attempt_id: str = ""
    batch_id: str = ""
    timeout_seconds: int | None = None


def fingerprint(data):
    return sha256(canonical(data).encode()).hexdigest()


@event.listens_for(Session, "after_commit")
def _deliver_batch_notifications(session):
    pending = session.info.pop("notify_batches", None)
    if not pending:
        return
    from dybot.testbot.notifications import notify_workflow_batch_if_needed

    for engine, batch_id in sorted(pending, key=lambda pair: pair[1]):
        notify_workflow_batch_if_needed(engine, batch_id)


@event.listens_for(Session, "after_rollback")
def _discard_batch_notifications(session):
    session.info.pop("notify_batches", None)


class Batches:
    def __init__(self, engine):
        self.engine = engine
        self.artifacts = ArtifactService(engine)
        self.insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[engine.dialect.name]

    @staticmethod
    def _record_event(db, run_id, kind, *, attempt_id=None, details=None):
        if db.scalar(select(Run.id).where(Run.id == run_id).with_for_update()) is None:
            raise ValueError("Test run not found")
        sequence = db.scalar(select(func.coalesce(func.max(TestRunEvent.sequence), 0)).where(
            TestRunEvent.run_id == run_id,
        )) + 1
        event = TestRunEvent(
            id=uuid4().hex,
            run_id=run_id,
            sequence=sequence,
            occurred_at_ms=time_ns() // 1_000_000,
            kind=kind,
            attempt_id=attempt_id,
            details=details or {},
        )
        db.add(event)
        return event

    @staticmethod
    def _attempt_id(lease):
        return sha256(("dybot-testbot-attempt:" + lease).encode()).hexdigest()[:32]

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

    def case_context(self, username, environment_id, case_id, revision=None, bound_environment=None):
        if (bound_environment is not None and environment_id != bound_environment
                or (revision is not None and not 1 <= revision <= 2147483647)):
            return None
        with Session(self.engine) as db:
            target_revision = revision
            if target_revision is None:
                target_revision = db.scalar(select(func.max(CaseRevision.revision)).where(
                    CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
                ))
                if target_revision is None:
                    return None
            row = db.execute(
                select(CaseRevision, Environment.name)
                .join(Environment, Environment.id == CaseRevision.environment_id)
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Environment.id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(CaseRevision.environment_id == environment_id, CaseRevision.case_id == case_id,
                       CaseRevision.revision == target_revision, User.username == username, User.active.is_(True))
            ).one_or_none()
            if row is None:
                return None
            item, environment_name = row
            if item.content.get("deleted"):
                return None
            case = item.public()
            database_registered = db.get(EnvironmentDatabase, environment_id) is not None
            plan = canonical({"id": case_id, "revision": target_revision, "assertions": case["assertions"]})
            repository_scripts = {
                head.id: (head.path, head.repository_id, head.active and repository_active)
                for head, repository_active in db.execute(
                    select(RepositoryScript, TestRepository.active)
                    .join(TestRepository, TestRepository.id == RepositoryScript.repository_id)
                    .where(TestRepository.environment_id == environment_id)
                )
            }
            scripts = db.scalars(select(Script).where(Script.environment_id == environment_id)
                                 .order_by(Script.id, Script.revision))
            return {
                "case": case,
                "environment": {"id": environment_id, "name": environment_name,
                                "write_database_registered": database_registered},
                "scripts": [
                    {"script_id": script.id, "revision": script.revision, "sha256": script.digest,
                     "active": repository_scripts.get(script.id, (None, None, True))[2],
                     **({"path": repository_scripts[script.id][0],
                         "repository_id": repository_scripts[script.id][1]}
                        if script.id in repository_scripts else {})}
                    for script in scripts if any(
                        snapshot["id"] == case_id and snapshot["revision"] == target_revision
                        and canonical(snapshot) == plan for snapshot in script.cases
                    )
                ],
            }

    def _register_script(self, identifier, revision, digest, cases, executor):
        with Session(self.engine) as db, db.begin():
            self._save_script(db, identifier, revision, digest, cases, executor)

    def submit_script(self, username, data: ScriptSubmission, bound_environment=None):
        if bound_environment is not None and data.environment_id != bound_environment:
            return None
        with Session(self.engine) as db, db.begin():
            environment = db.get(Environment, data.environment_id)
            if environment is None or not environment.active:
                return None
            grant = db.scalar(select(EnvironmentGrant).join(User).where(
                EnvironmentGrant.username == username,
                EnvironmentGrant.environment_id == data.environment_id, User.active.is_(True),
            ))
            if grant is None:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            cases = []
            for ref in sorted(data.cases, key=lambda item: item.case_id):
                item = db.get(CaseRevision, (data.environment_id, ref.case_id, ref.revision))
                cases.append(case_plan_for_revision(item, ref.case_id, ref.revision))
            frozen = self._save_script(db, data.script_id, data.revision, data.sha256,
                                       tuple(cases), "manual", data.environment_id)
            return {"environment_id": data.environment_id, "script_id": data.script_id,
                    "revision": data.revision, "sha256": data.sha256, "cases": frozen}

    def _save_script(self, db, identifier, revision, digest, cases, executor, environment_id=None,
                     *, content=None):
        Target(environment_id="_", script_id=identifier, revision=revision)
        if content is None and identifier.startswith("repo-") and db.get(RepositoryScript, identifier) is not None:
            raise ValueError("Use the repository script API to manage repository script revisions")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Expected a lowercase SHA-256 digest")
        if not cases or any(not case.assertions for case in cases):
            raise ValueError("Every registered case must have at least one assertion")
        # Reuse the report model's validation for duplicate case IDs.
        RunInput(environment_id="_", run_id="_", script_revision=revision, cases=cases, outcome="not_executed")
        serialized = cases_schema.dump_python(cases, mode="json")
        db.execute(self.insert(Script).values(
            id=identifier, revision=revision, digest=digest, cases=serialized, executor=executor,
            environment_id=environment_id, content=content,
        ).on_conflict_do_nothing(index_elements=[Script.id, Script.revision]))
        existing = db.get(Script, (identifier, revision))
        if (existing.digest, existing.executor, existing.environment_id, canonical(existing.cases),
                existing.content) != (
            digest, executor, environment_id, canonical(serialized), content,
        ):
            raise BatchConflict("Script revision already has a different snapshot")
        return serialized

    def start(self, username, targets, request_id, bound_environment=None, *, binding_id=None,
              fail_fast: bool = False, timeout_seconds: int | None = None, max_retries: int = 0):
        with Session(self.engine) as db, db.begin():
            return self._start(
                db, username, targets, request_id, bound_environment, binding_id=binding_id,
                fail_fast=fail_fast, timeout_seconds=timeout_seconds, max_retries=max_retries,
            )

    def _start(self, db, username, targets, request_id, bound_environment=None, *, binding_id=None,
               workflow_id=None, rerun_of=None, workflow_source=None, expected_binding_revision=None,
               workflow_repository_active=True, workflow_revision=None, rerun_scope=None,
               fail_fast: bool = False, timeout_seconds: int | None = None, max_retries: int = 0):
        BatchRequest(
            targets=targets, request_id=request_id,
            fail_fast=fail_fast, timeout_seconds=timeout_seconds, max_retries=max_retries,
        )
        if request_id.startswith(CI_SYSTEM_REQUEST_PREFIXES) and (
                rerun_of is not None or (workflow_source or {}).get("trigger") not in ("schedule", "token")):
            raise BatchConflict("Request ID prefix is reserved for automated CI triggers")
        ordered = sorted(targets, key=lambda target: (target.environment_id, target.script_id, target.revision))
        identities = {(target.environment_id, target.script_id, target.revision) for target in ordered}
        if len(identities) != len(ordered):
            raise ValueError("Duplicate test batch target")
        environments = {item.environment_id for item in targets}
        if bound_environment is not None and environments != {bound_environment}:
            return None
        snapshot = [target.snapshot() for target in ordered]
        policy_extra = {
            **({"fail_fast": True} if fail_fast else {}),
            **({"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}),
            **({"max_retries": max_retries} if max_retries else {}),
        }
        digest = fingerprint(
            (snapshot if not policy_extra else {"targets": snapshot, **policy_extra})
            if workflow_id is None else {
                "targets": snapshot, "workflow_id": workflow_id, "rerun_of": rerun_of, "source": workflow_source,
                **({"rerun_scope": rerun_scope} if rerun_scope == "unsuccessful" else {}),
                **policy_extra,
            }
        )
        identifier = uuid4().hex
        grants = set(db.scalars(select(EnvironmentGrant.environment_id).join(User).join(
            Environment, Environment.id == EnvironmentGrant.environment_id,
        ).where(
            EnvironmentGrant.username == username, EnvironmentGrant.environment_id.in_(environments),
            User.active.is_(True), Environment.active.is_(True),
        )))
        if grants != environments:
            return None
        binding = check_binding(db, binding_id, bound_environment)
        if binding_id is not None and binding is None:
            return None
        if expected_binding_revision is not None and (binding is None or binding.revision != expected_binding_revision):
            raise BatchConflict("The original check binding revision has changed")
        scripts = {}
        for target in ordered:
            script = db.get(Script, (target.script_id, target.revision))
            if script is None or script.environment_id not in (None, target.environment_id):
                return None
            scripts[target] = script
        managed = db.execute(select(RepositoryScript, TestRepository.active).join(TestRepository).where(
            RepositoryScript.id.in_({target.script_id for target in ordered}),
        ).order_by(TestRepository.id, RepositoryScript.id).with_for_update(of=TestRepository)).all()
        inserted = db.scalar(self.insert(Batch).values(
            id=identifier, username=username, request_id=request_id, request_digest=digest,
            workflow_id=workflow_id, rerun_of=rerun_of, workflow_source=workflow_source,
            workflow_revision=workflow_revision, rerun_scope=rerun_scope,
            fail_fast=bool(fail_fast), timeout_seconds=timeout_seconds, max_retries=max_retries,
        ).on_conflict_do_nothing(index_elements=[Batch.username, Batch.request_id]).returning(Batch.id))
        if inserted is None:
            batch = db.scalars(select(Batch).where(Batch.username == username,
                                                 Batch.request_id == request_id)).one()
            if batch.request_digest != digest:
                raise BatchConflict("Request ID already used for different batch targets")
            if any(script.executor == ODOO_CHECK for script in scripts.values()):
                check_routes = db.scalars(
                    select(Run.binding_id).join(BatchRun, BatchRun.run_id == Run.id)
                    .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                    .where(BatchRun.batch_id == batch.id, Script.executor == ODOO_CHECK)
                )
                if any(route != binding_id for route in check_routes):
                    raise BatchConflict("Request ID already used with a different check binding")
            return self._get(db, username, batch.id, bound_environment)
        if not workflow_repository_active or any(not head.active or not active for head, active in managed):
            raise BatchConflict("A repository or test script is archived")
        min_stage = min(target.stage for target in ordered)
        for target in ordered:
            run_id = uuid4().hex
            executor = scripts[target].executor
            ready_status = "test_queued" if executor in QUEUED_EXECUTORS else "awaiting_results"
            status = "test_staged" if target.stage > min_stage else ready_status
            check_route = binding if executor == ODOO_CHECK else None
            db.add(Run(id=run_id, environment_id=target.environment_id, username=username,
                       request_id=uuid4().hex, status=status, created_at=int(time()),
                       binding_id=check_route.id if check_route else None,
                       binding_revision=check_route.revision if check_route else None))
            db.flush()
            db.add(BatchRun(run_id=run_id, batch_id=identifier, script_id=target.script_id,
                            revision=target.revision, stage=target.stage, retry_count=0,
                            odoo_user_uid=target.odoo_user_uid,
                            odoo_user_login=target.odoo_user_login))
            self._record_event(db, run_id, "run_created", details={
                "status": status,
                "script_id": target.script_id,
                "script_revision": target.revision,
                "script_digest": scripts[target].digest,
                **({"stage": target.stage} if target.stage != 1 else {}),
            })
        db.flush()
        return self._get(db, username, identifier, bound_environment)

    def list_scripts(self, username, environment_id, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        with Session(self.engine) as db:
            allowed = db.scalar(select(EnvironmentGrant.environment_id).join(User).where(
                EnvironmentGrant.username == username,
                EnvironmentGrant.environment_id == environment_id,
                User.active.is_(True),
            ))
            if allowed is None:
                return None
            rows = db.execute(
                select(Script, RepositoryScript.path)
                .outerjoin(RepositoryScript, RepositoryScript.id == Script.id)
                .outerjoin(TestRepository, TestRepository.id == RepositoryScript.repository_id)
                .where(
                    or_(Script.environment_id.is_(None), Script.environment_id == environment_id),
                    or_(RepositoryScript.id.is_(None), RepositoryScript.active & TestRepository.active),
                )
                .order_by(Script.id, Script.revision)
            ).all()
            return [
                {
                    "script_id": item.id,
                    "path": path,
                    "revision": item.revision,
                    "sha256": item.digest,
                    "executor": item.executor,
                    "scope": "environment" if item.environment_id else "global",
                    "case_count": len(item.cases),
                }
                for item, path in rows
            ]

    def list_odoo_users(self, username, environment_id, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        with Session(self.engine) as db:
            allowed = db.scalar(select(EnvironmentGrant.environment_id).join(User).where(
                EnvironmentGrant.username == username,
                EnvironmentGrant.environment_id == environment_id,
                User.active.is_(True),
            ))
            environment = db.get(Environment, environment_id) if allowed else None
            if environment is None or not environment.active:
                return None
            db.expunge(environment)
        from dybot.runtime.runner import odoo_rpc
        with odoo_rpc(environment, login=environment.login) as (_, execute):
            users = execute("res.users", "search_read", [[("active", "=", True)]], {
                "fields": ["id", "login", "name"], "order": "name, login", "limit": 500,
            })
        return [
            {
                "id": item["id"],
                "login": item["login"],
                "name": item["name"] if isinstance(item.get("name"), str) else "",
            }
            for item in users
            if type(item.get("id")) is int and isinstance(item.get("login"), str) and item["login"].strip()
        ]

    def resolve_odoo_user(self, username, environment_id, selector, bound_environment=None):
        if not isinstance(selector, str) or not selector.strip():
            raise ValueError("Odoo user selector must be non-empty")
        users = self.list_odoo_users(username, environment_id, bound_environment)
        if users is None:
            return None
        needle = selector.strip().casefold()
        exact_login = [
            user for user in users
            if isinstance(user.get("login"), str) and user["login"].casefold() == needle
        ]
        matches = exact_login or [
            user for user in users
            if isinstance(user.get("name"), str) and user["name"].casefold() == needle
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Odoo user name is ambiguous; use the exact login")
        raise ValueError("Odoo user not found in the authorized environment")

    def list_batches(self, username, bound_environment=None, *, limit=20, workflow_id=None,
                     environment_id=None, offset=0):
        if not 1 <= limit <= 50:
            raise ValueError("Batch list limit must be between 1 and 50")
        if not 0 <= offset <= 2147483647:
            raise ValueError("Batch list offset must be between 0 and 2147483647")
        with Session(self.engine) as db:
            permissions = dict(db.execute(select(EnvironmentGrant.environment_id, EnvironmentGrant.test_case_edit).join(User).where(
                EnvironmentGrant.username == username, User.active.is_(True),
            )).all())
            grants = set(permissions)
            if bound_environment is not None:
                grants &= {bound_environment}
            if not grants:
                return []
            disallowed = (
                select(BatchRun.batch_id)
                .join(Run, Run.id == BatchRun.run_id)
                .where(~Run.environment_id.in_(grants))
            )
            query = (
                select(Batch, func.min(Run.created_at))
                .join(BatchRun, BatchRun.batch_id == Batch.id)
                .join(Run, Run.id == BatchRun.run_id)
                .outerjoin(TestRunEvent, (TestRunEvent.run_id == Run.id) & (TestRunEvent.kind == "run_created"))
                .where(~Batch.id.in_(disallowed))
                .group_by(Batch.id)
                .order_by(func.coalesce(func.min(TestRunEvent.occurred_at_ms),
                                        func.min(Run.created_at).cast(BigInteger) * 1000).desc(), Batch.id.desc())
                .limit(limit)
                .offset(offset)
            )
            if environment_id is not None:
                query = query.where(Run.environment_id == environment_id)
            if workflow_id is not None:
                query = query.where(Batch.workflow_id == workflow_id)
            recent = db.execute(query).all()
            if not recent:
                return []
            batch_ids = [batch.id for batch, _ in recent]
            grouped = {batch_id: [] for batch_id in batch_ids}
            for batch_id, run, script in db.execute(
                select(BatchRun.batch_id, Run, Script)
                .join(Run, Run.id == BatchRun.run_id)
                .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                .where(BatchRun.batch_id.in_(batch_ids))
                .order_by(Run.environment_id, Script.id, Script.revision)
            ):
                grouped[batch_id].append((run, script))
            spans = {
                batch_id: max(0, ended - started)
                for batch_id, started, ended in db.execute(
                    select(BatchRun.batch_id, func.min(TestRunEvent.occurred_at_ms), func.max(TestRunEvent.occurred_at_ms))
                    .join(TestRunEvent, TestRunEvent.run_id == BatchRun.run_id)
                    .where(BatchRun.batch_id.in_(batch_ids))
                    .group_by(BatchRun.batch_id)
                )
                if started is not None and ended is not None
            }
            items = []
            for batch, created_at in recent:
                pairs = grouped[batch.id]
                cancelling = any(r.status == "test_cancelling" for r, _ in pairs)
                counts = {
                    "runs": len(pairs),
                    "passed": sum(r.result is not None and r.result["result"] == "passed" for r, _ in pairs),
                    "failed": sum(r.result is not None and r.result["result"] not in ("passed", "unverified", "cancelled")
                                  for r, _ in pairs),
                    "unverified": sum(r.result is not None and r.result["result"] == "unverified" for r, _ in pairs),
                    "cancelled": sum(r.result is not None and r.result["result"] == "cancelled" for r, _ in pairs),
                    "pending": sum(r.status in PENDING_STATUSES for r, _ in pairs),
                    "reconciling": sum(r.status == "reconciling" for r, _ in pairs),
                }
                all_passed = bool(pairs) and counts["passed"] == len(pairs)
                if counts["reconciling"]:
                    conclusion = "reconciling"
                elif counts["pending"]:
                    conclusion = "pending"
                elif all_passed:
                    conclusion = "passed"
                elif counts["cancelled"] and counts["passed"] + counts["cancelled"] == len(pairs):
                    conclusion = "cancelled"
                else:
                    conclusion = "not_passed"
                items.append({
                    "id": batch.id,
                    **self._workflow_metadata(batch),
                    "request_id": batch.request_id,
                    "submitted_by": batch.username,
                    "created_at": created_at,
                    "environments": sorted({r.environment_id for r, _ in pairs}),
                    "scripts": sorted({f"{s.id}@{s.revision}" for _, s in pairs}),
                    "executors": sorted({s.executor for _, s in pairs}),
                    "cancelling": cancelling,
                    "cancellable": batch.workflow_id is not None and not cancelling and bool(counts["pending"])
                    and all(s.executor in PYTEST_EXECUTORS and (batch.username == username
                            or permissions[r.environment_id]) for r, s in pairs),
                    "all_passed": all_passed,
                    "conclusion": conclusion,
                    "duration_ms": None if counts["pending"] or counts["reconciling"] else spans.get(batch.id),
                    "counts": counts,
                })
            return items

    def get(self, username, batch_id, bound_environment=None):
        with Session(self.engine) as db:
            return self._get(db, username, batch_id, bound_environment)

    def compare(self, username, batch_id, baseline_batch_id=None, bound_environment=None):
        """Compare frozen assertion outcomes with another authorized batch."""
        with Session(self.engine) as db:
            current = self._get(db, username, batch_id, bound_environment)
            if current is None:
                return None
            current_batch = db.get(Batch, batch_id)

            if baseline_batch_id is None:
                if current_batch.workflow_id is None:
                    return {"batch_id": batch_id, "baseline_batch_id": None,
                            "new_failures": [], "fixed": [], "still_failing": [], "unverified": []}
                submitted = (
                    select(BatchRun.batch_id, func.min(TestRunEvent.occurred_at_ms).label("submitted_at"))
                    .join(Batch, Batch.id == BatchRun.batch_id)
                    .join(TestRunEvent, TestRunEvent.run_id == BatchRun.run_id)
                    .where(Batch.workflow_id == current_batch.workflow_id, TestRunEvent.kind == "run_created")
                    .group_by(BatchRun.batch_id)
                    .subquery()
                )
                current_submission = select(submitted.c.submitted_at).where(
                    submitted.c.batch_id == batch_id,
                ).scalar_subquery()
                candidate_ids = db.scalars(
                    select(submitted.c.batch_id)
                    .where(or_(
                        submitted.c.submitted_at < current_submission,
                        (submitted.c.submitted_at == current_submission) & (submitted.c.batch_id < batch_id),
                    ))
                    .order_by(submitted.c.submitted_at.desc(), submitted.c.batch_id.desc())
                ).all()
                for candidate_id in candidate_ids:
                    candidate = self._get(db, username, candidate_id, bound_environment)
                    if candidate and candidate["runs"] and all(
                        run["status"] == "finished" and run["result"]
                        and run["result"]["result"] == "passed" for run in candidate["runs"]
                    ):
                        baseline_batch_id = candidate_id
                        break
            baseline = None if baseline_batch_id is None else self._get(
                db, username, baseline_batch_id, bound_environment,
            )
            if baseline_batch_id is not None and baseline is None:
                return None
            if baseline is not None:
                baseline_batch = db.get(Batch, baseline_batch_id)
                if baseline_batch.workflow_id != current_batch.workflow_id:
                    raise ValueError("Batches must belong to the same workflow")
                if {run["environment_id"] for run in baseline["runs"]} != {
                    run["environment_id"] for run in current["runs"]
                }:
                    raise ValueError("Batches must cover the same environments")

            def target_identity(run):
                return run["environment_id"], run["script_id"], run.get("stage", 1)

            repeated_targets = set()
            for batch in (baseline, current):
                seen_targets = set()
                for run in batch["runs"] if batch is not None else ():
                    identity = target_identity(run)
                    if identity in seen_targets:
                        repeated_targets.add(identity)
                    seen_targets.add(identity)

            def outcomes(batch):
                result = {}
                for run in batch["runs"]:
                    target = target_identity(run)
                    revision = run["revision"] if target in repeated_targets else ""
                    run_result = run.get("result") or {}
                    for case in run_result.get("cases", ()):
                        for assertion in case.get("assertions", ()):
                            key = (*target, revision, "assertion", case["id"], assertion["id"])
                            result[key] = {
                                "environment_id": run["environment_id"], "run_id": run["id"],
                                "kind": "assertion",
                                "case_id": case["id"], "case_revision": case["revision"],
                                "assertion_id": assertion["id"], "status": assertion["status"],
                            }
                    for test in run_result.get("pytest_tests", ()):
                        key = (*target, revision, "pytest", test["name"], "")
                        result[key] = {
                            "environment_id": run["environment_id"], "run_id": run["id"],
                            "kind": "pytest", "test_name": test["name"], "status": test["status"],
                        }
                return result

            before = {} if baseline is None else outcomes(baseline)
            after = outcomes(current)
            changes = {"new_failures": [], "fixed": [], "still_failing": [], "unverified": []}
            for key in sorted(before.keys() | after.keys()):
                previous, latest = before.get(key), after.get(key)
                before_status = None if previous is None else previous["status"]
                after_status = None if latest is None else latest["status"]
                before_failed = before_status is not None and before_status not in (
                    "passed", "unverified", "skipped", "not_executed",
                )
                after_failed = after_status is not None and after_status not in (
                    "passed", "unverified", "skipped", "not_executed",
                )
                if previous is None or latest is None or before_status in (
                    "unverified", "skipped", "not_executed",
                ) or after_status in ("unverified", "skipped", "not_executed"):
                    category = "unverified"
                elif before_failed and after_failed:
                    category = "still_failing"
                elif before_failed and after_status == "passed":
                    category = "fixed"
                elif not before_failed and after_failed:
                    category = "new_failures"
                else:
                    continue
                changes[category].append({**(latest or previous),
                                          "baseline_status": None if previous is None else previous["status"],
                                          "current_status": None if latest is None else latest["status"]})
            return {"batch_id": batch_id, "baseline_batch_id": baseline_batch_id, **changes}

    def start_run(self, username, environment_id, script_id, script_revision, request_id,
                  bound_environment=None, *, binding_id=None):
        target = Target(environment_id=environment_id, script_id=script_id, revision=script_revision)
        batch = self.start(username, [target], request_id, bound_environment, binding_id=binding_id)
        if batch is None:
            return None
        return {"run_id": batch["runs"][0]["id"], "batch_id": batch["id"]}

    def get_run(self, username, run_id, bound_environment=None):
        with Session(self.engine) as db:
            row = db.execute(
                select(Run, BatchRun, Script)
                .join(BatchRun, BatchRun.run_id == Run.id)
                .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Run.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(Run.id == run_id, EnvironmentGrant.username == username, User.active.is_(True))
            ).one_or_none()
            if row is None:
                return None
            run, link, script = row
            if bound_environment is not None and run.environment_id != bound_environment:
                return None
            return {**self._public_run(run, script, link), "batch_id": link.batch_id}

    def get_report(self, username, run_id, bound_environment=None):
        run = self.get_run(username, run_id, bound_environment)
        if run is None:
            return None
        if run["result"] is None:
            return {"run_id": run_id, "status": run["status"], "result": None, "reports": []}
        items = self.artifacts.list(username, run_id, bound_environment)
        if items is None:
            return None
        return {"run_id": run_id, "status": run["status"], "result": run["result"],
                "reports": [item for item in items if item["name"] in (*EXPECTED_REPORTS, "pytest.junit.xml")]}

    def get_run_logs(self, username, run_id, bound_environment=None, *, after_sequence=0):
        if not 0 <= after_sequence <= 2147483647:
            raise ValueError("after_sequence must be between 0 and 2147483647")
        if after_sequence < 0:
            raise ValueError("after_sequence must be non-negative")
        with Session(self.engine) as db:
            run = db.execute(
                select(Run.id, Run.status, EnvironmentGrant.environment_id)
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Run.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(Run.id == run_id, EnvironmentGrant.username == username, User.active.is_(True))
            ).one_or_none()
            if run is None or (bound_environment is not None and run.environment_id != bound_environment):
                return None
            chunks = db.scalars(
                select(TestRunLogChunk)
                .where(TestRunLogChunk.run_id == run_id)
                .order_by(TestRunLogChunk.offset_bytes, TestRunLogChunk.id)
                .offset(after_sequence).limit(200)
            ).all()
            byte_len = (
                func.octet_length(TestRunLogChunk.content)
                if db.bind.dialect.name == "postgresql"
                else func.length(func.cast(TestRunLogChunk.content, LargeBinary))
            )
            latest_seq, total_bytes = db.execute(
                select(func.count(), func.coalesce(func.sum(byte_len), 0))
                .where(TestRunLogChunk.run_id == run_id)
            ).one()
            return {
                "run_id": run_id,
                "status": run.status,
                "chunks": [{**chunk.public(), "sequence": index}
                           for index, chunk in enumerate(chunks, after_sequence + 1)],
                "next_sequence": after_sequence + len(chunks),
                "latest_sequence": int(latest_seq),
                "total_bytes": int(total_bytes),
            }

    def _append_run_log_in(self, db, run_id: str, attempt_id: str, sequence: int, chunk: str, *, max_bytes: int = 512 * 1024):
        if not 1 <= sequence <= 2147483647:
            raise ValueError("sequence must be between 1 and 2147483647")
        # Serialize appends to preserve a stable per-run ordering across attempts.
        if db.scalar(update(Run).where(Run.id == run_id).values(status=Run.status).returning(Run.id)) is None:
            raise ValueError("Test run not found")
        existing = db.scalar(select(TestRunLogChunk).where(
            TestRunLogChunk.run_id == run_id,
            TestRunLogChunk.attempt_id == attempt_id,
            TestRunLogChunk.sequence == sequence,
        ))
        if existing is not None:
            return {"accepted": True, "duplicate": True, "truncated": False, "sequence": sequence}
        chunk = chunk.replace("\x00", "\ufffd")
        if not chunk:
            return {"accepted": True, "duplicate": False, "truncated": False, "sequence": sequence}
        byte_len = (
            func.octet_length(TestRunLogChunk.content)
            if db.bind.dialect.name == "postgresql"
            else func.length(func.cast(TestRunLogChunk.content, LargeBinary))
        )
        current_bytes = int(db.scalar(
            select(func.coalesce(func.sum(byte_len), 0))
            .where(TestRunLogChunk.run_id == run_id)
        ) or 0)
        remaining = max_bytes - current_bytes
        if remaining <= 0:
            return {"accepted": False, "duplicate": False, "truncated": True, "sequence": sequence}
        encoded = chunk.encode("utf-8")
        if len(encoded) > remaining:
            stored = encoded[:remaining].decode("utf-8", errors="ignore")
            if not stored:
                return {"accepted": False, "duplicate": False, "truncated": True, "sequence": sequence}
            truncated = True
        else:
            stored = chunk
            truncated = False
        db.add(TestRunLogChunk(
            id=uuid4().hex,
            run_id=run_id,
            attempt_id=attempt_id,
            sequence=sequence,
            offset_bytes=current_bytes,
            content=stored,
            created_at=int(time()),
        ))
        return {"accepted": True, "duplicate": False, "truncated": truncated, "sequence": sequence}

    def append_run_log(self, run_id: str, attempt_id: str, sequence: int, chunk: str):
        with Session(self.engine) as db, db.begin():
            return self._append_run_log_in(db, run_id, attempt_id, sequence, chunk)

    def get_events(self, username, run_id, bound_environment=None):
        with Session(self.engine) as db:
            run = db.execute(
                select(Run.id, EnvironmentGrant.environment_id)
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Run.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(Run.id == run_id, EnvironmentGrant.username == username, User.active.is_(True))
            ).one_or_none()
            if run is None or (bound_environment is not None and run.environment_id != bound_environment):
                return None
            events = db.scalars(select(TestRunEvent).where(
                TestRunEvent.run_id == run_id,
            ).order_by(TestRunEvent.sequence)).all()
            public_events = []
            attempt_started_at = {}
            for event in events:
                item = event.public()
                if event.kind in ("runner_claimed", "physical_database_claimed", "write_package_started") and event.attempt_id:
                    attempt_started_at.setdefault(event.attempt_id, event.occurred_at_ms)
                if event.kind in ("runner_lease_expired", "write_claim_expired", "reconciliation_requested",
                                  "retry_scheduled", "run_finished") and event.attempt_id:
                    started_at = attempt_started_at.get(event.attempt_id)
                    if started_at is not None:
                        item["details"] = {
                            **item["details"],
                            "attempt_duration_ms": max(0, event.occurred_at_ms - started_at),
                        }
                public_events.append(item)
            return {"run_id": run_id, "events": public_events}

    def get_trace(self, username, batch_id, bound_environment=None):
        """Locate each run's Runner attempts, target, write claim, reports and evidence gaps."""
        with Session(self.engine) as db:
            batch = self._get(db, username, batch_id, bound_environment)
            if batch is None:
                return None
            owner = db.get(Batch, batch_id)
            run_ids = [run["id"] for run in batch["runs"]]
            rows = {run.id: (run, script, environment) for run, script, environment in db.execute(
                select(Run, Script, Environment)
                .join(BatchRun, BatchRun.run_id == Run.id)
                .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                .join(Environment, Environment.id == Run.environment_id)
                .where(Run.id.in_(run_ids))
            )}
            databases = {item.environment_id: item.physical_database for item in db.scalars(
                select(EnvironmentDatabase).where(EnvironmentDatabase.environment_id.in_(
                    {environment.id for _, _, environment in rows.values()})))}
            permissions = {} if owner.workflow_id is None else dict(db.execute(
                select(EnvironmentGrant.environment_id, EnvironmentGrant.test_case_edit).join(User).where(
                    EnvironmentGrant.username == username,
                    EnvironmentGrant.environment_id.in_({environment.id for _, _, environment in rows.values()}),
                    User.active.is_(True),
                )
            ).all())
            slots = {slot.run_id: slot for slot in db.scalars(select(WriteSlot).where(WriteSlot.run_id.in_(run_ids)))}
            events, artifacts = {}, {}
            for event in db.scalars(select(TestRunEvent).where(TestRunEvent.run_id.in_(run_ids))
                                    .order_by(TestRunEvent.run_id, TestRunEvent.sequence)):
                events.setdefault(event.run_id, []).append(event)
            for item in db.scalars(select(Artifact).join(Run, Run.id == Artifact.run_id).where(
                    Artifact.run_id.in_(run_ids), run_visible_to(username)).order_by(Artifact.name)):
                artifacts.setdefault(item.run_id, []).append(item.public())
            now = int(time())
            runs = [self._trace_run(*rows[run_id], databases, slots.get(run_id), events.get(run_id, []),
                                    artifacts.get(run_id, []), now) for run_id in run_ids]
        summary = {
            "runs": len(runs),
            "passed": sum(run["result"] is not None and run["result"]["result"] == "passed" for run in runs),
            "cancelled": sum(run["result"] is not None and run["result"]["result"] == "cancelled" for run in runs),
            "pending": sum(run["status"] in PENDING_STATUSES for run in runs),
            "reconciling": sum(run["status"] == "reconciling" for run in runs),
            "attempts": sum(len(run["attempts"]) for run in runs),
            "rpc_calls": sum(run["rpc"]["calls"] for run in runs),
            "rpc_errors": sum(run["rpc"]["errors"] for run in runs),
            "issues": sum(len(run["issues"]) for run in runs),
            "issue_runs": sum(bool(run["issues"]) for run in runs),
        }
        if summary["pending"] or summary["reconciling"]:
            conclusion = "pending"
        elif batch["all_passed"] and not summary["issues"]:
            conclusion = "passed"
        elif summary["cancelled"] and summary["passed"] + summary["cancelled"] == len(runs):
            conclusion = "cancelled"
        else:
            conclusion = "not_passed"
        workflow_state = {}
        if owner.workflow_id is not None:
            cancelling = any(run["status"] == "test_cancelling" for run in runs)
            workflow_state = {
                "cancelling": cancelling,
                "cancellable": not cancelling and bool(summary["pending"]) and all(
                    run["script"]["executor"] in PYTEST_EXECUTORS
                    and (owner.username == username or permissions.get(run["environment"]["id"], False))
                    for run in runs
                ),
            }
        return {"batch_id": batch_id, "trace_id": batch_id, "request_id": owner.request_id,
                "submitted_by": owner.username, "conclusion": conclusion, "summary": summary, "runs": runs,
                **self._workflow_metadata(owner), **workflow_state}

    @staticmethod
    def _trace_run(run, script, environment, databases, slot, events, artifacts, now):
        attempts = {}
        rpc_total = {"calls": 0, "errors": 0, "total_ms": 0, "max_ms": 0}
        archived_reports = {}
        for event in events:
            details = event.details or {}
            if event.kind == "run_finished":
                archived_reports = {item["name"]: item["sha256"] for item in details.get("reports", [])}
            if not event.attempt_id:
                continue
            attempt = attempts.setdefault(event.attempt_id, {
                "attempt_id": event.attempt_id, "kind": None, "number": None, "runner": None,
                "started_at_ms": None, "ended_at_ms": None, "duration_ms": None,
                "outcome": "running", "reason": None,
                "rpc": {"calls": 0, "errors": 0, "total_ms": 0, "max_ms": 0}, "rpc_errors": [],
            })
            if event.kind == "runner_claimed":
                attempt.update(kind="runner", number=details.get("attempt_number"),
                               runner=details.get("runner"), started_at_ms=event.occurred_at_ms)
            elif event.kind in ("physical_database_claimed", "write_package_started"):
                attempt["kind"] = attempt["kind"] or "write"
                if attempt["started_at_ms"] is None:
                    attempt["started_at_ms"] = event.occurred_at_ms
            elif event.kind == "runner_claim_rejected":
                attempt.update(outcome="rejected", reason=details.get("reason"), ended_at_ms=event.occurred_at_ms)
            elif event.kind == "runner_lease_expired":
                attempt.update(outcome="lease_expired", ended_at_ms=event.occurred_at_ms)
            elif event.kind == "write_claim_expired":
                attempt.update(outcome="write_claim_expired", ended_at_ms=event.occurred_at_ms)
            elif event.kind == "reconciliation_requested":
                attempt.update(outcome="reconciling", ended_at_ms=event.occurred_at_ms)
            elif event.kind == "cancellation_requested":
                attempt.update(outcome="cancelling", reason=details.get("requested_by"))
            elif event.kind == "retry_scheduled":
                attempt.update(
                    outcome="failed",
                    reason=f"retry:{details.get('retry_number')}/{details.get('max_retries')}",
                    ended_at_ms=event.occurred_at_ms,
                )
            elif event.kind == "run_finished":
                attempt.update(outcome="finished", reason=details.get("result"), ended_at_ms=event.occurred_at_ms)
            elif event.kind == "odoo_rpc_call":
                duration = int(details.get("duration_ms") or 0)
                failed = details.get("status") == "error"
                for bucket in (attempt["rpc"], rpc_total):
                    bucket["calls"] += 1
                    bucket["errors"] += failed
                    bucket["total_ms"] += duration
                    bucket["max_ms"] = max(bucket["max_ms"], duration)
                if failed:
                    attempt["rpc_errors"].append({key: details.get(key) for key in (
                        "span_id", "service", "method", "model", "operation", "error_stage", "http_status",
                    )})
        for attempt in attempts.values():
            if attempt["started_at_ms"] is not None and attempt["ended_at_ms"] is not None:
                attempt["duration_ms"] = max(0, attempt["ended_at_ms"] - attempt["started_at_ms"])

        issues = []
        result = run.result
        if run.status in PENDING_STATUSES:
            issues.append({"kind": "result_pending", "status": run.status})
        if run.status == "reconciling":
            issues.append({"kind": "reconciliation_required", "reference": slot.reference if slot else None})
        if slot is not None and slot.expires_at <= now and run.status != "finished":
            issues.append({"kind": "write_claim_expired", "reference": slot.reference})
        if result is not None:
            if result["result"] != "passed":
                issues.append({"kind": "run_not_passed", "result": result["result"],
                               "diagnostic": result.get("diagnostic", "")})
            for case in result["cases"]:
                for assertion in case["assertions"]:
                    if assertion["status"] != "passed":
                        issues.append({
                            "kind": "assertion_unverified" if assertion["status"] == "unverified"
                            else "assertion_failed",
                            "case_id": case["id"], "case_revision": case["revision"],
                            "assertion_id": assertion["id"],
                        })
            for item in result.get("pytest_tests", ()):
                if item["status"] != "passed":
                    issues.append({"kind": "pytest_test_" + item["status"], "name": item["name"]})
            if not result["cleanup_ok"]:
                issues.append({"kind": "cleanup_unconfirmed"})
            stored = {item["name"]: item["sha256"] for item in artifacts}
            for name in EXPECTED_REPORTS:
                if name not in stored:
                    issues.append({"kind": "report_missing", "name": name})
                elif name in archived_reports and archived_reports[name] != stored[name]:
                    issues.append({"kind": "report_digest_mismatch", "name": name})

        return {
            "run_id": run.id,
            "status": run.status,
            "queued_at": run.created_at,
            "environment": {"id": environment.id, "name": environment.name,
                            "database": environment.database,
                            "physical_database": databases.get(environment.id)},
            "script": {"id": script.id, "revision": script.revision, "sha256": script.digest,
                       "executor": script.executor},
            "binding": ({"id": run.binding_id, "revision": run.binding_revision}
                        if run.binding_id is not None else None),
            "result": None if result is None else {
                "result": result["result"], "diagnostic": result.get("diagnostic", ""),
                "cleanup_ok": result["cleanup_ok"], "reports_archived": result["reports_archived"],
                "cases": len(result["cases"]),
            },
            "attempts": list(attempts.values()),
            "rpc": rpc_total,
            "write_claim": None if slot is None else {
                "physical_database": slot.physical_database, "reference": slot.reference,
                "lease_expires_at": slot.expires_at, "expired": slot.expires_at <= now,
            },
            "reports": [item for item in artifacts if item["name"] in EXPECTED_REPORTS],
            "last_event": None if not events else {
                "sequence": events[-1].sequence, "kind": events[-1].kind,
                "occurred_at_ms": events[-1].occurred_at_ms,
            },
            "issues": issues,
        }

    @staticmethod
    def _public_run(run, script, link=None):
        extra = {}
        if link is not None:
            if link.stage and link.stage != 1:
                extra["stage"] = link.stage
            if link.retry_count:
                extra["retry_count"] = link.retry_count
        return {**run.public(), "script_id": script.id, "revision": script.revision,
                "script_digest": script.digest, **extra}

    @staticmethod
    def _workflow_metadata(batch):
        if batch.workflow_id is None:
            return {}
        return {"workflow_id": batch.workflow_id, "rerun_of": batch.rerun_of, "source": batch.workflow_source,
                "workflow_revision": batch.workflow_revision or 1,
                **({"rerun_scope": batch.rerun_scope or "all"} if batch.rerun_of else {})}

    @staticmethod
    def _get(db, username, batch_id, bound_environment):
        user = db.get(User, username)
        if user is None or not user.active:
            return None
        rows = db.execute(
            select(Run, Script, BatchRun, EnvironmentGrant.environment_id)
            .join(BatchRun, BatchRun.run_id == Run.id)
            .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
            .outerjoin(EnvironmentGrant, (EnvironmentGrant.environment_id == Run.environment_id)
                       & (EnvironmentGrant.username == username))
            .where(BatchRun.batch_id == batch_id)
            .order_by(Run.environment_id, Script.id, Script.revision)
        ).all()
        if not rows or any(grant is None or (bound_environment is not None and grant != bound_environment)
                           for _, _, _, grant in rows):
            return None
        runs = [Batches._public_run(run, script, link) for run, script, link, _ in rows]
        return {"id": batch_id, "runs": runs,
                **Batches._workflow_metadata(db.get(Batch, batch_id)),
                "all_passed": all(run["result"] and run["result"]["result"] == "passed" for run in runs)}

    def claim_odoo_check(self, runner_id=None):
        return self._claim_test(runner_id, ODOO_CHECK)

    def claim_repository_pytest(self, runner_id=None):
        return self._claim_test(runner_id, REPOSITORY_PYTEST)

    def claim_odoo_e2e_pytest(self, runner_id=None):
        return self._claim_test(runner_id, ODOO_E2E_PYTEST)

    def heartbeat_e2e(self, claim):
        with Session(self.engine) as db, db.begin():
            now = int(time())
            run = db.scalars(select(Run).where(
                Run.id == claim.run_id,
                Run.status == "test_running",
                Run.lease_token == claim.lease,
                Run.lease_until > now,
            ).with_for_update()).one_or_none()
            if run is not None:
                run.lease_until = max(run.lease_until or 0, now + CHECK_LEASE_SECONDS)
            if run is None:
                return False
            slot = db.scalar(select(WriteSlot).where(
                WriteSlot.run_id == claim.run_id, WriteSlot.token == claim.lease,
            ).with_for_update())
            if slot is not None:
                if slot.expires_at <= now:
                    raise BatchConflict("Write claim expired and requires reconciliation")
                slot.expires_at = max(slot.expires_at, now + WRITE_LEASE_SECONDS)
            return True

    def pytest_should_stop(self, claim):
        with Session(self.engine) as db:
            if self._pytest_should_stop(db.get(Run, claim.run_id), claim.lease):
                return True
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == claim.run_id))
            if slot is not None and (slot.token != claim.lease or slot.expires_at <= int(time())):
                return True
            return False

    @staticmethod
    def _pytest_should_stop(run, lease):
        return (run is None or run.status != "test_running" or run.lease_token != lease
                or run.lease_until is None or run.lease_until <= int(time()))

    def expire_pytest_cancellations(self):
        with Session(self.engine) as db, db.begin():
            return self._expire_pytest_cancellations_in(db)

    def _expire_pytest_cancellations_in(self, db, now: int | None = None):
        current = int(time()) if now is None else int(now)
        query = select(Run.id).where(Run.status == "test_cancelling", Run.lease_until <= current)
        run_ids = db.scalars(query).all()
        expired_count = 0
        for run_id in run_ids:
            link = db.get(BatchRun, run_id)
            if link is not None:
                db.scalar(select(Batch.id).where(Batch.id == link.batch_id).with_for_update())
            run = db.scalar(select(Run).where(
                Run.id == run_id, Run.status == "test_cancelling", Run.lease_until <= current,
            ).with_for_update())
            if run is None:
                continue
            attempt = self._attempt_id(run.lease_token) if run.lease_token else None
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run.id))
            run.lease_token = run.lease_until = None
            if slot is not None:
                run.status = "reconciling"
                self._record_event(db, run.id, "write_claim_expired", attempt_id=attempt,
                                   details={"lease_expires_at": slot.expires_at})
                link = db.get(BatchRun, run.id)
                batch = db.get(Batch, link.batch_id) if link is not None else None
                if batch is not None and batch.workflow_id is not None:
                    db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))
            else:
                run.status = "finished"
                link = db.get(BatchRun, run.id)
                script = db.get(Script, (link.script_id, link.revision))
                self._archive(db, run, link, script, Completion(
                    outcome="execution_error", diagnostic="pytest_cancellation_unconfirmed",
                ), attempt_id=attempt)
            expired_count += 1
        return expired_count

    def _claim_test(self, runner_id, executor):
        if runner_id is not None and (not 1 <= len(runner_id) <= 80 or any(
                not (char.isascii() and (char.isalnum() or char in "._-")) for char in runner_id)):
            raise ValueError("Runner ID must use 1-80 ASCII letters, digits, dots, dashes or underscores")
        with Session(self.engine) as db, db.begin():
            return self._claim_test_in(db, runner_id, executor)

    def _claim_test_in(self, db, runner_id, executor):
        now = int(time())
        lease = uuid4().hex
        eligible = or_(Run.status == "test_queued",
                       (Run.status == "test_running") & (Run.lease_until <= now))
        filters = [eligible, Script.executor == executor]
        if executor == ODOO_E2E_PYTEST:
            busy_envs = select(EnvironmentDatabase.environment_id).join(
                WriteSlot, WriteSlot.physical_database == EnvironmentDatabase.physical_database,
            )
            filters.append(~Run.environment_id.in_(busy_envs))
        candidate = (
            select(Run.id).join(BatchRun, BatchRun.run_id == Run.id)
            .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
            .where(*filters)
            .order_by(Run.created_at, Run.id).limit(1)
            .with_for_update(of=Run, skip_locked=True).scalar_subquery()
        )
        run = db.scalars(update(Run).where(Run.id == candidate, eligible).values(
            status="test_running", lease_token=lease, lease_until=now + CHECK_LEASE_SECONDS,
        ).returning(Run)).one_or_none()
        if run is None:
            return None
        attempt_id = self._attempt_id(lease)
        previous_attempts = db.scalar(select(func.count()).select_from(TestRunEvent).where(
            TestRunEvent.run_id == run.id,
            TestRunEvent.kind == "runner_claimed",
        ))
        if previous_attempts:
            previous_claim = db.scalars(select(TestRunEvent).where(
                TestRunEvent.run_id == run.id,
                TestRunEvent.kind == "runner_claimed",
            ).order_by(TestRunEvent.sequence.desc()).limit(1)).one()
            previous_closed = db.scalar(select(TestRunEvent.id).where(
                TestRunEvent.run_id == run.id,
                TestRunEvent.attempt_id == previous_claim.attempt_id,
                TestRunEvent.kind.in_(("retry_scheduled", "run_finished", "runner_claim_rejected", "runner_lease_expired")),
            ).limit(1)) is not None
            if not previous_closed:
                self._record_event(db, run.id, "runner_lease_expired",
                                   attempt_id=previous_claim.attempt_id,
                                   details={"reclaimed_by": attempt_id})
        batch_id = db.get(BatchRun, run.id).batch_id
        batch = db.get(Batch, batch_id)
        timeout_seconds = batch.timeout_seconds if batch is not None else None
        if timeout_seconds is not None and executor == REPOSITORY_PYTEST:
            extended = now + max(CHECK_LEASE_SECONDS, timeout_seconds + 30)
            if extended > run.lease_until:
                run.lease_until = extended
        self._record_event(db, run.id, "runner_claimed", attempt_id=attempt_id, details={
            "attempt_number": previous_attempts + 1,
            "queue_ms": (max(0, time_ns() // 1_000_000 - run.created_at * 1000)
                         if previous_attempts == 0 else None),
            "lease_until": run.lease_until,
            "runner": runner_id,
        })
        user = db.get(User, run.username)
        grant = db.get(EnvironmentGrant, (run.username, run.environment_id))
        environment = db.get(Environment, run.environment_id) if user is not None and user.active and grant else None
        reason = "authorization_revoked"
        if environment is not None and not environment.active:
            environment = None
            reason = "environment_disabled"
        if environment is None:
            self._record_event(db, run.id, "runner_claim_rejected", attempt_id=attempt_id, details={
                "reason": reason,
            })
            return CheckClaim(run.id, lease, None, reason, attempt_id, batch_id, timeout_seconds)
        if check_binding_changed(db, run):
            self._record_event(db, run.id, "runner_claim_rejected", attempt_id=attempt_id, details={
                "reason": "binding_revision_conflict",
            })
            return CheckClaim(run.id, lease, None, "binding_revision_conflict", attempt_id, batch_id, timeout_seconds)
        if executor == ODOO_E2E_PYTEST:
            target = db.get(EnvironmentDatabase, environment.id)
            if target is None:
                self._record_event(db, run.id, "runner_claim_rejected", attempt_id=attempt_id, details={
                    "reason": "physical_database_not_registered",
                })
                return CheckClaim(run.id, lease, None, "physical_database_not_registered",
                                  attempt_id, batch_id, timeout_seconds)
            reference = f"E2E-{run.id}"
            acquired = db.scalar(self.insert(WriteSlot).values(
                physical_database=target.physical_database, run_id=run.id, reference=reference,
                token=lease, expires_at=now + WRITE_LEASE_SECONDS,
            ).on_conflict_do_nothing().returning(WriteSlot.run_id))
            if acquired is None:
                db.rollback()
                return None
            db.add(WriteAttempt(id=attempt_id, run_id=run.id,
                                token_digest=sha256(lease.encode()).hexdigest(), started=True))
            self._record_event(db, run.id, "physical_database_claimed", attempt_id=attempt_id, details={
                "physical_database": target.physical_database,
                "reference": reference,
                "lease_expires_at": now + WRITE_LEASE_SECONDS,
            })
            self._record_event(db, run.id, "write_package_started", attempt_id=attempt_id, details={
                "script_digest": self._repository_pytest_script(db, run.id).digest,
            })
        db.expunge(environment)
        return CheckClaim(run.id, lease, environment, attempt_id=attempt_id, batch_id=batch_id,
                          timeout_seconds=timeout_seconds)

    def complete_odoo_check(self, claim: CheckClaim, completion: Completion, rpc_calls=()):
        return self._complete_test(claim, ODOO_CHECK, completion, rpc_calls=rpc_calls)

    def repository_pytest_package(self, claim):
        with Session(self.engine) as db:
            script = self._repository_pytest_script(db, claim.run_id)
            return script.content.encode("utf-8"), script.digest

    def _e2e_pytest_context_in(self, db, run_id: str, environment_id: str):
        script = self._repository_pytest_script(db, run_id)
        cases = cases_schema.validate_python(script.cases)
        roles = {
            row.role: {
                "login": row.login,
                "password_ref": row.password_ref,
                "password_ciphertext": row.password_ciphertext,
                "company_id": row.company_id,
            }
            for row in db.scalars(select(EnvironmentRole).where(EnvironmentRole.environment_id == environment_id))
        }
        case_roles = {}
        case_data = {}
        for case in cases:
            rev = db.get(CaseRevision, (environment_id, case.id, case.revision))
            if rev is not None:
                if rev.content.get("role"):
                    case_roles[case.id] = rev.content["role"]
                case_data[case.id] = {**rev.content, "id": case.id, "revision": case.revision}
        slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
        reference = slot.reference if slot is not None else f"E2E-{run_id}"
        run_link = db.get(BatchRun, run_id)
        selected_user = None
        if run_link.odoo_user_uid is not None:
            selected_user = {"id": run_link.odoo_user_uid, "login": run_link.odoo_user_login}
        return script.content.encode("utf-8"), script.digest, cases, roles, case_roles, case_data, reference, selected_user

    def e2e_pytest_context(self, claim):
        with Session(self.engine) as db:
            return self._e2e_pytest_context_in(db, claim.run_id, claim.environment.id)

    @staticmethod
    def _repository_pytest_script(db, run_id):
        link = db.get(BatchRun, run_id)
        return db.get(Script, (link.script_id, link.revision))

    def complete_repository_pytest(self, claim, completion, log=None, *, tests=None, junit=None, receipt=None):
        with Session(self.engine) as db, db.begin():
            return self._complete_repository_pytest_in(db, claim, completion, log, tests=tests, junit=junit, receipt=receipt)

    def complete_odoo_e2e_pytest(self, claim, completion, log=None, *, tests=None, junit=None, receipt=None,
                                 rpc_calls=(), extra_artifacts=None):
        with Session(self.engine) as db, db.begin():
            return self._complete_pytest_in(
                db, claim, ODOO_E2E_PYTEST, completion, log, tests=tests, junit=junit, receipt=receipt,
                rpc_calls=rpc_calls, extra_artifacts=extra_artifacts,
            )

    def _complete_repository_pytest_in(self, db, claim, completion, log=None, *, tests=None, junit=None, receipt=None):
        return self._complete_pytest_in(
            db, claim, REPOSITORY_PYTEST, completion, log, tests=tests, junit=junit, receipt=receipt,
        )

    def _complete_pytest_in(self, db, claim, executor, completion, log=None, *, tests=None, junit=None,
                            receipt=None, rpc_calls=(), extra_artifacts=None):
        artifacts = {}
        if extra_artifacts:
            artifacts.update(extra_artifacts)
        if log is not None:
            artifacts["pytest.log"] = log
        if junit is not None:
            artifacts["pytest.junit.xml"] = junit
        if receipt is not None:
            artifacts["pytest.receipt.json"] = canonical(receipt).encode()
        return self._complete_test_in(db, claim, executor, completion, rpc_calls=rpc_calls,
                                      artifacts=artifacts, pytest_tests=tests)

    def _complete_test(self, claim, executor, completion, *, rpc_calls=(), artifacts=None, pytest_tests=None):
        with Session(self.engine) as db, db.begin():
            return self._complete_test_in(db, claim, executor, completion, rpc_calls=rpc_calls,
                                          artifacts=artifacts, pytest_tests=pytest_tests)

    def _complete_test_in(self, db, claim, executor, completion, *, rpc_calls=(), artifacts=None, pytest_tests=None):
        # Always lock the owning Batch before locking Run rows to prevent AB-BA deadlocks with _on_run_terminal_in.
        owning_batch_id = db.scalar(select(BatchRun.batch_id).where(BatchRun.run_id == claim.run_id))
        if owning_batch_id is not None:
            db.scalar(select(Batch.id).where(Batch.id == owning_batch_id).with_for_update())
        statuses = ("test_running", "test_cancelling") if executor in PYTEST_EXECUTORS else ("test_running",)
        run = db.scalars(update(Run).where(
            Run.id == claim.run_id, Run.status.in_(statuses),
            Run.lease_token == claim.lease, Run.lease_until > int(time()),
        ).values(status=Run.status)
            .returning(Run)).one_or_none()
        if run is None:
            return None
        link = db.get(BatchRun, run.id)
        script = db.get(Script, (link.script_id, link.revision))
        if script.executor != executor:
            raise BatchConflict("Run uses a different executor")
        if executor in PYTEST_EXECUTORS:
            if run.status == "test_cancelling":
                if not completion.cleanup_ok and db.scalar(select(WriteSlot.run_id).where(WriteSlot.run_id == run.id)):
                    run.status = "reconciling"
                    run.lease_token = run.lease_until = None
                    self._record_rpc_calls(db, run.id, claim.attempt_id, rpc_calls)
                    self._record_event(db, run.id, "reconciliation_requested", attempt_id=claim.attempt_id,
                                       details={"reference": f"E2E-{run.id}"})
                    batch = db.get(Batch, link.batch_id)
                    if batch is not None and batch.workflow_id is not None:
                        db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))
                    return run.public()
                completion = (Completion(outcome="cancelled", cleanup_ok=True, diagnostic="cancelled_by_user")
                              if completion.cleanup_ok else Completion(
                                  outcome="execution_error", diagnostic="pytest_cancellation_unconfirmed",
                              ))
                pytest_tests = None
            elif completion.outcome == "cancelled":
                raise BatchConflict("Pytest cancellation was not requested")
        if executor == ODOO_E2E_PYTEST:
            if not completion.cleanup_ok and db.scalar(select(WriteSlot.run_id).where(WriteSlot.run_id == run.id)):
                run.status = "reconciling"
                run.lease_token = run.lease_until = None
                self._record_rpc_calls(db, run.id, claim.attempt_id, rpc_calls)
                self._record_event(
                    db, run.id, "reconciliation_requested", attempt_id=claim.attempt_id,
                    details={"reference": f"E2E-{run.id}", "reason": completion.diagnostic or completion.outcome},
                )
                batch = db.get(Batch, link.batch_id)
                if batch is not None and batch.workflow_id is not None:
                    db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))
                return run.public()
            deleted = db.scalar(delete(WriteSlot).where(
                WriteSlot.run_id == run.id, WriteSlot.token == claim.lease,
            ).returning(WriteSlot.run_id))
            if deleted is not None:
                self._record_event(db, run.id, "physical_database_claim_released", attempt_id=claim.attempt_id)
        batch = db.get(Batch, link.batch_id)
        if (run.status == "test_running"
                and completion.outcome in ("execution_error", "timed_out")
                and batch is not None
                and batch.max_retries > 0
                and link.retry_count < batch.max_retries
                and db.scalar(select(WriteSlot.run_id).where(WriteSlot.run_id == run.id)) is None):
            link.retry_count += 1
            self._record_rpc_calls(db, run.id, claim.attempt_id, rpc_calls)
            self._record_event(db, run.id, "retry_scheduled", attempt_id=claim.attempt_id, details={
                "retry_number": link.retry_count,
                "max_retries": batch.max_retries,
                "outcome": completion.outcome,
                "diagnostic": completion.diagnostic,
            })
            run.status = "test_queued"
            run.lease_token = run.lease_until = None
            return self._public_run(run, script, link)
        run.status = "finished"
        run.lease_token = run.lease_until = None
        core_artifacts = {"pytest.log", "pytest.junit.xml", "pytest.receipt.json"}
        for name, content in (artifacts or {}).items():
            if name in core_artifacts:
                self.artifacts.publish_in_session(db, run.id, name, content)
            else:
                try:
                    with db.begin_nested():
                        self.artifacts.publish_in_session(db, run.id, name, content)
                except ValueError:
                    pass
        rpc = self._record_rpc_calls(db, run.id, claim.attempt_id, rpc_calls)
        return self._archive(db, run, link, script, completion, attempt_id=claim.attempt_id, rpc=rpc,
                             pytest_tests=pytest_tests)

    def _record_rpc_calls(self, db, run_id, attempt_id, rpc_calls):
        """Persist sanitized RPC timings in the lease-checked completion transaction."""
        summary = {"calls": 0, "errors": 0, "total_ms": 0, "max_ms": 0, "dropped": 0}
        for index, raw in enumerate(rpc_calls):
            if index >= MAX_RPC_EVENTS:
                summary["dropped"] += 1
                continue
            try:
                call = RpcCall.model_validate(raw)
            except ValueError:
                summary["dropped"] += 1
                continue
            details = call.model_dump(mode="json")
            self._record_event(db, run_id, "odoo_rpc_call", attempt_id=attempt_id, details=details)
            summary["calls"] += 1
            summary["errors"] += call.status == "error"
            summary["total_ms"] += call.duration_ms
            summary["max_ms"] = max(summary["max_ms"], call.duration_ms)
        return summary if summary["calls"] or summary["dropped"] else None

    def complete(self, run_id, completion: Completion, *, write_token=None, rpc_calls=()):
        digest = fingerprint(completion.model_dump(mode="json"))
        with Session(self.engine) as db, db.begin():
            link = db.get(BatchRun, run_id)
            if link is None:
                raise ValueError("Test run not found")
            script = db.get(Script, (link.script_id, link.revision))
            if script.executor != "manual":
                raise BatchConflict("This run requires completion by its Runner")
            if write_token is not None:
                self._reconciliation_slot(db, run_id, write_token)
            db.scalar(select(Batch.id).where(Batch.id == link.batch_id).with_for_update())
            run = db.scalars(update(Run).where(
                Run.id == run_id, Run.status == "awaiting_results",
            ).values(status="finished").returning(Run)).one_or_none()
            if run is None:
                db.refresh(link)
                if link.completion_digest != digest:
                    raise BatchConflict("Run already finalized with a different result")
                return db.get(Run, run_id).public()
            self._check_run_authorization(db, run)
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
            if slot is not None:
                if write_token is None:
                    raise BatchConflict("A write claim token is required to complete this run")
                attempt = db.scalar(select(WriteAttempt).where(
                    WriteAttempt.run_id == run_id,
                    WriteAttempt.token_digest == sha256(write_token.encode()).hexdigest(),
                    WriteAttempt.started.is_(True),
                ))
                if attempt is None:
                    raise BatchConflict("Write package must start before the run can be completed")
            else:
                attempt = None
            self._check_write_deadline(db, run_id)
            if write_token is not None:
                self._reconciliation_slot(db, run_id, write_token)
            attempt_id = attempt.id if attempt is not None else None
            rpc = self._record_rpc_calls(db, run_id, attempt_id, rpc_calls)
            return self._archive(db, run, link, script, completion, attempt_id=attempt_id, rpc=rpc)

    def write_script_context(self, run_id, token):
        with Session(self.engine) as db:
            environment, script = self._manual_context(db, run_id)
            slot = self._reconciliation_slot(db, run_id, token)
            self._check_write_deadline(db, run_id)
            return environment, script.digest, slot.reference, cases_schema.validate_python(script.cases)

    def begin_write_package(self, run_id, token):
        with Session(self.engine) as db, db.begin():
            if not self._lock_pending_write(db, run_id):
                raise BatchConflict("Run is not open for trusted execution")
            self._manual_context(db, run_id)
            self._reconciliation_slot(db, run_id, token)
            self._check_write_deadline(db, run_id)
            started = db.scalar(update(WriteAttempt).where(
                WriteAttempt.run_id == run_id,
                WriteAttempt.token_digest == sha256(token.encode()).hexdigest(),
                WriteAttempt.started.is_(False),
            ).values(started=True).returning(WriteAttempt.id))
            if started is None:
                raise BatchConflict("Write package already started or attempt not found")
            link = db.get(BatchRun, run_id)
            script = db.get(Script, (link.script_id, link.revision))
            self._record_event(db, run_id, "write_package_started", attempt_id=started, details={
                "script_digest": script.digest,
            })

    def evidence_context(self, run_id):
        with Session(self.engine) as db:
            environment, script = self._manual_context(db, run_id, allow_finished=True)
            return environment, cases_schema.validate_python(script.cases)

    def offline_script_digest(self, run_id):
        with Session(self.engine) as db:
            _, script = self._manual_context(db, run_id)
            return script.digest

    @staticmethod
    def _role_public(row: EnvironmentRole) -> dict[str, object]:
        if row.password_ciphertext:
            mode = "encrypted"
        elif row.password_ref == ENVIRONMENT_PASSWORD_REF:
            mode = "environment"
        else:
            mode = "env_var"
        return {
            "role": row.role,
            "login": row.login,
            "password_ref": row.password_ref,
            "has_password": bool(row.password_ciphertext),
            "credential_mode": mode,
            "company_id": row.company_id,
        }

    def register_role(self, environment_id, settings: RoleSettings):
        with Session(self.engine) as db, db.begin():
            env = db.get(Environment, environment_id)
            if env is None:
                raise ValueError("Environment not found")
            existing = db.get(EnvironmentRole, (environment_id, settings.role))
            if settings.use_environment_password:
                resolved_ref = ENVIRONMENT_PASSWORD_REF
                resolved_cipher = None
            elif settings.password:
                resolved_ref = ROLE_ENCRYPTED_PASSWORD_REF
                resolved_cipher = encrypt_environment_password(settings.password)
            elif settings.password_ref:
                resolved_ref = settings.password_ref
                resolved_cipher = None
            elif existing is not None:
                resolved_ref = existing.password_ref
                resolved_cipher = existing.password_ciphertext
            else:
                resolved_ref = ENVIRONMENT_PASSWORD_REF
                resolved_cipher = None

            values = {
                "role": settings.role,
                "login": settings.login,
                "password_ref": resolved_ref,
                "password_ciphertext": resolved_cipher,
                "company_id": settings.company_id,
            }
            statement = self.insert(EnvironmentRole).values(environment_id=environment_id, **values)
            db.execute(statement.on_conflict_do_update(
                index_elements=[EnvironmentRole.environment_id, EnvironmentRole.role],
                set_={key: value for key, value in values.items() if key != "role"},
            ))
            saved = db.get(EnvironmentRole, (environment_id, settings.role), populate_existing=True)
            return self._role_public(saved)

    def register_database(self, environment_id, physical_database):
        physical_database = physical_database.strip().lower()
        if not 1 <= len(physical_database) <= 120:
            raise ValueError("A physical database identifier of up to 120 characters is required")
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise ValueError("Environment not found")
            db.execute(self.insert(EnvironmentDatabase).values(
                environment_id=environment_id, physical_database=physical_database,
            ).on_conflict_do_nothing())
            if db.get(EnvironmentDatabase, environment_id).physical_database != physical_database:
                raise BatchConflict("Environment already identifies a different physical database")

    def delete_role(self, environment_id, role):
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                return None
            deleted = db.scalar(
                delete(EnvironmentRole)
                .where(EnvironmentRole.environment_id == environment_id, EnvironmentRole.role == role)
                .returning(EnvironmentRole.role)
            )
            return deleted is not None

    def list_environment_roles(self, username, environment_id, bound_environment=None):
        if bound_environment is not None and bound_environment != environment_id:
            return None
        with Session(self.engine) as db:
            grant = db.scalar(
                select(EnvironmentGrant.environment_id).join(User).where(
                    EnvironmentGrant.username == username,
                    EnvironmentGrant.environment_id == environment_id,
                    User.active.is_(True),
                )
            )
            if grant is None:
                return None
            rows = db.scalars(
                select(EnvironmentRole)
                .where(EnvironmentRole.environment_id == environment_id)
                .order_by(EnvironmentRole.role)
            ).all()
            return [
                {"role": row.role, "company_id": row.company_id}
                for row in rows
            ]

    def set_case_edit_grant(self, environment_id, username, test_case_edit: bool):
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None or db.get(User, username) is None:
                return None
            db.execute(
                self.insert(EnvironmentGrant)
                .values(username=username, environment_id=environment_id, test_case_edit=bool(test_case_edit))
                .on_conflict_do_update(
                    index_elements=[EnvironmentGrant.username, EnvironmentGrant.environment_id],
                    set_={"test_case_edit": bool(test_case_edit)},
                )
            )
            return {"username": username, "environment_id": environment_id, "test_case_edit": bool(test_case_edit)}

    def environment_queue(self, username: str, environment_id: str, bound: str | None = None):
        if bound is not None and bound != environment_id:
            return None
        with Session(self.engine) as db:
            authorized = db.scalar(
                select(EnvironmentGrant.environment_id).join(User).where(
                    EnvironmentGrant.username == username,
                    EnvironmentGrant.environment_id == environment_id,
                    User.active.is_(True),
                )
            )
            if authorized is None:
                return None
            queue = {
                "queued_checks": 0,
                "running_checks": 0,
                "queued_pytest": 0,
                "running_pytest": 0,
                "queued_e2e": 0,
                "running_e2e": 0,
            }
            for executor, status, count in db.execute(
                select(Script.executor, Run.status, func.count(Run.id))
                .join(BatchRun, BatchRun.run_id == Run.id)
                .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
                .where(
                    Run.environment_id == environment_id,
                    Script.executor.in_(QUEUED_EXECUTORS),
                    Run.status.in_(("test_staged", "test_queued", "test_running", "test_cancelling")),
                )
                .group_by(Script.executor, Run.status)
            ):
                suffix = "pytest" if executor == REPOSITORY_PYTEST else ("e2e" if executor == ODOO_E2E_PYTEST else "checks")
                prefix = "queued" if status in ("test_staged", "test_queued") else "running"
                queue[f"{prefix}_{suffix}"] += int(count)
            return {"environment_id": environment_id, "queue": queue}

    def environment_testbot_config(self, environment_id):
        with Session(self.engine) as db:
            env = db.get(Environment, environment_id)
            if env is None:
                return None
            db_row = db.get(EnvironmentDatabase, environment_id)
            roles = [
                self._role_public(row)
                for row in db.scalars(
                    select(EnvironmentRole)
                    .where(EnvironmentRole.environment_id == environment_id)
                    .order_by(EnvironmentRole.role)
                )
            ]
            members = [
                {
                    "username": row.username,
                    "test_case_edit": bool(row.test_case_edit),
                }
                for row in db.scalars(
                    select(EnvironmentGrant)
                    .where(EnvironmentGrant.environment_id == environment_id)
                    .order_by(EnvironmentGrant.username)
                )
            ]
            available_users = list(
                db.scalars(select(User.username).where(User.active.is_(True)).order_by(User.username))
            )
            return {
                "environment_id": environment_id,
                "default_database": env.database.strip().lower(),
                "default_login": env.login,
                "write_database": db_row.physical_database if db_row is not None else None,
                "roles": roles,
                "members": members,
                "available_users": available_users,
            }

    def bootstrap_environment_defaults(self, environment_id: str) -> dict | None:
        with Session(self.engine) as db, db.begin():
            env = db.get(Environment, environment_id)
            if env is None:
                return None
            if env.database and env.database.strip():
                db.execute(
                    self.insert(EnvironmentDatabase)
                    .values(
                        environment_id=environment_id,
                        physical_database=env.database.strip().lower()[:120],
                    )
                    .on_conflict_do_nothing(index_elements=[EnvironmentDatabase.environment_id])
                )
            if env.login:
                db.execute(
                    self.insert(EnvironmentRole)
                    .values(
                        environment_id=environment_id,
                        role="default",
                        login=env.login,
                        password_ref=ENVIRONMENT_PASSWORD_REF,
                        company_id=None,
                    )
                    .on_conflict_do_nothing(index_elements=[EnvironmentRole.environment_id, EnvironmentRole.role])
                )
            for grant in db.scalars(
                select(EnvironmentGrant).where(EnvironmentGrant.environment_id == environment_id)
            ):
                grant.test_case_edit = True
        return self.environment_testbot_config(environment_id)

    def claim_write(self, run_id, reference):
        if not 1 <= len(reference.strip()) <= 200 or reference != reference.strip():
            raise ValueError("A test record reference of up to 200 characters is required")
        with Session(self.engine) as db, db.begin():
            # Serialize against completion before reading and claiming the run.
            if not self._lock_pending_write(db, run_id):
                raise BatchConflict("Test run is not open for trusted execution")
            environment, _ = self._manual_context(db, run_id)
            target = db.get(EnvironmentDatabase, environment.id)
            if target is None:
                raise BatchConflict("Run environment has no registered physical database")
            token = token_hex(32)
            acquired = db.scalar(self.insert(WriteSlot).values(
                physical_database=target.physical_database, run_id=run_id, reference=reference, token=token,
                expires_at=int(time()) + WRITE_LEASE_SECONDS,
            ).on_conflict_do_nothing().returning(WriteSlot.run_id))
            if acquired is None:
                raise BatchConflict("Physical database already has a write claim")
            attempt = WriteAttempt(id=uuid4().hex, run_id=run_id,
                                   token_digest=sha256(token.encode()).hexdigest())
            db.add(attempt)
            self._record_event(db, run_id, "physical_database_claimed", attempt_id=attempt.id, details={
                "physical_database": target.physical_database,
                "reference": reference,
                "lease_expires_at": int(time()) + WRITE_LEASE_SECONDS,
            })
            return token

    def archive_attempt_evidence(self, run_id, token, completion: Completion):
        """Keep a trusted late submission with the attempt that collected it."""
        digest = sha256(token.encode()).hexdigest()
        with Session(self.engine) as db, db.begin():
            attempt = db.scalar(select(WriteAttempt).where(
                WriteAttempt.run_id == run_id, WriteAttempt.token_digest == digest,
            ))
            if attempt is None:
                raise BatchConflict("Write attempt not found")
            run = db.scalar(select(Run).where(Run.id == run_id).with_for_update())
            active = db.scalar(select(WriteSlot).where(
                WriteSlot.run_id == run_id, WriteSlot.token == token,
            ))
            if active and run.status == "awaiting_results" and active.expires_at > int(time()):
                raise BatchConflict("Write attempt is still active")
            link = db.get(BatchRun, run_id)
            script = db.get(Script, (link.script_id, link.revision))
            RunInput(
                environment_id=run.environment_id, run_id=run_id, script_revision=script.revision,
                cases=cases_schema.validate_python(script.cases), **completion.model_dump(),
            )
            content = canonical({
                "run_id": run_id, "attempt_id": attempt.id,
                "script_revision": script.revision, "submission": completion.model_dump(mode="json"),
            }).encode()
            artifact = self.artifacts.publish_in_session(db, run_id, f"attempt-{attempt.id}.json", content)
            recorded = db.scalar(select(TestRunEvent.id).where(
                TestRunEvent.run_id == run_id, TestRunEvent.attempt_id == attempt.id,
                TestRunEvent.kind == "late_attempt_evidence_archived",
            ).limit(1))
            if recorded is None:
                self._record_event(db, run_id, "late_attempt_evidence_archived", attempt_id=attempt.id, details={
                    "artifact_id": artifact["id"],
                    "artifact_sha256": artifact["sha256"],
                    "evidence_count": len(completion.evidence),
                })
            return artifact

    def heartbeat_write(self, run_id, token):
        with Session(self.engine) as db, db.begin():
            if not self._lock_pending_write(db, run_id):
                raise BatchConflict("Run is not open for trusted execution")
            self._manual_context(db, run_id)
            slot = self._reconciliation_slot(db, run_id, token)
            now = int(time())
            if slot.expires_at <= now:
                raise BatchConflict("Write claim expired and requires reconciliation")
            slot.expires_at = max(slot.expires_at, now + WRITE_LEASE_SECONDS)
            return slot.expires_at

    @staticmethod
    def _lock_pending_write(db, run_id):
        return db.scalar(update(Run).where(
            Run.id == run_id, Run.status == "awaiting_results",
        ).values(status=Run.status).returning(Run.id))

    @staticmethod
    def _check_write_deadline(db, run_id):
        deadline = db.scalar(select(WriteSlot.expires_at).where(WriteSlot.run_id == run_id))
        if deadline is not None and deadline <= int(time()):
            raise BatchConflict("Write claim expired and requires reconciliation")

    def expire_write_claims(self):
        now = int(time())
        with Session(self.engine) as db:
            candidates = db.scalars(select(WriteSlot.run_id).join(Run, Run.id == WriteSlot.run_id).where(
                WriteSlot.expires_at <= now,
                Run.status.in_(("awaiting_results", "test_running")),
            )).all()
        changed = 0
        for run_id in candidates:
            with Session(self.engine) as db, db.begin():
                run = db.scalars(update(Run).where(
                    Run.id == run_id,
                    Run.status.in_(("awaiting_results", "test_running")),
                ).values(status=Run.status).returning(Run)).one_or_none()
                if run is None:
                    continue
                physical_database = db.scalar(select(WriteSlot.physical_database).where(
                    WriteSlot.run_id == run_id,
                ))
                slot = (
                    db.scalar(
                        select(WriteSlot)
                        .where(WriteSlot.physical_database == physical_database, WriteSlot.run_id == run_id)
                        .with_for_update()
                    )
                    if physical_database else None
                )
                if slot is not None and slot.expires_at <= int(time()):
                    run.status = "reconciling"
                    run.lease_token = run.lease_until = None
                    attempt = db.scalar(select(WriteAttempt).where(
                        WriteAttempt.run_id == run_id,
                        WriteAttempt.token_digest == sha256(slot.token.encode()).hexdigest(),
                    ))
                    self._record_event(db, run_id, "write_claim_expired",
                                       attempt_id=attempt.id if attempt is not None else None,
                                       details={"lease_expires_at": slot.expires_at})
                    link = db.get(BatchRun, run_id)
                    batch = db.get(Batch, link.batch_id) if link is not None else None
                    if batch is not None and batch.workflow_id is not None:
                        db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))
                    changed += 1
        return changed

    def release_write(self, run_id, token):
        """Release the exact claim after the trusted operator reconciles the run."""
        with Session(self.engine) as db, db.begin():
            if db.scalar(update(Run).where(
                Run.id == run_id, Run.status != "reconciling",
            ).values(status=Run.status).returning(Run.id)) is None:
                raise BatchConflict("Write claim requires reconciliation")
            if db.get(Run, run_id).status == "awaiting_results":
                self._check_write_deadline(db, run_id)
            deleted = db.scalar(delete(WriteSlot).where(
                WriteSlot.run_id == run_id, WriteSlot.token == token,
            ).returning(WriteSlot.run_id))
            if deleted is None:
                raise BatchConflict("Write claim not found")
            attempt = db.scalar(select(WriteAttempt).where(
                WriteAttempt.run_id == run_id,
                WriteAttempt.token_digest == sha256(token.encode()).hexdigest(),
            ))
            self._record_event(db, run_id, "physical_database_claim_released",
                               attempt_id=attempt.id if attempt is not None else None)

    def run_trace_context(self, run_id, write_token=None):
        """Return (batch_id, parent_span_id) for W3C traceparent propagation on a run."""
        with Session(self.engine) as db:
            link = db.get(BatchRun, run_id)
            if link is None or len(link.batch_id) != 32:
                return None
            attempt_id = None
            if write_token is not None:
                attempt_id = db.scalar(select(WriteAttempt.id).where(
                    WriteAttempt.run_id == run_id,
                    WriteAttempt.token_digest == sha256(write_token.encode()).hexdigest(),
                ))
            parent = attempt_id or run_id
            return (link.batch_id, parent[:16]) if len(parent) >= 16 else None

    def mark_write_unknown(self, run_id, token, *, rpc_calls=()):
        with Session(self.engine) as db, db.begin():
            changed = db.scalar(update(Run).where(
                Run.id == run_id, Run.status.in_(("awaiting_results", "reconciling")),
            ).values(status="reconciling").returning(Run.id))
            if changed is None:
                raise BatchConflict("Run is not open for reconciliation")
            slot = self._reconciliation_slot(db, run_id, token)
            attempt = db.scalar(select(WriteAttempt).where(
                WriteAttempt.run_id == run_id,
                WriteAttempt.token_digest == sha256(token.encode()).hexdigest(),
            ))
            attempt_id = attempt.id if attempt is not None else None
            if rpc_calls:
                self._record_rpc_calls(db, run_id, attempt_id, rpc_calls)
            already = attempt_id is not None and db.scalar(select(TestRunEvent.id).where(
                TestRunEvent.run_id == run_id,
                TestRunEvent.attempt_id == attempt_id,
                TestRunEvent.kind == "reconciliation_requested",
            ).limit(1)) is not None
            if not already:
                self._record_event(db, run_id, "reconciliation_requested",
                                   attempt_id=attempt_id,
                                   details={"reference": slot.reference})
            link = db.get(BatchRun, run_id)
            batch = db.get(Batch, link.batch_id) if link is not None else None
            if batch is not None and batch.workflow_id is not None:
                db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))

    @staticmethod
    def _reconciliation_slot(db, run_id, token):
        slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id, WriteSlot.token == token))
        if slot is None:
            raise BatchConflict("Write claim not found")
        return slot

    def reconciliation_context(self, run_id, token):
        with Session(self.engine) as db:
            slot = self._reconciliation_slot(db, run_id, token)
            run = db.get(Run, run_id)
            if run.status != "reconciling":
                raise BatchConflict("Run is not awaiting reconciliation")
            link = db.get(BatchRun, run_id)
            script = db.get(Script, (link.script_id, link.revision))
            return db.get(Environment, run.environment_id), cases_schema.validate_python(script.cases), slot.reference

    def complete_reconciliation(self, run_id, token, completion, *, rpc_calls=()):
        if not completion.cleanup_ok:
            raise BatchConflict("Confirm cleanup before closing reconciliation")
        with Session(self.engine) as db, db.begin():
            owning_batch_id = db.scalar(select(BatchRun.batch_id).where(BatchRun.run_id == run_id))
            if owning_batch_id is not None:
                db.scalar(select(Batch.id).where(Batch.id == owning_batch_id).with_for_update())
            run = db.scalar(update(Run).where(
                Run.id == run_id, Run.status == "reconciling",
            ).values(status="finished").returning(Run))
            if run is None:
                raise BatchConflict("Run is not awaiting reconciliation")
            slot = self._reconciliation_slot(db, run_id, token)
            link = db.get(BatchRun, run_id)
            script = db.get(Script, (link.script_id, link.revision))
            attempt = db.scalar(select(WriteAttempt).where(
                WriteAttempt.run_id == run_id,
                WriteAttempt.token_digest == sha256(token.encode()).hexdigest(),
            ))
            attempt_id = attempt.id if attempt is not None else None
            db.delete(slot)
            self._record_event(db, run_id, "physical_database_claim_released", attempt_id=attempt_id)
            rpc = self._record_rpc_calls(db, run_id, attempt_id, rpc_calls)
            return self._archive(db, run, link, script, completion, attempt_id=attempt_id, rpc=rpc)

    def sweep_expired_leases(self, now: int | None = None) -> dict[str, int]:
        current = int(time()) if now is None else int(now)
        reconciling_marked = 0
        with Session(self.engine) as db, db.begin():
            expired_cancels = self._expire_pytest_cancellations_in(db, now=current)
            expired_slots = db.execute(
                select(WriteSlot.physical_database, Run.id)
                .join(Run, Run.id == WriteSlot.run_id)
                .where(
                    WriteSlot.expires_at <= current,
                    Run.status.in_(("test_cancelling", "awaiting_results", "test_running")),
                )
            ).all()
            for physical_database, run_id in expired_slots:
                locked_run = db.scalar(
                    select(Run)
                    .where(
                        Run.id == run_id,
                        Run.status.in_(("test_cancelling", "awaiting_results", "test_running")),
                    )
                    .with_for_update(),
                    execution_options={"populate_existing": True},
                )
                if locked_run is None:
                    continue
                fresh_slot = db.scalar(
                    select(WriteSlot)
                    .where(WriteSlot.physical_database == physical_database, WriteSlot.run_id == run_id)
                    .with_for_update(),
                    execution_options={"populate_existing": True},
                )
                if fresh_slot is None or fresh_slot.expires_at > current:
                    continue
                locked_run.status = "reconciling"
                locked_run.lease_token = locked_run.lease_until = None
                reconciling_marked += 1
                already = db.scalar(
                    select(TestRunEvent.id).where(
                        TestRunEvent.run_id == run_id,
                        TestRunEvent.kind == "reconciliation_requested",
                    ).limit(1)
                )
                if already is None:
                    attempt_id = db.scalar(select(WriteAttempt.id).where(
                        WriteAttempt.run_id == run_id,
                        WriteAttempt.token_digest == sha256(fresh_slot.token.encode()).hexdigest(),
                    ))
                    self._record_event(
                        db, run_id, "reconciliation_requested",
                        attempt_id=attempt_id,
                        details={"reference": fresh_slot.reference, "physical_database": fresh_slot.physical_database, "reason": "write_lease_expired"},
                    )
                link = db.get(BatchRun, run_id)
                batch = db.get(Batch, link.batch_id) if link is not None else None
                if batch is not None and batch.workflow_id is not None:
                    db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))
        return {
            "expired_cancellations": int(expired_cancels),
            "reconciling_marked": reconciling_marked,
        }

    def list_reconciliations(self, environment_id: str):
        with Session(self.engine) as db:
            if db.get(Environment, environment_id) is None:
                return None
            rows = db.execute(
                select(Run, BatchRun, WriteSlot)
                .join(BatchRun, BatchRun.run_id == Run.id)
                .outerjoin(WriteSlot, WriteSlot.run_id == Run.id)
                .where(Run.environment_id == environment_id, Run.status == "reconciling")
                .order_by(Run.created_at.desc(), Run.id)
            ).all()
            return [
                {
                    "run_id": run.id,
                    "batch_id": link.batch_id,
                    "environment_id": run.environment_id,
                    "script_id": link.script_id,
                    "revision": link.revision,
                    "username": run.username,
                    "created_at": run.created_at,
                    "physical_database": slot.physical_database if slot is not None else None,
                    "reference": slot.reference if slot is not None else None,
                    "lease_expires_at": slot.expires_at if slot is not None else None,
                }
                for run, link, slot in rows
            ]

    def admin_reconcile_run(self, run_id: str, completion: Completion):
        with Session(self.engine) as db:
            run = db.get(Run, run_id)
            if run is None or db.get(BatchRun, run_id) is None:
                return None
            if run.status != "reconciling":
                raise BatchConflict("Run is not awaiting reconciliation")
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
            if slot is None:
                raise BatchConflict("Write claim not found for reconciliation")
            token = slot.token
        return self.complete_reconciliation(run_id, token, completion)

    def operational_health(self, now: int | None = None) -> dict[str, int]:
        current = int(time()) if now is None else int(now)
        with Session(self.engine) as db:
            counts = dict(db.execute(
                select(Run.status, func.count(Run.id))
                .join(BatchRun, BatchRun.run_id == Run.id)
                .where(Run.status.in_(("test_staged", "test_queued", "test_running", "test_cancelling", "reconciling")))
                .group_by(Run.status)
            ).all())
            webhook_failures = int(db.scalar(
                select(func.count(TestWebhookDelivery.id)).where(
                    TestWebhookDelivery.status == "failed",
                    TestWebhookDelivery.created_at >= current - 86400,
                )
            ) or 0)
            return {
                "queued_runs": int(counts.get("test_queued", 0) + counts.get("test_staged", 0)),
                "running_runs": int(counts.get("test_running", 0) + counts.get("test_cancelling", 0)),
                "reconciling_runs": int(counts.get("reconciling", 0)),
                "webhook_failures_24h": webhook_failures,
            }

    def browser_target(self, run_id, role, *, write_token=None):
        with Session(self.engine) as db:
            environment, _ = self._manual_context(db, run_id)
            target = db.get(EnvironmentDatabase, environment.id)
            if target is not None or write_token is not None:
                slot = db.get(WriteSlot, target.physical_database) if target else None
                if (slot is None or slot.run_id != run_id or not write_token
                        or not compare_digest(slot.token.encode(), write_token.encode())):
                    raise BatchConflict("Current physical database write claim required")
                if slot.expires_at <= int(time()):
                    raise BatchConflict("Write claim expired and requires reconciliation")
            account = db.get(EnvironmentRole, (environment.id, role))
            if account is None:
                raise ValueError("Test role is not registered in the run environment")
            return environment, account

    def _manual_context(self, db, run_id, *, allow_finished=False):
        link = db.get(BatchRun, run_id)
        if link is None:
            raise ValueError("Test run not found")
        run = db.get(Run, run_id)
        script = db.get(Script, (link.script_id, link.revision))
        if script.executor != "manual" or (run.status != "awaiting_results"
                                           and not (allow_finished and run.status == "finished")):
            raise BatchConflict("Test run is not open for trusted execution")
        self._check_run_authorization(db, run)
        return db.get(Environment, run.environment_id), script

    @staticmethod
    def _check_run_authorization(db, run):
        user = db.get(User, run.username)
        if user is None or not user.active or not db.get(EnvironmentGrant, (run.username, run.environment_id)):
            raise BatchConflict("Run environment authorization revoked")

    def _on_run_terminal_in(self, db, batch_id: str):
        batch = db.scalar(select(Batch).where(Batch.id == batch_id).with_for_update())
        if batch is None:
            return
        rows = db.execute(
            select(Run, BatchRun, Script)
            .join(BatchRun, BatchRun.run_id == Run.id)
            .join(Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision))
            .where(BatchRun.batch_id == batch_id)
            .order_by(BatchRun.stage, Run.environment_id, Script.id, Script.revision)
            .with_for_update(of=Run)
        ).all()
        any_failed = any(
            r.status == "finished" and (r.result is None or r.result.get("result") != "passed")
            for r, _, _ in rows
        )
        if batch.fail_fast and any_failed:
            for r, br, s in rows:
                if r.status in ("test_staged", "test_queued"):
                    claimed = db.scalar(
                        update(Run)
                        .where(Run.id == r.id, Run.status.in_(("test_staged", "test_queued")))
                        .values(status="finished")
                        .returning(Run),
                        execution_options={"populate_existing": True},
                    )
                    if claimed is None:
                        continue
                    self._archive(
                        db, claimed, br, s,
                        Completion(outcome="not_executed", cleanup_ok=True, diagnostic="stage_blocked_by_fail_fast"),
                        advance_stages=False,
                    )
                elif r.status == "test_running" and s.executor in PYTEST_EXECUTORS:
                    attempt = self._attempt_id(r.lease_token) if r.lease_token else None
                    r.status = "test_cancelling"
                    self._record_event(db, r.id, "cancellation_requested", attempt_id=attempt,
                                       details={"requested_by": "fail_fast"})
        else:
            staged_stages = [br.stage for r, br, _ in rows if r.status == "test_staged"]
            if staged_stages:
                next_stage = min(staged_stages)
                earlier_done = all(r.status == "finished" for r, br, _ in rows if br.stage < next_stage)
                if earlier_done:
                    for r, br, s in rows:
                        if r.status == "test_staged" and br.stage == next_stage:
                            r.status = "test_queued" if s.executor in QUEUED_EXECUTORS else "awaiting_results"
                            self._record_event(db, r.id, "stage_released", details={
                                "stage": next_stage,
                                "status": r.status,
                            })
        if batch.workflow_id is not None and rows and all(r.status == "finished" for r, _, _ in rows):
            db.info.setdefault("notify_batches", set()).add((self.engine, batch.id))

    def _archive(self, db, run, link, script, completion, *, attempt_id=None, rpc=None, pytest_tests=None,
                 advance_stages: bool = True):
        outcome = RunInput(
            environment_id=run.environment_id, run_id=run.id, script_revision=script.revision,
            cases=cases_schema.validate_python(script.cases), reports_archived=True,
            **completion.model_dump(),
        )
        batch = evaluate_batch([outcome])
        html_report = self.artifacts.publish_in_session(
            db, run.id, "report.html", render_html(batch, pytest_tests=pytest_tests).encode(),
        )
        junit_report = self.artifacts.publish_in_session(
            db, run.id, "report.junit.xml", render_junit(batch).encode(),
        )
        link.completion_digest = fingerprint(completion.model_dump(mode="json"))
        run.result = batch.runs[0].model_dump(mode="json")
        if pytest_tests is not None:
            run.result = {**run.result, "pytest_tests": pytest_tests}
        extra = {"rpc": rpc} if rpc is not None else {}
        self._record_event(db, run.id, "run_finished", attempt_id=attempt_id, details={
            **extra,
            "result": run.result["result"],
            "cleanup_ok": completion.cleanup_ok,
            "evidence_count": len(completion.evidence),
            "case_count": len(run.result["cases"]),
            "completion_sha256": link.completion_digest,
            "reports": [
                {"artifact_id": html_report["id"], "name": html_report["name"],
                 "sha256": html_report["sha256"]},
                {"artifact_id": junit_report["id"], "name": junit_report["name"],
                 "sha256": junit_report["sha256"]},
            ],
        })
        if advance_stages:
            self._on_run_terminal_in(db, link.batch_id)
        return run.public()
