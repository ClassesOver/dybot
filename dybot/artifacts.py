"""Private, immutable run artifacts stored with their metadata in the same transaction."""

import hashlib
from uuid import uuid4

from sqlalchemy import ForeignKey, LargeBinary, String, UniqueConstraint, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.runtime.store import Base, EnvironmentGrant, Run, User, run_visible_to

MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_ARTIFACT_TAIL_BYTES = 256 * 1024


class ArtifactConflict(ValueError):
    pass


class ArtifactIntegrityError(RuntimeError):
    pass


class Blob(Base):
    __tablename__ = "artifact_blobs"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary)


class Artifact(Base):
    __tablename__ = "run_artifacts"
    __table_args__ = (UniqueConstraint("run_id", "name"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"))
    sha256: Mapped[str] = mapped_column(ForeignKey("artifact_blobs.sha256"), index=True)
    name: Mapped[str] = mapped_column(String(240))
    size: Mapped[int]

    def public(self):
        return {
            "id": self.id, "run_id": self.run_id, "name": self.name,
            "sha256": self.sha256, "size": self.size, "uri": f"dybot://artifacts/{self.id}",
        }


class ArtifactService:
    def __init__(self, engine):
        self.engine = engine

    def publish(self, run_id: str, name: str, content: bytes) -> dict:
        with Session(self.engine) as db, db.begin():
            return self.publish_in_session(db, run_id, name, content)

    def publish_in_session(self, db: Session, run_id: str, name: str, content: bytes) -> dict:
        if (not name or name in (".", "..") or len(name.encode("utf-8")) > 240
                or any(char in "/\\" or not char.isprintable() for char in name)):
            raise ValueError("Artifact name must be a printable filename")
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ValueError("Run artifacts are limited to 8 MiB each")
        sha256 = hashlib.sha256(content).hexdigest()
        insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[self.engine.dialect.name]
        if db.get(Run, run_id) is None:
            raise ValueError("Run not found")
        db.execute(insert(Blob).values(sha256=sha256, content=content)
                   .on_conflict_do_nothing(index_elements=[Blob.sha256]))
        if db.get(Blob, sha256).content != content:
            raise ArtifactIntegrityError("Stored content does not match the artifact digest")
        db.execute(insert(Artifact).values(
            id=uuid4().hex, run_id=run_id, name=name, sha256=sha256, size=len(content),
        ).on_conflict_do_nothing(index_elements=[Artifact.run_id, Artifact.name]))
        item = db.scalars(select(Artifact).where(
            Artifact.run_id == run_id, Artifact.name == name,
        )).one()
        if item.sha256 != sha256:
            raise ArtifactConflict("A different artifact already uses this name in the run")
        return item.public()

    def list(self, username, run_id, environment_id=None):
        if "\x00" in run_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db:
            statement = (
                select(Run.id, Artifact)
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Run.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .outerjoin(Artifact, Artifact.run_id == Run.id)
                .where(Run.id == run_id, EnvironmentGrant.username == username,
                       User.active.is_(True), run_visible_to(username))
                .order_by(Artifact.name)
            )
            if environment_id is not None:
                statement = statement.where(Run.environment_id == environment_id)
            result = db.execute(statement).all()
            if not result:
                return None
            return [item.public() for _, item in result if item is not None]

    def read(self, username, artifact_id, environment_id=None):
        if "\x00" in artifact_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db:
            statement = (
                select(Artifact, Blob.content)
                .join(Run, Run.id == Artifact.run_id)
                .join(EnvironmentGrant, EnvironmentGrant.environment_id == Run.environment_id)
                .join(User, User.username == EnvironmentGrant.username)
                .join(Blob, Blob.sha256 == Artifact.sha256)
                .where(Artifact.id == artifact_id, EnvironmentGrant.username == username,
                       User.active.is_(True), run_visible_to(username))
            )
            if environment_id is not None:
                statement = statement.where(Run.environment_id == environment_id)
            row = db.execute(statement).one_or_none()
            if row is None:
                return None
            artifact, content = row
            if len(content) != artifact.size or hashlib.sha256(content).hexdigest() != artifact.sha256:
                raise ArtifactIntegrityError("Stored content does not match the artifact digest")
            return artifact.public(), content

    def read_tail(self, username, artifact_id, environment_id=None, *, limit=MAX_ARTIFACT_TAIL_BYTES):
        if not 1 <= limit <= MAX_ARTIFACT_TAIL_BYTES:
            raise ValueError("Artifact tail limit must be between 1 and 256 KiB")
        item = self.read(username, artifact_id, environment_id)
        if item is None:
            return None
        metadata, content = item
        if len(content) <= limit:
            return metadata, content
        tail = content[-limit:]
        offset = 0
        while offset < min(3, len(tail)) and 0x80 <= tail[offset] < 0xC0:
            offset += 1
        if offset:
            try:
                tail[offset:].decode("utf-8")
            except UnicodeDecodeError:
                pass
            else:
                tail = tail[offset:]
        return metadata, tail
