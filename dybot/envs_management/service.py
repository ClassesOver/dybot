"""Environment registry, access governance, and integration operations."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from cryptography.fernet import InvalidToken
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import DataScope, ScopeMember
from dybot.runtime.runner import CheckError, RPC_ERRORS, check_odoo, odoo_base_url
from dybot.runtime.store import (
    ENVIRONMENT_PASSWORD_REF, PASSWORDS, Credential, Environment, EnvironmentGrant, Run, User,
    decrypt_environment_password, encrypt_environment_password,
)
from dybot.testbot.batches import (
    PENDING_STATUSES, BatchRun, EnvironmentDatabase, EnvironmentRole,
)
from dybot.testbot.case_store import CaseRevision  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.testbot.replica_records import EnvironmentReplicaAgent  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.tools.catalog import Binding, Service
from dybot.artifacts import Artifact  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.project_data.project_memory import MemoryFile  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.project_data.research_templates import ResearchSelection  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.project_data.research_workbooks import WorkbookExport  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.superpowers.tracing import MCPTraceEvent  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.tracing.remote_trace import TraceSource  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.wkf.drafts import Workflow  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.workspace.backup import BackupEvent  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.workspace.restore import RestorePreview  # noqa: F401 — 注册环境级联删除所需的表。
from dybot.wkf.odoo import ReadContract, ReadSettings


class EnvironmentConflict(Exception):
    pass


class EnvironmentNotFound(Exception):
    pass


class EnvironmentValidationError(ValueError):
    pass


def _validate_environment_fields(data: dict) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for field in ("name", "url", "database", "login"):
        raw = data.get(field)
        if not isinstance(raw, str) or "\x00" in raw:
            raise EnvironmentValidationError(f"Invalid environment {field}")
        value = raw.strip()
        if not value:
            raise EnvironmentValidationError(f"Environment {field} must not be empty")
        cleaned[field] = value
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned["url"]):
        raise EnvironmentValidationError("Invalid environment URL")
    try:
        cleaned["url"] = odoo_base_url(cleaned["url"])
    except CheckError as exc:
        raise EnvironmentValidationError("Environment URL must be a valid HTTPS or private HTTP endpoint") from exc
    return cleaned


def _delete_environment_dependents(db: Session, table, values: dict, deleted: set) -> None:
    """Delete rows referencing this record, recursively, before deleting it."""
    identity = (table.fullname, tuple(values[column.name] for column in table.primary_key.columns))
    if identity in deleted:
        return
    deleted.add(identity)

    for child in table.metadata.tables.values():
        if not child.primary_key:
            continue
        for constraint in child.foreign_key_constraints:
            elements = list(constraint.elements)
            if not elements or any(element.column.table is not table for element in elements):
                continue
            condition = and_(*(
                child.c[element.parent.name] == values[element.column.name]
                for element in elements
            ))
            rows = db.execute(select(*child.primary_key.columns).where(condition)).all()
            for row in rows:
                child_values = dict((column.name, value) for column, value in zip(child.primary_key.columns, row))
                _delete_environment_dependents(db, child, child_values, deleted)
            if rows:
                row_conditions = [and_(*(
                    child.c[column] == value for column, value in row_values.items()
                )) for row_values in (
                    dict((column.name, value) for column, value in zip(child.primary_key.columns, row))
                    for row in rows
                )]
                for start in range(0, len(row_conditions), 200):
                    db.execute(delete(child).where(or_(*row_conditions[start:start + 200])))


def _is_check_run_clause():
    return Run.tool_collection.is_(None) & ~select(BatchRun.run_id).where(BatchRun.run_id == Run.id).exists()


def _probe_diagnostic(exc: Exception) -> str:
    if isinstance(exc, CheckError) and exc.args:
        return str(exc.args[0])
    return "connection_failed"


class EnvironmentManagement:
    def __init__(self, engine):
        self.engine = engine

    def list(self):
        with Session(self.engine) as db:
            rows = db.scalars(select(Environment).order_by(Environment.id))
            return [self.public(row) for row in rows]

    def overview(self, actor_username: str) -> list[dict]:
        now = int(time.time())
        with Session(self.engine) as db:
            envs = list(db.scalars(select(Environment).order_by(Environment.id)))
            if not envs:
                return []

            member_counts = dict(
                db.execute(
                    select(EnvironmentGrant.environment_id, func.count(EnvironmentGrant.username))
                    .join(User, User.username == EnvironmentGrant.username)
                    .where(User.active.is_(True))
                    .group_by(EnvironmentGrant.environment_id)
                ).all()
            )
            actor_grants = set(
                db.scalars(
                    select(EnvironmentGrant.environment_id).where(EnvironmentGrant.username == actor_username)
                )
            )
            token_counts = dict(
                db.execute(
                    select(Credential.environment_id, func.count(Credential.digest))
                    .where(
                        Credential.kind == "mcp",
                        Credential.environment_id.is_not(None),
                        or_(Credential.expires_at.is_(None), Credential.expires_at > now),
                    )
                    .group_by(Credential.environment_id)
                ).all()
            )
            check_bindings = {
                row.environment_id: {"id": row.id, "enabled": row.enabled, "revision": row.revision}
                for row in db.scalars(select(Binding).where(Binding.service_id == "environment-check"))
            }
            contract_counts = dict(
                db.execute(
                    select(ReadContract.environment_id, func.count(ReadContract.model_name))
                    .group_by(ReadContract.environment_id)
                ).all()
            )
            write_dbs = {
                row.environment_id: row.physical_database
                for row in db.scalars(select(EnvironmentDatabase))
            }
            role_counts = dict(
                db.execute(
                    select(EnvironmentRole.environment_id, func.count(EnvironmentRole.role))
                    .group_by(EnvironmentRole.environment_id)
                ).all()
            )
            reconciling_counts = dict(
                db.execute(
                    select(Run.environment_id, func.count(Run.id))
                    .where(Run.status == "reconciling")
                    .group_by(Run.environment_id)
                ).all()
            )

            latest_checks: dict[str, dict] = {}
            for run in db.scalars(
                select(Run).where(_is_check_run_clause()).order_by(Run.created_at.desc(), Run.id.desc())
            ):
                if run.environment_id not in latest_checks:
                    latest_checks[run.environment_id] = {
                        "id": run.id,
                        "status": run.status,
                        "created_at": run.created_at,
                        "username": run.username,
                        "result": run.result,
                    }

            result = []
            for env in envs:
                result.append({
                    **self.public(env),
                    "password_configured": bool(env.password_ciphertext),
                    "granted_to_me": env.id in actor_grants,
                    "member_count": int(member_counts.get(env.id, 0)),
                    "active_mcp_tokens": int(token_counts.get(env.id, 0)),
                    "mcp_check_binding": check_bindings.get(env.id),
                    "approval_model_count": int(contract_counts.get(env.id, 0)),
                    "testbot": {
                        "write_database": write_dbs.get(env.id),
                        "role_count": int(role_counts.get(env.id, 0)),
                        "reconciling_count": int(reconciling_counts.get(env.id, 0)),
                    },
                    "last_check": latest_checks.get(env.id),
                })
            return result

    def user_overview(self, username: str) -> list[dict]:
        now = int(time.time())
        with Session(self.engine) as db:
            rows = list(
                db.execute(
                    select(Environment, EnvironmentGrant)
                    .join(EnvironmentGrant, EnvironmentGrant.environment_id == Environment.id)
                    .join(User, User.username == EnvironmentGrant.username)
                    .where(
                        EnvironmentGrant.username == username,
                        Environment.active.is_(True),
                        User.active.is_(True),
                    )
                    .order_by(Environment.id)
                ).all()
            )
            if not rows:
                return []
            env_ids = [env.id for env, _ in rows]
            token_counts = dict(
                db.execute(
                    select(Credential.environment_id, func.count(Credential.digest))
                    .where(
                        Credential.username == username,
                        Credential.kind == "mcp",
                        Credential.environment_id.in_(env_ids),
                        or_(Credential.expires_at.is_(None), Credential.expires_at > now),
                    )
                    .group_by(Credential.environment_id)
                ).all()
            )
            check_bindings = {
                row.environment_id: {"id": row.id, "enabled": row.enabled}
                for row in db.scalars(
                    select(Binding).where(
                        Binding.service_id == "environment-check",
                        Binding.environment_id.in_(env_ids),
                    )
                )
            }
            latest_checks: dict[str, dict] = {}
            for run in db.scalars(
                select(Run)
                .where(
                    Run.username == username,
                    Run.environment_id.in_(env_ids),
                    _is_check_run_clause(),
                )
                .order_by(Run.created_at.desc(), Run.id.desc())
            ):
                if run.environment_id not in latest_checks:
                    latest_checks[run.environment_id] = {
                        "id": run.id,
                        "status": run.status,
                        "created_at": run.created_at,
                        "result": run.result,
                    }

            return [
                {
                    "id": env.id,
                    "name": env.name,
                    "url": env.url,
                    "database": env.database,
                    "permissions": {
                        "approval_access": grant.approval_access or "none",
                        "approval_publish": bool(grant.approval_publish),
                        "test_case_edit": bool(grant.test_case_edit),
                        "research_template_activate": bool(grant.research_template_activate),
                    },
                    "active_mcp_tokens": int(token_counts.get(env.id, 0)),
                    "mcp_check_binding": check_bindings.get(env.id),
                    "last_check": latest_checks.get(env.id),
                }
                for env, grant in rows
            ]

    def recent_checks(self, username: str, environment_id: str, limit: int = 5) -> list[dict] | None:
        with Session(self.engine) as db:
            allowed = db.scalar(
                select(EnvironmentGrant.environment_id)
                .join(Environment, Environment.id == EnvironmentGrant.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(
                    EnvironmentGrant.username == username,
                    EnvironmentGrant.environment_id == environment_id,
                    Environment.active.is_(True),
                    User.active.is_(True),
                )
            )
            if allowed is None:
                return None
            runs = db.scalars(
                select(Run)
                .where(
                    Run.username == username,
                    Run.environment_id == environment_id,
                    _is_check_run_clause(),
                )
                .order_by(Run.created_at.desc(), Run.id.desc())
                .limit(max(1, min(limit, 20)))
            )
            return [
                {
                    "id": run.id,
                    "environment_id": run.environment_id,
                    "username": run.username,
                    "status": run.status,
                    "created_at": run.created_at,
                    "result": run.result,
                }
                for run in runs
            ]

    def create(
        self,
        data: dict,
        *,
        actor_username: str | None = None,
        grant_self: bool = False,
        bind_mcp_check: bool = False,
        physical_database: str | None = None,
    ):
        cleaned = _validate_environment_fields(data)
        if not isinstance(data.get("password"), str) or not data["password"] or "\x00" in data["password"]:
            raise EnvironmentValidationError("Environment password must be valid text")
        core = {"id": data["id"], **cleaned}
        core["password_ref"] = ""
        core["password_ciphertext"] = encrypt_environment_password(data["password"])
        norm_phys_db = (
            physical_database.strip().lower()
            if physical_database and physical_database.strip()
            else cleaned["database"].lower()
        )
        if "\x00" in norm_phys_db or len(norm_phys_db) > 120:
            raise EnvironmentValidationError("Physical database identifier must be at most 120 characters")

        with Session(self.engine) as db, db.begin():
            try:
                with db.begin_nested():
                    environment = Environment(**core)
                    db.add(environment)
                    db.flush()
            except IntegrityError as exc:
                raise EnvironmentConflict("Environment ID already exists") from exc

            scope = DataScope(id=uuid4().hex, project=environment.id, environment_id=environment.id)
            db.add(scope)
            db.add(EnvironmentDatabase(environment_id=environment.id, physical_database=norm_phys_db))
            db.add(EnvironmentRole(
                environment_id=environment.id,
                role="default",
                login=environment.login,
                password_ref=ENVIRONMENT_PASSWORD_REF,
                company_id=None,
            ))

            if grant_self and actor_username and db.get(User, actor_username) is not None:
                existing_grant = db.get(EnvironmentGrant, (actor_username, environment.id))
                if existing_grant is None:
                    db.add(EnvironmentGrant(
                        username=actor_username,
                        environment_id=environment.id,
                        approval_access="edit",
                        approval_publish=True,
                        test_case_edit=True,
                        research_template_activate=True,
                    ))
                else:
                    existing_grant.approval_access = "edit"
                    existing_grant.approval_publish = True
                    existing_grant.test_case_edit = True
                    existing_grant.research_template_activate = True
                db.flush()
                db.add(ScopeMember(scope_id=scope.id, username=actor_username, can_write=True, can_restore=False))

            if bind_mcp_check and db.get(Service, "environment-check") is not None:
                candidate_id = f"check-{environment.id}"[:80]
                if db.get(Binding, candidate_id) is not None:
                    candidate_id = f"chk-{environment.id}-{int(time.time()) % 100000}"[:80]
                db.add(Binding(
                    id=candidate_id,
                    service_id="environment-check",
                    environment_id=environment.id,
                    revision=1,
                    enabled=True,
                ))

            return self.public(environment)

    def update(self, identifier, data):
        cleaned = _validate_environment_fields(data)
        password = data.get("password")
        if password is not None and (not isinstance(password, str) or "\x00" in password):
            raise EnvironmentValidationError("Environment password must be valid text")
        normalized = {**data, **cleaned}
        with Session(self.engine) as db, db.begin():
            environment = db.get(Environment, identifier, with_for_update=True)
            if environment is None:
                raise EnvironmentNotFound
            old_login = environment.login
            revoke_tokens = (not normalized["active"] or environment.url != normalized["url"]
                             or environment.database != normalized["database"])
            for key, value in normalized.items():
                if key == "password":
                    if value:
                        environment.password_ciphertext = encrypt_environment_password(value)
                        environment.password_ref = ""
                    continue
                setattr(environment, key, value)
            if environment.login != old_login:
                default_role = db.get(EnvironmentRole, (identifier, "default"))
                if (default_role is not None
                        and default_role.password_ref == ENVIRONMENT_PASSWORD_REF
                        and default_role.login == old_login):
                    default_role.login = environment.login
            if revoke_tokens:
                db.flush()
                db.execute(delete(Credential).where(
                    Credential.environment_id == identifier, Credential.kind == "mcp",
                ))
            return self.public(environment)

    def delete(self, identifier: str) -> None:
        active_statuses = (
            "queued",
            "running",
            *PENDING_STATUSES,
            "reconciling",
        )
        with Session(self.engine) as db, db.begin():
            environment = db.get(Environment, identifier, with_for_update=True)
            if environment is None:
                raise EnvironmentNotFound

            active_runs = int(
                db.scalar(
                    select(func.count(Run.id)).where(
                        Run.environment_id == identifier,
                        Run.status.in_(active_statuses),
                    )
                )
                or 0
            )
            if active_runs > 0:
                raise EnvironmentConflict(
                    f"环境存在 {active_runs} 条进行中或待核对的运行记录，无法删除；请先等待完成或停用环境。"
                )

            try:
                with db.begin_nested():
                    _delete_environment_dependents(
                        db, Environment.__table__, {"id": identifier}, set()
                    )
                    db.delete(environment)
                    db.flush()
            except IntegrityError as exc:
                raise EnvironmentConflict(
                    "Environment still has linked records that cannot be deleted"
                ) from exc

    def probe_connection(self, *, url: str, database: str, login: str, password: str) -> dict:
        password_configured = bool(password)
        try:
            odoo_base_url(url)
        except CheckError as exc:
            return {
                "ok": False,
                "code": _probe_diagnostic(exc),
                "uid": None,
                "password_configured": password_configured,
                "latency_ms": 0,
            }
        if not password_configured:
            return {
                "ok": False,
                "code": "missing_credentials",
                "uid": None,
                "password_configured": False,
                "latency_ms": 0,
            }
        target = SimpleNamespace(url=url, database=database, login=login, password=password)
        started = time.perf_counter()
        try:
            res = check_odoo(target)
        except (CheckError, *RPC_ERRORS) as exc:
            return {
                "ok": False,
                "code": _probe_diagnostic(exc),
                "uid": None,
                "password_configured": True,
                "latency_ms": int((time.perf_counter() - started) * 1000),
            }
        return {
            "ok": True,
            "code": "ok",
            "uid": res["uid"],
            "password_configured": True,
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }

    def probe_saved(self, environment_id: str) -> dict:
        with Session(self.engine) as db:
            env = db.get(Environment, environment_id)
            if env is None:
                raise EnvironmentNotFound
            url, database, login = env.url, env.database, env.login
            ciphertext = env.password_ciphertext
        if ciphertext:
            try:
                password = decrypt_environment_password(ciphertext)
            except (RuntimeError, InvalidToken):
                return {
                    "ok": False,
                    "code": "invalid_credentials",
                    "uid": None,
                    "password_configured": True,
                    "latency_ms": 0,
                }
        else:
            password = ""
        return self.probe_connection(url=url, database=database, login=login, password=password)

    def list_users(self) -> list[dict]:
        with Session(self.engine) as db:
            users = list(db.scalars(select(User).order_by(User.username)))
            grant_counts = dict(
                db.execute(
                    select(EnvironmentGrant.username, func.count(EnvironmentGrant.environment_id))
                    .join(Environment, Environment.id == EnvironmentGrant.environment_id)
                    .where(Environment.active.is_(True))
                    .group_by(EnvironmentGrant.username)
                ).all()
            )
            return [
                {
                    "username": user.username,
                    "active": bool(user.active),
                    "environment_admin": bool(user.environment_admin),
                    "environment_count": int(grant_counts.get(user.username, 0)),
                }
                for user in users
            ]

    def create_user(self, username: str, password: str, *, environment_admin: bool = False) -> dict:
        if len(password) < 12:
            raise EnvironmentValidationError("Password must be at least 12 characters")
        with Session(self.engine) as db, db.begin():
            try:
                with db.begin_nested():
                    user = User(
                        username=username,
                        password_hash=PASSWORDS.hash(password),
                        active=True,
                        environment_admin=bool(environment_admin),
                    )
                    db.add(user)
                    db.flush()
            except IntegrityError as exc:
                raise EnvironmentConflict("Username already exists") from exc
            return {
                "username": user.username,
                "active": bool(user.active),
                "environment_admin": bool(user.environment_admin),
                "environment_count": 0,
            }

    def update_user(
        self,
        actor_username: str,
        target_username: str,
        *,
        active: bool | None = None,
        environment_admin: bool | None = None,
        password: str | None = None,
    ) -> dict:
        if password is not None and len(password) < 12:
            raise EnvironmentValidationError("Password must be at least 12 characters")
        if actor_username == target_username:
            if active is False:
                raise EnvironmentValidationError("Cannot disable your own account")
            if environment_admin is False:
                raise EnvironmentValidationError("Cannot revoke your own environment administrator role")
        with Session(self.engine) as db, db.begin():
            user = db.get(User, target_username, with_for_update=True)
            if user is None:
                raise EnvironmentNotFound("User not found")
            if active is not None:
                user.active = bool(active)
                if not user.active:
                    db.execute(delete(Credential).where(Credential.username == target_username))
            if environment_admin is not None:
                user.environment_admin = bool(environment_admin)
            if password is not None:
                user.password_hash = PASSWORDS.hash(password)
                if actor_username != target_username:
                    db.execute(
                        delete(Credential).where(
                            Credential.username == target_username,
                            Credential.kind == "web",
                        )
                    )
            env_count = db.scalar(
                select(func.count(EnvironmentGrant.environment_id))
                .join(Environment, Environment.id == EnvironmentGrant.environment_id)
                .where(EnvironmentGrant.username == target_username, Environment.active.is_(True))
            )
            return {
                "username": user.username,
                "active": bool(user.active),
                "environment_admin": bool(user.environment_admin),
                "environment_count": int(env_count or 0),
            }

    def list_grants(self, environment_id: str) -> list[dict]:
        now = int(time.time())
        with Session(self.engine) as db:
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            rows = list(
                db.execute(
                    select(EnvironmentGrant, User)
                    .join(User, User.username == EnvironmentGrant.username)
                    .where(EnvironmentGrant.environment_id == environment_id)
                    .order_by(EnvironmentGrant.username)
                ).all()
            )
            token_counts = dict(
                db.execute(
                    select(Credential.username, func.count(Credential.digest))
                    .where(
                        Credential.environment_id == environment_id,
                        Credential.kind == "mcp",
                        or_(Credential.expires_at.is_(None), Credential.expires_at > now),
                    )
                    .group_by(Credential.username)
                ).all()
            )
            return [
                {
                    "username": grant.username,
                    "user_active": bool(user.active),
                    "environment_admin": bool(user.environment_admin),
                    "approval_access": grant.approval_access or "none",
                    "approval_publish": bool(grant.approval_publish),
                    "test_case_edit": bool(grant.test_case_edit),
                    "research_template_activate": bool(grant.research_template_activate),
                    "active_mcp_tokens": int(token_counts.get(grant.username, 0)),
                }
                for grant, user in rows
            ]

    @staticmethod
    def _apply_grant(
        db: Session,
        environment_id: str,
        username: str,
        *,
        approval_access: Literal["none", "read", "edit"],
        approval_publish: bool,
        test_case_edit: bool,
        research_template_activate: bool,
    ) -> EnvironmentGrant:
        user = db.get(User, username)
        if user is None:
            raise EnvironmentNotFound(f"User '{username}' not found")
        normalized_access = None if approval_access == "none" else approval_access
        normalized_publish = bool(approval_publish) and normalized_access in ("read", "edit")
        grant = db.get(EnvironmentGrant, (username, environment_id), with_for_update=True)
        if grant is None:
            grant = EnvironmentGrant(
                username=username,
                environment_id=environment_id,
                approval_access=normalized_access,
                approval_publish=normalized_publish,
                test_case_edit=bool(test_case_edit),
                research_template_activate=bool(research_template_activate),
            )
            db.add(grant)
        else:
            grant.approval_access = normalized_access
            grant.approval_publish = normalized_publish
            grant.test_case_edit = bool(test_case_edit)
            grant.research_template_activate = bool(research_template_activate)
        return grant

    def upsert_grant(
        self,
        environment_id: str,
        username: str,
        *,
        approval_access: Literal["none", "read", "edit"] = "none",
        approval_publish: bool = False,
        test_case_edit: bool = False,
        research_template_activate: bool = False,
    ) -> dict:
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            grant = self._apply_grant(
                db,
                environment_id,
                username,
                approval_access=approval_access,
                approval_publish=approval_publish,
                test_case_edit=test_case_edit,
                research_template_activate=research_template_activate,
            )
            user = db.get(User, username)
            return {
                "username": grant.username,
                "environment_id": environment_id,
                "user_active": bool(user.active),
                "environment_admin": bool(user.environment_admin),
                "approval_access": grant.approval_access or "none",
                "approval_publish": bool(grant.approval_publish),
                "test_case_edit": bool(grant.test_case_edit),
                "research_template_activate": bool(grant.research_template_activate),
            }

    def batch_upsert_grants(
        self,
        environment_id: str,
        usernames: list[str],
        *,
        approval_access: Literal["none", "read", "edit"] = "none",
        approval_publish: bool = False,
        test_case_edit: bool = False,
        research_template_activate: bool = False,
    ) -> list[dict]:
        unique_users = list(dict.fromkeys(u.strip() for u in usernames if u.strip()))
        if not unique_users:
            raise EnvironmentValidationError("At least one username is required")
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            results = []
            for username in unique_users:
                grant = self._apply_grant(
                    db,
                    environment_id,
                    username,
                    approval_access=approval_access,
                    approval_publish=approval_publish,
                    test_case_edit=test_case_edit,
                    research_template_activate=research_template_activate,
                )
                user = db.get(User, username)
                results.append({
                    "username": grant.username,
                    "environment_id": environment_id,
                    "user_active": bool(user.active),
                    "environment_admin": bool(user.environment_admin),
                    "approval_access": grant.approval_access or "none",
                    "approval_publish": bool(grant.approval_publish),
                    "test_case_edit": bool(grant.test_case_edit),
                    "research_template_activate": bool(grant.research_template_activate),
                })
            return results

    def revoke_grant(self, environment_id: str, username: str) -> bool:
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            deleted = db.execute(
                delete(EnvironmentGrant).where(
                    EnvironmentGrant.username == username,
                    EnvironmentGrant.environment_id == environment_id,
                )
            )
            db.execute(
                delete(Credential).where(
                    Credential.username == username,
                    Credential.environment_id == environment_id,
                    Credential.kind == "mcp",
                )
            )
            return bool(deleted.rowcount)

    def get_integrations(self, environment_id: str) -> dict:
        with Session(self.engine) as db:
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            binding = db.scalar(
                select(Binding).where(
                    Binding.service_id == "environment-check",
                    Binding.environment_id == environment_id,
                )
            )
            contracts = []
            for row in db.scalars(
                select(ReadContract)
                .where(ReadContract.environment_id == environment_id)
                .order_by(ReadContract.model_name)
            ):
                settings = ReadSettings.model_validate(row.settings)
                contracts.append({
                    "model_name": row.model_name,
                    "fields": dict(sorted(settings.fields.items())),
                    "field_types": dict(sorted(settings.field_types.items())),
                    "roles": dict(sorted(settings.roles.items())),
                    "publisher": settings.publisher.model_dump() if settings.publisher else None,
                })
            return {
                "environment_id": environment_id,
                "mcp_check_binding": (
                    {"id": binding.id, "enabled": binding.enabled, "revision": binding.revision}
                    if binding is not None
                    else None
                ),
                "approval_contracts": contracts,
            }

    def set_mcp_check_binding(
        self, environment_id: str, *, enabled: bool, binding_id: str | None = None
    ) -> dict | None:
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            binding = db.scalar(
                select(Binding)
                .where(
                    Binding.service_id == "environment-check",
                    Binding.environment_id == environment_id,
                )
                .with_for_update()
            )
            if binding is None:
                if not enabled:
                    return None
                if db.get(Service, "environment-check") is None:
                    raise EnvironmentValidationError("Builtin service 'environment-check' is not initialized")
                chosen_id = (binding_id.strip() if binding_id and binding_id.strip() else f"check-{environment_id}")[:80]
                try:
                    with db.begin_nested():
                        binding = Binding(
                            id=chosen_id,
                            service_id="environment-check",
                            environment_id=environment_id,
                            revision=1,
                            enabled=True,
                        )
                        db.add(binding)
                        db.flush()
                except IntegrityError as exc:
                    raise EnvironmentConflict(f"MCP binding ID '{chosen_id}' already exists") from exc
                return {"id": binding.id, "enabled": binding.enabled, "revision": binding.revision}

            if binding.enabled != bool(enabled):
                binding.enabled = bool(enabled)
                binding.revision += 1
            return {"id": binding.id, "enabled": binding.enabled, "revision": binding.revision}

    def upsert_approval_contract(
        self, environment_id: str, model_name: str, settings: ReadSettings
    ) -> dict:
        with Session(self.engine) as db, db.begin():
            env = db.get(Environment, environment_id)
            if env is None:
                raise EnvironmentNotFound
            if settings.publisher is not None and (
                settings.publisher.login == env.login or settings.publisher.password_ref == env.password_ref
            ):
                raise EnvironmentValidationError(
                    "Odoo publication requires a separate publisher account and password_ref from the read-only environment login"
                )
            db.merge(ReadContract(
                environment_id=environment_id,
                model_name=model_name,
                settings=settings.model_dump(),
            ))
            return {
                "environment_id": environment_id,
                "model_name": model_name,
                "fields": dict(sorted(settings.fields.items())),
                "field_types": dict(sorted(settings.field_types.items())),
                "roles": dict(sorted(settings.roles.items())),
                "publisher": settings.publisher.model_dump() if settings.publisher else None,
            }

    def delete_approval_contract(self, environment_id: str, model_name: str) -> bool:
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise EnvironmentNotFound
            deleted = db.execute(
                delete(ReadContract).where(
                    ReadContract.environment_id == environment_id,
                    ReadContract.model_name == model_name,
                )
            )
            return bool(deleted.rowcount)

    @staticmethod
    def public(environment):
        return {
            "id": environment.id,
            "name": environment.name,
            "url": environment.url,
            "database": environment.database,
            "login": environment.login,
            "password_configured": bool(environment.password_ciphertext),
            "active": environment.active,
        }
