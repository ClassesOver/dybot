import hashlib
import base64
import os
import secrets
import time
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error
from cryptography.fernet import Fernet
from sqlalchemy import ForeignKey, String, UniqueConstraint, and_, create_engine, delete, insert, literal, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.types import JSON

PASSWORDS = PasswordHasher()
UNKNOWN_PASSWORD = PASSWORDS.hash(secrets.token_urlsafe())
ENVIRONMENT_PASSWORD_REF = "DYBOT_E2E_ENV_PASSWORD"


def _environment_cipher():
    key = os.environ.get("DYBOT_ENCRYPTION_KEY")
    if not key:
        raise RuntimeError("DYBOT_ENCRYPTION_KEY must be configured to store environment passwords")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def encrypt_environment_password(password: str) -> str:
    return _environment_cipher().encrypt(password.encode()).decode()


def decrypt_environment_password(ciphertext: str) -> str:
    return _environment_cipher().decrypt(ciphertext.encode()).decode()


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    password_hash: Mapped[str]
    active: Mapped[bool] = mapped_column(default=True)
    environment_admin: Mapped[bool] = mapped_column(default=False, server_default="false")


class Credential(Base):
    __tablename__ = "credentials"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    kind: Mapped[str]
    expires_at: Mapped[int | None] = mapped_column(nullable=True)
    csrf_token: Mapped[str | None]
    environment_id: Mapped[str | None] = mapped_column(
        ForeignKey("environments.id", name="fk_credentials_environment_id")
    )


class Environment(Base):
    __tablename__ = "environments"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str]
    url: Mapped[str]
    database: Mapped[str]
    login: Mapped[str]
    password_ref: Mapped[str]
    password_ciphertext: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    active: Mapped[bool] = mapped_column(default=True, server_default="true")


class EnvironmentGrant(Base):
    __tablename__ = "environment_grants"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    approval_access: Mapped[str | None] = mapped_column(String(8))
    approval_publish: Mapped[bool] = mapped_column(default=False, server_default="false")
    test_case_edit: Mapped[bool] = mapped_column(default=False, server_default="false")
    research_template_activate: Mapped[bool] = mapped_column(default=False, server_default="false")


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (UniqueConstraint("username", "request_id"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), index=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(index=True)
    created_at: Mapped[int]
    lease_until: Mapped[int | None]
    lease_token: Mapped[str | None]
    result: Mapped[dict | None] = mapped_column(JSON)
    binding_id: Mapped[str | None] = mapped_column(ForeignKey("mcp_environment_bindings.id"))
    binding_revision: Mapped[int | None]
    tool_collection: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))

    def public(self):
        return {
            "id": self.id, "environment_id": self.environment_id,
            "username": self.username, "status": self.status, "result": self.result,
        }


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class RequestConflict(Exception):
    pass


def check_binding(db, binding_id, environment_id):
    from dybot.tools.catalog import Binding

    if binding_id is None:
        return None
    binding = db.get(Binding, binding_id)
    if (binding and binding.enabled and binding.service_id == "environment-check"
            and binding.environment_id == environment_id):
        return binding
    return None


def check_binding_changed(db, run):
    if run.binding_id is None:
        return False
    binding = check_binding(db, run.binding_id, run.environment_id)
    return binding is None or binding.revision != run.binding_revision


class Store:
    def __init__(self, url):
        self.engine = create_engine(url, pool_pre_ping=True)

    def add_user(self, username, password):
        if not isinstance(username, str) or not username or "\x00" in username:
            raise ValueError("Invalid username")
        with Session(self.engine) as db, db.begin():
            db.add(User(username=username, password_hash=PASSWORDS.hash(password)))

    def disable_user(self, username):
        if not isinstance(username, str) or "\x00" in username:
            return False
        with Session(self.engine) as db, db.begin():
            updated = db.execute(update(User).where(User.username == username).values(active=False))
            db.execute(delete(Credential).where(Credential.username == username))
            return bool(updated.rowcount)

    def set_environment_admin(self, username, enabled):
        with Session(self.engine) as db, db.begin():
            updated = db.execute(
                update(User).where(User.username == username).values(environment_admin=enabled)
            )
            return bool(updated.rowcount)

    def is_environment_admin(self, username) -> bool:
        with Session(self.engine) as db:
            user = db.get(User, username)
            return bool(user and user.active and user.environment_admin)

    def authenticate(self, username, password):
        if "\x00" in username or "\x00" in password:
            return False
        with Session(self.engine) as db:
            user = db.get(User, username)
            try:
                PASSWORDS.verify(user.password_hash if user else UNKNOWN_PASSWORD, password)
            except Argon2Error:
                return False
            return bool(user and user.active)

    def issue(self, username, kind, *, environment_id=None, lifetime=None):
        if (
            not isinstance(username, str) or "\x00" in username
            or not isinstance(kind, str) or "\x00" in kind
            or (environment_id is not None and (not isinstance(environment_id, str) or "\x00" in environment_id))
        ):
            raise ValueError("Invalid token issuance parameters")
        secret = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32) if kind == "web" else None
        if kind == "web":
            lifetime = 8 * 3600
        if lifetime is not None and lifetime <= 0:
            raise ValueError("Token lifetime must be positive")
        with Session(self.engine) as db, db.begin():
            token_digest = digest(secret)
            expires_at = int(time.time()) + lifetime if lifetime is not None else None
            if expires_at is not None and expires_at > 2147483647:
                raise ValueError("Token expiration exceeds supported 32-bit timestamp range")
            if environment_id is None:
                user = db.get(User, username)
                if user is None or not user.active:
                    raise PermissionError("User is inactive or not found")
                db.add(Credential(digest=token_digest, username=username, kind=kind,
                                  csrf_token=csrf, expires_at=expires_at))
            else:
                if kind != "mcp":
                    raise PermissionError("Environment not found")
                authorized = (
                    select(literal(token_digest), User.username, literal(kind), literal(expires_at), Environment.id)
                    .select_from(Environment).join(EnvironmentGrant).join(User)
                    .where(Environment.id == environment_id, Environment.active.is_(True),
                           User.username == username, User.active.is_(True))
                    .with_for_update(of=(Environment, EnvironmentGrant))
                )
                issued = db.scalar(insert(Credential).from_select(
                    ["digest", "username", "kind", "expires_at", "environment_id"], authorized,
                ).returning(Credential.digest))
                if issued is None:
                    raise PermissionError("Environment not found")
        return secret, csrf

    def identify(self, secret, kind):
        environment_allowed = select(EnvironmentGrant.environment_id).join(Environment).where(
            EnvironmentGrant.username == Credential.username,
            EnvironmentGrant.environment_id == Credential.environment_id,
            Environment.active.is_(True),
        ).exists()
        with Session(self.engine) as db:
            return db.scalar(
                select(Credential).join(User).where(
                    Credential.digest == digest(secret), Credential.kind == kind,
                    or_(Credential.expires_at.is_(None), Credential.expires_at > int(time.time())), User.active.is_(True),
                    or_(Credential.environment_id.is_(None), environment_allowed),
                )
            )

    def revoke(self, secret, kind, username):
        with Session(self.engine) as db, db.begin():
            credential = db.get(Credential, digest(secret))
            if credential and credential.kind == kind and credential.username == username:
                db.delete(credential)

    def list_environment_tokens(self, username, environment_id):
        if "\x00" in username or "\x00" in environment_id:
            return []
        with Session(self.engine) as db:
            rows = db.execute(select(Credential.digest, Credential.expires_at).where(
                Credential.username == username, Credential.kind == "mcp",
                Credential.environment_id == environment_id,
                or_(Credential.expires_at.is_(None), Credential.expires_at > int(time.time())),
            ).order_by(Credential.expires_at.desc().nulls_first(), Credential.digest))
            return [{"id": identifier, "expires_at": expires} for identifier, expires in rows]

    def revoke_environment_token(self, username, environment_id, identifier):
        if "\x00" in username or "\x00" in environment_id or "\x00" in identifier:
            return
        with Session(self.engine) as db, db.begin():
            db.execute(delete(Credential).where(
                Credential.digest == identifier, Credential.username == username, Credential.kind == "mcp",
                Credential.environment_id == environment_id,
            ))

    def add_environment(self, identifier, name, url, database, login, password_ref):
        with Session(self.engine) as db, db.begin():
            db.add(Environment(id=identifier, name=name, url=url, database=database,
                               login=login, password_ref=password_ref))

    def grant_environment(self, username, environment_id):
        if (
            not isinstance(username, str) or "\x00" in username
            or not isinstance(environment_id, str) or "\x00" in environment_id
        ):
            raise ValueError("Invalid username or environment_id")
        with Session(self.engine) as db, db.begin():
            db.add(EnvironmentGrant(username=username, environment_id=environment_id))

    def revoke_environment(self, username, environment_id):
        with Session(self.engine) as db, db.begin():
            # Token issuance locks this grant before inserting a credential.
            db.execute(delete(EnvironmentGrant).where(
                EnvironmentGrant.username == username, EnvironmentGrant.environment_id == environment_id,
            ))
            db.execute(delete(Credential).where(
                Credential.username == username, Credential.environment_id == environment_id,
                Credential.kind == "mcp",
            ))

    def environments(self, username):
        with Session(self.engine) as db:
            rows = db.execute(
                select(Environment.id, Environment.name)
                .join(EnvironmentGrant)
                .join(User, User.username == EnvironmentGrant.username)
                .where(EnvironmentGrant.username == username, User.active.is_(True), Environment.active.is_(True))
                .order_by(Environment.id)
            )
            return [{"id": identifier, "name": name} for identifier, name in rows]

    def start_check(self, username, environment_id, request_id, *, binding_id=None):
        if (
            "\x00" in username
            or "\x00" in environment_id
            or "\x00" in request_id
            or (binding_id is not None and "\x00" in binding_id)
        ):
            return None
        with Session(self.engine) as db, db.begin():
            user = db.get(User, username)
            if user is None or not user.active:
                return None
            query = select(Run).where(Run.username == username, Run.request_id == request_id)
            run = db.scalar(query)
            if run is not None:
                if (run.tool_collection is not None or run.environment_id != environment_id
                        or run.binding_id != binding_id):
                    raise RequestConflict
                environment = db.get(Environment, environment_id)
                if (environment is None or not environment.active
                        or not db.get(EnvironmentGrant, (username, environment_id))):
                    return None
                return run.public()
            environment = db.get(Environment, environment_id)
            if (environment is None or not environment.active
                    or not db.get(EnvironmentGrant, (username, environment_id))):
                return None
            binding = check_binding(db, binding_id, environment_id)
            if binding_id is not None and binding is None:
                return None
            try:
                with db.begin_nested():
                    run = Run(id=uuid4().hex, environment_id=environment_id,
                              username=username, request_id=request_id, status="queued",
                              created_at=int(time.time()), binding_id=binding_id,
                              binding_revision=binding.revision if binding else None)
                    db.add(run)
                    db.flush()
            except IntegrityError:
                run = db.scalars(query).one()
                if (run.tool_collection is not None or run.environment_id != environment_id
                        or run.binding_id != binding_id):
                    raise RequestConflict
            return run.public()

    def get_run(self, username, run_id):
        if "\x00" in username or "\x00" in run_id:
            return None
        with Session(self.engine) as db:
            run = db.scalar(
                select(Run)
                .join(EnvironmentGrant, Run.environment_id == EnvironmentGrant.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .where(Run.id == run_id, EnvironmentGrant.username == username,
                       User.active.is_(True), run_visible_to(username))
            )
            return run.public() if run else None

    def claim_check(self):
        now = int(time.time())
        lease = uuid4().hex
        eligible = Run.tool_collection.is_(None) & or_(
            Run.status == "queued", (Run.status == "running") & (Run.lease_until <= now),
        )
        with Session(self.engine) as db, db.begin():
            candidate = (
                select(Run.id).where(eligible).order_by(Run.created_at, Run.id)
                .limit(1).with_for_update(skip_locked=True).scalar_subquery()
            )
            run = db.scalars(
                update(Run).where(Run.id == candidate, eligible)
                .values(status="running", lease_token=lease, lease_until=now + 90).returning(Run)
            ).one_or_none()
            if run is None:
                return None
            user = db.get(User, run.username)
            grant = db.get(EnvironmentGrant, (run.username, run.environment_id))
            env = db.get(Environment, run.environment_id) if user is not None and user.active and grant else None
            if env is not None and not env.active:
                env = None
                issue = "environment_disabled"
            else:
                issue = None if env else "authorization_revoked"
            if env and check_binding_changed(db, run):
                env = None
                issue = "binding_revision_conflict"
            if env:
                db.expunge(env)
            return run.id, lease, env, issue

    def finish_check(self, run_id, lease, status, result):
        with Session(self.engine) as db, db.begin():
            db.execute(update(Run).where(
                Run.id == run_id, Run.status == "running", Run.lease_token == lease,
                Run.lease_until > int(time.time()), Run.tool_collection.is_(None),
            ).values(status=status, result=result, lease_token=None, lease_until=None))


def run_visible_to(username):
    from dybot.project_data.research_answers import DataScope, ScopeMember

    scope_id = Run.tool_collection["access_scope_id"].as_string()
    scope_access = select(DataScope.id).join(ScopeMember).where(
        DataScope.id == scope_id, DataScope.environment_id == Run.environment_id,
        ScopeMember.username == username,
    ).exists()
    account_access = select(User.username).join(EnvironmentGrant).where(
        User.username == username, User.active.is_(True), EnvironmentGrant.environment_id == Run.environment_id,
    ).correlate(Run).exists()
    return or_(Run.tool_collection.is_(None), and_(
        Run.username == username, account_access, or_(scope_id.is_(None), scope_access),
    ))
