import hashlib
import secrets
import time
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import ForeignKey, String, UniqueConstraint, create_engine, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.types import JSON

PASSWORDS = PasswordHasher()
UNKNOWN_PASSWORD = PASSWORDS.hash(secrets.token_urlsafe())


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    password_hash: Mapped[str]
    active: Mapped[bool] = mapped_column(default=True)


class Credential(Base):
    __tablename__ = "credentials"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    kind: Mapped[str]
    expires_at: Mapped[int]
    csrf_token: Mapped[str | None]


class Environment(Base):
    __tablename__ = "environments"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str]
    url: Mapped[str]
    database: Mapped[str]
    login: Mapped[str]
    password_ref: Mapped[str]


class EnvironmentGrant(Base):
    __tablename__ = "environment_grants"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)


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

    def public(self):
        return {
            "id": self.id, "environment_id": self.environment_id,
            "username": self.username, "status": self.status, "result": self.result,
        }


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class RequestConflict(Exception):
    pass


class Store:
    def __init__(self, url):
        self.engine = create_engine(url, pool_pre_ping=True)

    def add_user(self, username, password):
        with Session(self.engine) as db, db.begin():
            db.add(User(username=username, password_hash=PASSWORDS.hash(password)))

    def disable_user(self, username):
        with Session(self.engine) as db, db.begin():
            updated = db.execute(update(User).where(User.username == username).values(active=False))
            db.execute(delete(Credential).where(Credential.username == username))
            return bool(updated.rowcount)

    def authenticate(self, username, password):
        with Session(self.engine) as db:
            user = db.get(User, username)
            try:
                PASSWORDS.verify(user.password_hash if user else UNKNOWN_PASSWORD, password)
            except VerifyMismatchError:
                return False
            return bool(user and user.active)

    def issue(self, username, kind):
        secret = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32) if kind == "web" else None
        lifetime = 8 * 3600 if kind == "web" else 30 * 86400
        with Session(self.engine) as db, db.begin():
            db.add(Credential(
                digest=digest(secret), username=username, kind=kind,
                csrf_token=csrf, expires_at=int(time.time()) + lifetime,
            ))
        return secret, csrf

    def identify(self, secret, kind):
        with Session(self.engine) as db:
            return db.scalar(
                select(Credential).join(User).where(
                    Credential.digest == digest(secret), Credential.kind == kind,
                    Credential.expires_at > int(time.time()), User.active.is_(True),
                )
            )

    def revoke(self, secret, kind, username):
        with Session(self.engine) as db, db.begin():
            credential = db.get(Credential, digest(secret))
            if credential and credential.kind == kind and credential.username == username:
                db.delete(credential)

    def add_environment(self, identifier, name, url, database, login, password_ref):
        with Session(self.engine) as db, db.begin():
            db.add(Environment(id=identifier, name=name, url=url, database=database,
                               login=login, password_ref=password_ref))

    def grant_environment(self, username, environment_id):
        with Session(self.engine) as db, db.begin():
            db.add(EnvironmentGrant(username=username, environment_id=environment_id))

    def environments(self, username):
        with Session(self.engine) as db:
            rows = db.execute(
                select(Environment.id, Environment.name).join(EnvironmentGrant)
                .where(EnvironmentGrant.username == username).order_by(Environment.id)
            )
            return [{"id": identifier, "name": name} for identifier, name in rows]

    def start_check(self, username, environment_id, request_id):
        with Session(self.engine) as db, db.begin():
            if not db.get(EnvironmentGrant, (username, environment_id)):
                return None
            query = select(Run).where(Run.username == username, Run.request_id == request_id)
            run = db.scalar(query)
            if run is None:
                try:
                    with db.begin_nested():
                        run = Run(id=uuid4().hex, environment_id=environment_id,
                                  username=username, request_id=request_id, status="queued",
                                  created_at=int(time.time()))
                        db.add(run)
                        db.flush()
                except IntegrityError:
                    run = db.scalars(query).one()
            if run.environment_id != environment_id:
                raise RequestConflict
            return run.public()

    def get_run(self, username, run_id):
        with Session(self.engine) as db:
            run = db.scalar(
                select(Run).join(EnvironmentGrant, Run.environment_id == EnvironmentGrant.environment_id)
                .where(Run.id == run_id, EnvironmentGrant.username == username)
            )
            return run.public() if run else None

    def claim_check(self):
        now = int(time.time())
        lease = uuid4().hex
        eligible = or_(Run.status == "queued", (Run.status == "running") & (Run.lease_until <= now))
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
            env = db.get(Environment, run.environment_id) if user.active and grant else None
            if env:
                db.expunge(env)
            return run.id, lease, env

    def finish_check(self, run_id, lease, status, result):
        with Session(self.engine) as db, db.begin():
            db.execute(update(Run).where(
                Run.id == run_id, Run.status == "running", Run.lease_token == lease,
            ).values(status=status, result=result, lease_token=None, lease_until=None))
