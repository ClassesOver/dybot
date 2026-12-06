"""Manage versioned Testbot repositories and trigger their saved workflows."""

import logging
from hashlib import sha256
from math import ceil
from pathlib import PurePosixPath
from secrets import compare_digest, token_urlsafe
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Integer, cast, func, select, update
from sqlalchemy.orm import Session

from dybot.runtime.store import Environment, EnvironmentGrant, Run, User
from dybot.testbot.batches import (
    Batch, BatchConflict, BatchRun, CaseReference, Completion, ODOO_CHECK, ODOO_E2E_PYTEST, PENDING_STATUSES,
    PYTEST_EXECUTORS, QUEUED_EXECUTORS, REPOSITORY_PYTEST, RepositoryScript, Script, Target, TestRepository,
    TestWorkflow, fingerprint,
)
from dybot.testbot.case_store import CaseRevision
from dybot.testbot.notifications import WebhookSettings
from dybot.testbot.reports import AssertionPlan, CasePlan, case_plan_for_revision


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepositorySettings(Input):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if isinstance(value, str) else value


class RepositoryCreate(RepositorySettings):
    environment_id: str | None = Field(default=None, min_length=1, max_length=80)
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")


class RepositoryUpdate(RepositorySettings):
    expected_revision: int = Field(strict=True, ge=1, lt=2147483647)
    active: bool = True


class RepositoryScriptSave(Input):
    path: str = Field(pattern=r"^[A-Za-z0-9_./-]{1,240}$")
    expected_revision: int = Field(strict=True, ge=0, lt=2147483647,
                                   description="0 for a new path, otherwise its current_revision.")
    content: str = Field(min_length=1, max_length=262144)
    cases: list[CaseReference] | None = Field(
        default=None, max_length=1000,
        description="Omit to keep existing case revisions. Provide a list to replace them, or [] for offline pytest (.py).",
    )

    @field_validator("path")
    @classmethod
    def validate_path(cls, value):
        if any(part in ("", ".", "..") for part in value.split("/")) or PurePosixPath(value).suffix not in (".py", ".json"):
            raise ValueError("Use a relative .py or .json script path")
        return value

    @field_validator("content")
    @classmethod
    def validate_content(cls, value):
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("Script content must be valid UTF-8") from exc
        if size > 262144 or "\x00" in value:
            raise ValueError("Script content must be UTF-8 text up to 256 KiB")
        return value


class ScriptArchive(Input):
    expected_revision: int = Field(strict=True, ge=1, lt=2147483647)


class ScriptRestore(ScriptArchive):
    revision: int = Field(strict=True, ge=1, le=2147483647)


class WorkflowDefinition(Input):
    name: str = Field(min_length=1, max_length=120)
    targets: list[Target] = Field(min_length=1, max_length=32)
    schedule_interval_seconds: int | None = Field(default=None, strict=True, ge=300, le=604800)
    fail_fast: bool = False
    timeout_seconds: int | None = Field(default=None, strict=True, ge=10, le=1800)
    max_retries: int = Field(default=0, strict=True, ge=0, le=2)
    webhook: WebhookSettings | None = None


class WorkflowCreate(WorkflowDefinition):
    request_id: str = Field(min_length=1, max_length=120)


class WorkflowUpdate(WorkflowDefinition):
    expected_revision: int = Field(strict=True, ge=1, lt=2147483647)


class WorkflowSyncTargets(Input):
    expected_revision: int = Field(strict=True, ge=1, lt=2147483647)


class Dispatch(Input):
    request_id: str = Field(min_length=1, max_length=120)
    ref: str | None = Field(default=None, min_length=1, max_length=240)
    commit_sha: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class TriggerDispatch(Dispatch):
    reason: str | None = Field(default=None, min_length=1, max_length=160)


class Rerun(Input):
    request_id: str = Field(min_length=1, max_length=120)
    scope: Literal["all", "unsuccessful"] = "all"


logger = logging.getLogger(__name__)


class Repositories:
    def __init__(self, batches):
        self.batches = batches
        self.engine = batches.engine

    @staticmethod
    def _grants(username, bound_environment):
        grants = select(EnvironmentGrant).join(User).where(
            EnvironmentGrant.username == username, User.active.is_(True),
        )
        if bound_environment is not None:
            grants = grants.where(EnvironmentGrant.environment_id == bound_environment)
        return grants

    def _repository(self, db, username, repository_id, bound, *, write=False, lock=False):
        grants = self._grants(username, bound).subquery()
        repo, edit = db.execute(select(TestRepository, grants.c.test_case_edit).join(
            grants, grants.c.environment_id == TestRepository.environment_id,
        ).where(TestRepository.id == repository_id)).one_or_none() or (None, False)
        if write and repo is not None and not edit:
            raise PermissionError("Test case editing permission required")
        if write and repo is not None:
            environment = db.get(Environment, repo.environment_id)
            if environment is None or not environment.active:
                return None
        if lock and repo is not None:
            repo = self._lock_repository(db, repository_id)
        return repo

    @staticmethod
    def _lock_repository(db, repository_id):
        # Serialize repository writes before reading or advancing revisions.
        return db.scalar(update(TestRepository).where(TestRepository.id == repository_id)
                         .values(revision=TestRepository.revision).returning(TestRepository),
                         execution_options={"populate_existing": True})

    @staticmethod
    def _require_active(repo):
        if not repo.active:
            raise BatchConflict("Test repository is archived")

    def ensure_default(self, username, environment_id, bound=None, *, include_permissions=False, require_write=False):
        with Session(self.engine) as db, db.begin():
            grant = db.scalar(self._grants(username, bound).join(
                Environment, Environment.id == EnvironmentGrant.environment_id,
            ).where(EnvironmentGrant.environment_id == environment_id, Environment.active.is_(True)))
            if grant is None:
                return None
            if require_write and not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            # Prefer canonical "default" active repo; otherwise reuse earliest active repo in this environment.
            repo = db.scalar(select(TestRepository).where(
                TestRepository.environment_id == environment_id,
                TestRepository.slug == "default",
                TestRepository.active.is_(True),
            ))
            if repo is None:
                repo = db.scalar(select(TestRepository).where(
                    TestRepository.environment_id == environment_id,
                    TestRepository.active.is_(True),
                ).order_by(TestRepository.slug))
            if repo is None:
                environment = db.get(Environment, environment_id)
                default_name = f"{environment.name} 测试仓库" if environment and environment.name else f"{environment_id} 测试仓库"
                repo = db.scalar(self.batches.insert(TestRepository).values(
                    id=uuid4().hex,
                    environment_id=environment_id,
                    slug="default",
                    name=default_name[:120],
                    revision=1,
                    active=True,
                ).on_conflict_do_nothing(index_elements=[TestRepository.environment_id, TestRepository.slug])
                    .returning(TestRepository))
                if repo is None:
                    repo = db.scalar(select(TestRepository).where(
                        TestRepository.environment_id == environment_id,
                        TestRepository.slug == "default",
                    ))
                    if repo is not None and not repo.active:
                        return None
            if repo is None:
                return None
            data = repo.public()
            return {**data, "can_edit": grant.test_case_edit} if include_permissions else data

    def list(self, username, bound=None, *, include_archived=False, include_permissions=False):
        with Session(self.engine) as db:
            grants = self._grants(username, bound).subquery()
            query = select(TestRepository).join(grants, grants.c.environment_id == TestRepository.environment_id)
            if not include_archived:
                query = query.where(TestRepository.active.is_(True))
            query = query.order_by(TestRepository.environment_id, TestRepository.slug)
            if include_permissions:
                return [{**repo.public(), "can_edit": can_edit}
                        for repo, can_edit in db.execute(query.add_columns(grants.c.test_case_edit))]
            return [repo.public() for repo in db.scalars(query)]

    def get(self, username, repository_id, bound=None):
        with Session(self.engine) as db:
            repo = self._repository(db, username, repository_id, bound)
            return repo.public() if repo else None

    def create(self, username, data, bound=None):
        environment_id = data.environment_id if data.environment_id is not None else bound
        if not environment_id:
            raise ValueError("Environment ID is required")
        with Session(self.engine) as db, db.begin():
            grant = db.scalar(self._grants(username, bound).join(
                Environment, Environment.id == EnvironmentGrant.environment_id,
            ).where(EnvironmentGrant.environment_id == environment_id, Environment.active.is_(True)))
            if grant is None:
                return None
            if not grant.test_case_edit:
                raise PermissionError("Test case editing permission required")
            values = {**data.model_dump(), "environment_id": environment_id}
            repo = db.scalar(self.batches.insert(TestRepository).values(
                id=uuid4().hex, **values, revision=1, active=True,
            ).on_conflict_do_nothing(index_elements=[TestRepository.environment_id, TestRepository.slug])
                .returning(TestRepository))
            if repo is None:
                repo = db.scalar(select(TestRepository).where(
                    TestRepository.environment_id == environment_id, TestRepository.slug == data.slug,
                ))
                if not repo.active or repo.name != data.name:
                    raise BatchConflict("Test repository slug already exists")
            return repo.public()

    def update(self, username, repository_id, data, bound=None):
        with Session(self.engine) as db, db.begin():
            repo = self._repository(db, username, repository_id, bound, write=True, lock=True)
            if repo is None:
                return None
            if repo.revision != data.expected_revision:
                raise BatchConflict(f"Repository is at revision {repo.revision}")
            repo.name, repo.active = data.name, data.active
            repo.revision += 1
            return repo.public()

    @staticmethod
    def _script_info(head, script, *, content=False):
        result = {"script_id": head.id, "path": head.path, "revision": int(script.revision[1:]),
                  "current_revision": head.current_revision,
                  "active": head.active, "script_revision": script.revision, "sha256": script.digest, "executor": script.executor,
                  "cases": script.cases}
        if content:
            result["content"] = script.content
        return result

    def scripts(self, username, repository_id, bound=None, *, include_archived=False):
        with Session(self.engine) as db:
            if self._repository(db, username, repository_id, bound) is None:
                return None
            heads = select(RepositoryScript).where(RepositoryScript.repository_id == repository_id)
            if not include_archived:
                heads = heads.where(RepositoryScript.active.is_(True))
            return [self._script_info(head, db.get(Script, (head.id, f"r{head.current_revision}")))
                    for head in db.scalars(heads.order_by(RepositoryScript.path))]

    def script(self, username, repository_id, path, revision=None, bound=None):
        with Session(self.engine) as db:
            if self._repository(db, username, repository_id, bound) is None:
                return None
            head = db.scalar(select(RepositoryScript).where(
                RepositoryScript.repository_id == repository_id, RepositoryScript.path == path,
            ))
            if head is None:
                return None
            script = db.get(Script, (head.id, f"r{revision if revision is not None else head.current_revision}"))
            return self._script_info(head, script, content=True) if script else None

    def script_history(self, username, repository_id, path, bound=None, *, before=None, limit=20):
        if not 1 <= limit <= 50 or (before is not None and not 1 <= before <= 2147483647):
            raise ValueError("Invalid script history pagination")
        with Session(self.engine) as db:
            repo = self._repository(db, username, repository_id, bound)
            if repo is None:
                return None
            head = db.scalar(select(RepositoryScript).where(
                RepositoryScript.repository_id == repository_id, RepositoryScript.path == path,
            ))
            if head is None:
                return None
            revision = cast(func.substr(Script.revision, 2), Integer)
            last = min(head.current_revision, before - 1) if before is not None else head.current_revision
            rows = db.execute(select(revision, Script.digest, Script.executor).where(
                Script.id == head.id, Script.content.is_not(None), revision <= last,
            ).order_by(revision.desc()).limit(limit + 1)).all()
            grant = db.get(EnvironmentGrant, (username, repo.environment_id))
            return {"path": path, "current_revision": head.current_revision, "active": head.active,
                    "can_restore": repo.active and bool(grant and grant.test_case_edit),
                    "revisions": [{"revision": number, "sha256": digest, "executor": executor}
                                  for number, digest, executor in rows[:limit]],
                    "next_before": rows[limit - 1][0] if len(rows) > limit else None}

    def save_script(self, username, repository_id, data, bound=None):
        with Session(self.engine) as db, db.begin():
            repo = self._repository(db, username, repository_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            head = db.scalar(select(RepositoryScript).where(
                RepositoryScript.repository_id == repository_id, RepositoryScript.path == data.path,
            ))
            current = head.current_revision if head is not None else 0
            if current != data.expected_revision:
                raise BatchConflict(f"Script is at revision {current}")
            cases = []
            if head is not None and data.cases is None:
                previous = db.get(Script, (head.id, f"r{current}"))
                if previous.executor != REPOSITORY_PYTEST:
                    cases = [CasePlan.model_validate(case) for case in previous.cases]
            for ref in sorted(data.cases or (), key=lambda item: item.case_id):
                item = db.get(CaseRevision, (repo.environment_id, ref.case_id, ref.revision))
                cases.append(case_plan_for_revision(item, ref.case_id, ref.revision))
            is_offline_pytest = data.path.endswith(".py") and not cases
            is_e2e_pytest = data.path.endswith(".py") and bool(cases)
            if not is_offline_pytest and not cases:
                raise ValueError("JSON scripts require at least one case revision")
            if head is None:
                head = RepositoryScript(id="repo-" + uuid4().hex, repository_id=repository_id, path=data.path,
                                        current_revision=0)
                db.add(head)
            executor = REPOSITORY_PYTEST if is_offline_pytest else (ODOO_E2E_PYTEST if is_e2e_pytest else "manual")
            return self._publish_script(db, repo, head, data.content, cases, executor)

    def _publish_script(self, db, repo, head, content, cases, executor):
        head.current_revision += 1
        head.active = True
        revision = f"r{head.current_revision}"
        if executor == REPOSITORY_PYTEST:
            cases = (CasePlan(id="pytest", revision=head.current_revision, assertions=(
                AssertionPlan(id="suite_passed", expected=True),
            )),)
        self.batches._save_script(db, head.id, revision, sha256(content.encode()).hexdigest(),
                                  tuple(cases), executor, repo.environment_id, content=content)
        return self._script_info(head, db.get(Script, (head.id, revision)))

    def restore_script(self, username, repository_id, path, data, bound=None):
        with Session(self.engine) as db, db.begin():
            repo = self._repository(db, username, repository_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            head = db.scalar(select(RepositoryScript).where(
                RepositoryScript.repository_id == repository_id, RepositoryScript.path == path,
            ))
            if head is None or data.revision > head.current_revision:
                return None
            if head.current_revision != data.expected_revision:
                raise BatchConflict(f"Script is at revision {head.current_revision}")
            previous = db.get(Script, (head.id, f"r{data.revision}"))
            if previous is None or previous.content is None:
                return None
            if sha256(previous.content.encode()).hexdigest() != previous.digest:
                raise BatchConflict("Stored script does not match the revision digest")
            cases = [CasePlan.model_validate(case) for case in previous.cases]
            return self._publish_script(db, repo, head, previous.content, cases, previous.executor)

    def archive_script(self, username, repository_id, path, data, bound=None):
        with Session(self.engine) as db, db.begin():
            repo = self._repository(db, username, repository_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            head = db.scalar(select(RepositoryScript).where(
                RepositoryScript.repository_id == repository_id, RepositoryScript.path == path,
            ))
            if head is None:
                return None
            if head.current_revision != data.expected_revision:
                raise BatchConflict(f"Script is at revision {head.current_revision}")
            head.active = False
            return self._script_info(head, db.get(Script, (head.id, f"r{head.current_revision}")))

    def workflows(self, username, repository_id, bound=None):
        with Session(self.engine) as db:
            if self._repository(db, username, repository_id, bound) is None:
                return None
            return [workflow.public() for workflow in db.scalars(select(TestWorkflow).where(
                TestWorkflow.repository_id == repository_id,
            ).order_by(TestWorkflow.created_at.desc(), TestWorkflow.id))]

    def create_workflow(self, username, repository_id, data, bound=None):
        with Session(self.engine) as db, db.begin():
            repo = self._repository(db, username, repository_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            targets = self._ordered_targets(data.targets)
            snapshot = [target.snapshot() for target in targets]
            interval = data.schedule_interval_seconds
            now = int(time())
            extra_opts = {
                **({"interval": interval} if interval is not None else {}),
                **({"fail_fast": True} if data.fail_fast else {}),
                **({"timeout_seconds": data.timeout_seconds} if data.timeout_seconds is not None else {}),
                **({"max_retries": data.max_retries} if data.max_retries else {}),
                **({"webhook": data.webhook.model_dump(exclude_none=True)} if data.webhook is not None else {}),
            }
            digest = fingerprint([repo.id, data.name, snapshot, extra_opts] if extra_opts
                                 else [repo.id, data.name, snapshot])
            workflow = db.scalar(self.batches.insert(TestWorkflow).values(
                id=uuid4().hex, repository_id=repo.id, username=username, request_id=data.request_id,
                name=data.name, targets=snapshot, created_at=now, creation_digest=digest,
                schedule_interval_seconds=interval, next_run_at=now + interval if interval is not None else None,
                fail_fast=bool(data.fail_fast), timeout_seconds=data.timeout_seconds, max_retries=data.max_retries,
                webhook_url=data.webhook.url if data.webhook else None,
                webhook_kind=data.webhook.kind if data.webhook else None,
                webhook_secret_ref=data.webhook.secret_ref if data.webhook else None,
            ).on_conflict_do_nothing(index_elements=[TestWorkflow.username, TestWorkflow.request_id])
                .returning(TestWorkflow))
            if workflow is None:
                workflow = db.scalar(select(TestWorkflow).where(
                    TestWorkflow.username == username, TestWorkflow.request_id == data.request_id,
                ))
                if self._creation_digest(workflow) != digest:
                    raise BatchConflict("Request ID already used for a different workflow")
            else:
                self._validate_workflow_targets(db, repo, targets, unattended=interval is not None)
            return workflow.public()

    @staticmethod
    def _creation_digest(workflow):
        return workflow.creation_digest or fingerprint([workflow.repository_id, workflow.name, workflow.targets])

    @staticmethod
    def _ordered_targets(targets):
        identities = {(item.environment_id, item.script_id, item.revision) for item in targets}
        if len(identities) != len(targets):
            raise ValueError("Duplicate workflow target")
        return sorted(targets, key=lambda item: (item.environment_id, item.script_id, item.revision))

    @staticmethod
    def _validate_workflow_targets(db, repo, targets, *, unattended=False):
        for target in targets:
            script = db.get(Script, (target.script_id, target.revision))
            head = db.get(RepositoryScript, target.script_id)
            if (target.environment_id != repo.environment_id or script is None
                    or script.environment_id not in (None, repo.environment_id)
                    or (head is not None and (head.repository_id != repo.id or not head.active))):
                raise ValueError("Workflow targets must be available in this test repository")
            if unattended and script.executor not in QUEUED_EXECUTORS:
                raise ValueError("Scheduled or token-triggered CI workflows require automated check or pytest scripts")

    def update_workflow(self, username, workflow_id, data, bound=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            if workflow.revision != data.expected_revision:
                raise BatchConflict(f"Workflow is at revision {workflow.revision}")
            targets = self._ordered_targets(data.targets)
            interval = data.schedule_interval_seconds
            self._validate_workflow_targets(
                db, repo, targets, unattended=bool(interval is not None or workflow.trigger_token_digest),
            )
            workflow.creation_digest = self._creation_digest(workflow)
            workflow.name = data.name
            workflow.targets = [target.snapshot() for target in targets]
            workflow.fail_fast = bool(data.fail_fast)
            workflow.timeout_seconds = data.timeout_seconds
            workflow.max_retries = data.max_retries
            if data.webhook is not None:
                url_changed = workflow.webhook_url != data.webhook.url
                workflow.webhook_url = data.webhook.url
                workflow.webhook_kind = data.webhook.kind
                if "secret_ref" in data.webhook.model_fields_set:
                    workflow.webhook_secret_ref = data.webhook.secret_ref
                elif url_changed:
                    workflow.webhook_secret_ref = None
            elif "webhook" in data.model_fields_set:
                workflow.webhook_url = None
                workflow.webhook_kind = None
                workflow.webhook_secret_ref = None
            if interval is None:
                workflow.schedule_interval_seconds = None
                workflow.next_run_at = None
            elif workflow.schedule_interval_seconds != interval or workflow.next_run_at is None:
                workflow.schedule_interval_seconds = interval
                workflow.next_run_at = int(time()) + interval
            workflow.revision += 1
            return workflow.public()

    def sync_targets(self, username, workflow_id, data: WorkflowSyncTargets, bound=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            if workflow.revision != data.expected_revision:
                raise BatchConflict(f"Workflow is at revision {workflow.revision}")
            upgraded = []
            next_targets = []
            for raw in workflow.targets:
                target = Target.model_validate(raw)
                head = db.get(RepositoryScript, target.script_id)
                if head is not None:
                    if head.repository_id != repo.id or not head.active:
                        raise BatchConflict(f"Target script {head.path} is archived")
                    latest = f"r{head.current_revision}"
                    if target.revision != latest:
                        upgraded.append({
                            "script_id": target.script_id,
                            "path": head.path,
                            "from_revision": target.revision,
                            "to_revision": latest,
                        })
                        target = target.model_copy(update={"revision": latest})
                next_targets.append(target)
            ordered = self._ordered_targets(next_targets)
            self._validate_workflow_targets(
                db, repo, ordered,
                unattended=bool(workflow.schedule_interval_seconds is not None or workflow.trigger_token_digest),
            )
            if upgraded:
                workflow.creation_digest = self._creation_digest(workflow)
                workflow.targets = [item.snapshot() for item in ordered]
                workflow.revision += 1
            return {**workflow.public(), "upgraded": upgraded}

    def rotate_trigger_token(self, username, workflow_id, bound=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, write=True, lock=True)
            if repo is None:
                return None
            self._require_active(repo)
            self._validate_workflow_targets(
                db, repo, [Target.model_validate(item) for item in workflow.targets], unattended=True,
            )
            token = "dyci_" + token_urlsafe(36)
            workflow.trigger_token_digest = sha256(token.encode()).hexdigest()
            return {"workflow_id": workflow.id, "token": token, "workflow": workflow.public()}

    def revoke_trigger_token(self, username, workflow_id, bound=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, write=True, lock=True)
            if repo is None:
                return None
            workflow.trigger_token_digest = None
            return workflow.public()

    def accept_trigger(self, workflow_id: str, token: str, data: TriggerDispatch):
        if not token.startswith("dyci_") or not 32 <= len(token) <= 256 or any(ch.isspace() for ch in token):
            raise PermissionError("Invalid workflow trigger token")
        token_digest = sha256(token.encode()).hexdigest()
        with Session(self.engine) as db, db.begin():
            workflow = db.get(TestWorkflow, workflow_id)
            if workflow is None or not workflow.trigger_token_digest:
                raise PermissionError("Invalid workflow trigger token")
            repo = self._lock_repository(db, workflow.repository_id)
            db.refresh(workflow)
            if (not workflow.trigger_token_digest
                    or not compare_digest(workflow.trigger_token_digest, token_digest)):
                raise PermissionError("Invalid workflow trigger token")
            if not repo.active or self._repository(db, workflow.username, repo.id, None, write=True) is None:
                raise PermissionError("Workflow trigger authorization unavailable")
            self._validate_workflow_targets(
                db, repo, [Target.model_validate(item) for item in workflow.targets], unattended=True,
            )
            key_digest = sha256(data.request_id.encode("utf-8")).hexdigest()[:32]
            internal_request_id = f"ci-trigger:{workflow.id}:{key_digest}"
            existing = db.scalar(select(Batch).where(
                Batch.username == workflow.username, Batch.request_id == internal_request_id,
            ))
            source = {"trigger": "token", **data.model_dump(exclude={"request_id"}, exclude_none=True)}
            if existing is not None and existing.workflow_source != source:
                raise BatchConflict("Trigger request ID already used with different source metadata")
            batch = self._dispatch(
                db, workflow.username, workflow, repo, internal_request_id, source, repo.environment_id,
            )
            if batch is None:
                raise BatchConflict("Workflow trigger targets are unavailable")
            return batch

    def dispatch_due_schedules(self, now: int | None = None) -> bool:
        current = int(time()) if now is None else int(now)
        with Session(self.engine) as db:
            due_ids = db.scalars(
                select(TestWorkflow.id).where(
                    TestWorkflow.schedule_interval_seconds.is_not(None),
                    TestWorkflow.next_run_at.is_not(None),
                    TestWorkflow.next_run_at <= current,
                ).order_by(TestWorkflow.next_run_at, TestWorkflow.id).limit(32)
            ).all()
        dispatched = False
        for workflow_id in due_ids:
            with Session(self.engine) as db, db.begin():
                workflow = db.get(TestWorkflow, workflow_id)
                if workflow is None:
                    continue
                repo = self._lock_repository(db, workflow.repository_id)
                db.refresh(workflow)
                interval = workflow.schedule_interval_seconds
                slot = workflow.next_run_at
                if interval is None or slot is None or slot > current:
                    continue
                steps = ((current - slot) // interval) + 1
                workflow.next_run_at = slot + steps * interval
                try:
                    authorized_repo = self._repository(db, workflow.username, repo.id, None, write=True) if repo.active else None
                except PermissionError:
                    authorized_repo = None
                if authorized_repo is None:
                    logger.warning("Skipping scheduled workflow %s: repository inactive or unauthorized", workflow.id)
                    continue
                in_flight = db.scalar(
                    select(Run.id)
                    .join(BatchRun, BatchRun.run_id == Run.id)
                    .join(Batch, Batch.id == BatchRun.batch_id)
                    .where(
                        Batch.workflow_id == workflow.id,
                        Run.status.in_((*PENDING_STATUSES, "reconciling")),
                    ).limit(1)
                )
                if in_flight is not None:
                    logger.info("Skipping scheduled workflow %s slot %s: previous run %s still in flight",
                                workflow.id, slot, in_flight)
                    continue
                try:
                    self._validate_workflow_targets(
                        db, repo, [Target.model_validate(item) for item in workflow.targets], unattended=True,
                    )
                except ValueError as exc:
                    logger.warning("Skipping scheduled workflow %s slot %s: target validation failed (%s)",
                                   workflow.id, slot, exc)
                    continue
                source = {"trigger": "schedule", "interval_seconds": interval, "scheduled_for": slot}
                request_id = f"ci-schedule:{workflow.id}:{slot}"
                try:
                    with db.begin_nested():
                        batch = self._dispatch(
                            db, workflow.username, workflow, repo, request_id, source, repo.environment_id,
                        )
                except (BatchConflict, ValueError, PermissionError) as exc:
                    logger.warning("Skipping scheduled workflow %s slot %s: dispatch failed (%s)",
                                   workflow.id, slot, exc)
                    continue
                if batch is not None:
                    workflow.last_scheduled_at = current
                    dispatched = True
        return dispatched

    def _workflow(self, db, username, workflow_id, bound, *, write=False, lock=False):
        workflow = db.get(TestWorkflow, workflow_id)
        if workflow is None:
            return None, None
        repo = self._repository(db, username, workflow.repository_id, bound, write=write, lock=lock)
        if lock and repo is not None:
            db.refresh(workflow)
        return workflow, repo

    def history(self, username, workflow_id, bound=None, *, limit=20):
        with Session(self.engine) as db:
            _, repo = self._workflow(db, username, workflow_id, bound)
            if repo is None:
                return None
        return self.batches.list_batches(username, bound, workflow_id=workflow_id, limit=limit)

    def analytics(self, username, workflow_id, bound=None, *, limit=30):
        if not 1 <= limit <= 50:
            raise ValueError("Analytics limit must be between 1 and 50")
        with Session(self.engine) as db:
            _, repo = self._workflow(db, username, workflow_id, bound)
            if repo is None:
                return None
        recent = self.batches.list_batches(username, bound, workflow_id=workflow_id, limit=limit)
        chronological = list(reversed(recent))
        durations = sorted(item["duration_ms"] for item in recent if item["duration_ms"] is not None)
        completed = [item for item in recent if item["conclusion"] in ("passed", "not_passed")]
        observations = {}

        def record(key, batch_id, status):
            per_batch = observations.setdefault(key, {})
            previous = per_batch.get(batch_id)
            per_batch[batch_id] = "failed" if "failed" in (previous, status) else "passed"

        for summary in chronological:
            batch = self.batches.get(username, summary["id"], bound)
            if batch is None:
                continue
            for run in batch["runs"]:
                result = run.get("result") or {}
                for case in result.get("cases", ()):
                    for assertion in case.get("assertions", ()):
                        status = assertion["status"]
                        if status in ("passed", "failed"):
                            key = (run["environment_id"], run["script_id"], "assertion", case["id"], assertion["id"])
                            record(key, summary["id"], status)
                for test in result.get("pytest_tests", ()):
                    status = "passed" if test["status"] == "passed" else (
                        "unverified" if test["status"] == "skipped" else "failed"
                    )
                    if status != "unverified":
                        key = (run["environment_id"], run["script_id"], "pytest", test["name"], "")
                        record(key, summary["id"], status)
        flaky = []
        for (environment_id, script_id, kind, name, detail), batch_statuses in observations.items():
            history = list(batch_statuses.items())
            flips = sum(left[1] != right[1] for left, right in zip(history, history[1:]))
            if flips < 2:
                continue
            flaky.append({
                "environment_id": environment_id,
                "script_id": script_id,
                "kind": kind,
                "case_id": name if kind == "assertion" else None,
                "assertion_id": detail if kind == "assertion" else None,
                "test_name": name if kind != "assertion" else None,
                "runs": len(history),
                "flips": flips,
                "failures": sum(status == "failed" for _, status in history),
            })
        flaky.sort(key=lambda item: (-item["flips"], -item["failures"], item["environment_id"],
                                     item["case_id"] or item["test_name"] or "", item["assertion_id"] or "",
                                     item["script_id"]))
        return {
            "workflow_id": workflow_id,
            "batch_count": len(recent),
            "completed_count": len(completed),
            "pass_rate": (sum(item["conclusion"] == "passed" for item in completed) / len(completed)
                          if completed else None),
            "average_duration_ms": (round(sum(durations) / len(durations)) if durations else None),
            "p95_duration_ms": (durations[max(0, ceil(len(durations) * 0.95) - 1)] if durations else None),
            "trend": [{"batch_id": item["id"], "conclusion": item["conclusion"],
                       "duration_ms": item["duration_ms"]} for item in chronological],
            "flaky_tests": flaky[:20],
        }

    def dispatch(self, username, workflow_id, data, bound=None, *, binding_id=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, lock=True)
            if repo is None:
                return None
            source = data.model_dump(exclude={"request_id"}, exclude_none=True)
            return self._dispatch(db, username, workflow, repo, data.request_id, source, bound, binding_id=binding_id)

    def _dispatch(self, db, username, workflow, repo, request_id, source, bound=None, *, binding_id=None):
        existing = db.scalar(select(Batch).where(Batch.username == username, Batch.request_id == request_id))
        if existing is not None:
            if (existing.workflow_id != workflow.id or existing.rerun_of is not None
                    or existing.workflow_source != source):
                raise BatchConflict("Request ID already used for a different workflow dispatch")
            targets = [
                self._saved_target(run, script, link)
                for run, script, link in self._batch_run_links(db, existing.id)
            ]
            fail_fast = bool(existing.fail_fast)
            timeout_seconds = existing.timeout_seconds
            max_retries = existing.max_retries or 0
        else:
            targets = [Target.model_validate(item) for item in workflow.targets]
            fail_fast = bool(workflow.fail_fast)
            timeout_seconds = workflow.timeout_seconds
            max_retries = workflow.max_retries or 0
        return self.batches._start(
            db, username, targets,
            request_id, bound, binding_id=binding_id,
            workflow_id=workflow.id, workflow_source=source,
            workflow_repository_active=repo.active, workflow_revision=workflow.revision,
            fail_fast=fail_fast, timeout_seconds=timeout_seconds, max_retries=max_retries,
        )

    @staticmethod
    def _saved_target(run, script, link):
        return Target(environment_id=run.environment_id, script_id=script.id,
                      revision=script.revision, stage=link.stage or 1,
                      odoo_user_uid=link.odoo_user_uid, odoo_user_login=link.odoo_user_login)

    @staticmethod
    def _batch_run_links(db, batch_id):
        return db.execute(select(Run, Script, BatchRun).join(BatchRun, BatchRun.run_id == Run.id).join(
            Script, (Script.id == BatchRun.script_id) & (Script.revision == BatchRun.revision),
        ).where(BatchRun.batch_id == batch_id)).all()

    def cancel(self, username, workflow_id, batch_id, bound=None):
        with Session(self.engine) as db, db.begin():
            _, repo = self._workflow(db, username, workflow_id, bound, lock=True)
            batch = db.get(Batch, batch_id, with_for_update=True)
            if repo is None or batch is None or batch.workflow_id != workflow_id:
                return None
            if batch.username != username:
                grant = db.get(EnvironmentGrant, (username, repo.environment_id))
                if grant is None or not grant.test_case_edit:
                    raise PermissionError("Only the submitter or a test editor can cancel a workflow run")
            runs = self._batch_run_links(db, batch_id)
            if not runs or any(script.executor not in PYTEST_EXECUTORS for _, script, _ in runs):
                raise BatchConflict("Only pytest workflow runs can be cancelled")
            archived_any = False
            for original, script, link in sorted(runs, key=lambda triple: triple[0].id):
                run = db.scalar(update(Run).where(Run.id == original.id, Run.status.in_(
                    ("test_staged", "test_queued", "test_running"),
                )).values(status=Run.status).returning(Run), execution_options={"populate_existing": True})
                if run is None:
                    continue
                attempt = self.batches._attempt_id(run.lease_token) if run.lease_token else None
                self.batches._record_event(db, run.id, "cancellation_requested", attempt_id=attempt,
                                           details={"requested_by": username})
                if attempt is None:
                    run.status = "finished"
                    self.batches._archive(db, run, link, script, Completion(
                        outcome="cancelled", cleanup_ok=True, diagnostic="cancelled_before_start",
                    ), advance_stages=False)
                    archived_any = True
                else:
                    run.status = "test_cancelling"
            if archived_any:
                self.batches._on_run_terminal_in(db, batch_id)
            db.flush()
            return self.batches._get(db, username, batch_id, bound)

    def rerun(self, username, workflow_id, batch_id, data, bound=None, *, binding_id=None):
        with Session(self.engine) as db, db.begin():
            workflow, repo = self._workflow(db, username, workflow_id, bound, lock=True)
            batch = db.get(Batch, batch_id)
            if repo is None or batch is None or batch.workflow_id != workflow_id:
                return None
            runs = self._batch_run_links(db, batch_id)
            if not runs or any(run.status != "finished" for run, _, _ in runs):
                raise BatchConflict("Finish or reconcile the original jobs before rerunning")
            if any(run.result is None or run.result.get("result") == "cleanup_failed" for run, _, _ in runs):
                raise BatchConflict("Resolve cleanup before rerunning")
            if data.scope == "unsuccessful":
                runs = [(run, script, link) for run, script, link in runs if run.result["result"] != "passed"]
                if not runs:
                    raise BatchConflict("The original batch has no unsuccessful jobs")
            bindings = {(run.binding_id, run.binding_revision) for run, script, _ in runs if script.executor == ODOO_CHECK}
            original_binding, original_revision = next(iter(bindings), (None, None))
            if bindings and binding_id is not None and binding_id != original_binding:
                raise BatchConflict("Rerun with the original check binding")
            targets = [self._saved_target(run, script, link) for run, script, link in runs]
            return self.batches._start(
                db, username, targets, data.request_id, repo.environment_id,
                binding_id=original_binding, expected_binding_revision=original_revision,
                workflow_id=workflow.id, rerun_of=batch.id, workflow_source=batch.workflow_source,
                workflow_repository_active=repo.active, workflow_revision=batch.workflow_revision or 1,
                rerun_scope=data.scope, fail_fast=bool(batch.fail_fast),
                timeout_seconds=batch.timeout_seconds, max_retries=batch.max_retries or 0,
            )
