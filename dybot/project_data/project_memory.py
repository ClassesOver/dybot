"""Version UTF-8 project memory under the shared project data scope."""

import re
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, ForeignKeyConstraint, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.project_data.research_answers import DataScope, ResearchAnswers, lock_data_scope
from dybot.runtime.store import Base
from dybot.testbot.batches import fingerprint
from dybot.workspace.backup import queue_backup


class MemoryFile(Base):
    __tablename__ = "project_memory_files"
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    filename: Mapped[str] = mapped_column(String(120), primary_key=True)
    latest: Mapped[int]


class MemoryRevision(Base):
    __tablename__ = "project_memory_revisions"
    __table_args__ = (
        ForeignKeyConstraint(["scope_id", "filename"], ["project_memory_files.scope_id", "project_memory_files.filename"]),
        UniqueConstraint("scope_id", "request_id"),
        UniqueConstraint("scope_id", "sequence"),
    )
    scope_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    filename: Mapped[str] = mapped_column(String(120), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    sequence: Mapped[int]
    parent_revision: Mapped[int | None]
    content: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    request_digest: Mapped[str] = mapped_column(String(64))
    restored_from: Mapped[int | None]

    def public(self):
        result = {name: getattr(self, name) for name in (
            "scope_id", "filename", "revision", "sequence", "parent_revision", "content", "sha256", "username", "request_id",
        )}
        if self.restored_from is not None:
            result["restored_from"] = self.restored_from
        return result


class MemoryChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=120)
    expected_revision: int = Field(strict=True, ge=0, lt=2147483647)
    expected_content: str | None = Field(max_length=262144)
    content: str = Field(max_length=262144)
    confirmed: bool = Field(strict=True)


class MemoryConflict(ValueError):
    pass


class ProjectMemory:
    def __init__(self, engine):
        self.engine = engine

    def register_file(self, scope_id, filename):
        if not isinstance(scope_id, str) or "\x00" in scope_id:
            raise ValueError("Unknown data scope")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,115}\.md", filename):
            raise ValueError("Expected a Markdown filename")
        stem = filename.partition(".")[0].upper()
        if stem in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(COM|LPT)[1-9]", stem):
            raise ValueError("Expected a portable Markdown filename")
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None:
                raise ValueError("Unknown data scope")
            names = db.scalars(select(MemoryFile.filename).where(MemoryFile.scope_id == scope_id)).all()
            if filename in names:
                return
            if any(name.casefold() == filename.casefold() for name in names):
                raise ValueError("Memory filename conflicts with a registered name")
            db.add(MemoryFile(scope_id=scope_id, filename=filename, latest=0))

    def read(self, username, scope_id, filename, revision=None, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in filename or (environment_id is not None and "\x00" in environment_id):
            return None
        if revision is not None and (type(revision) is not int or not 1 <= revision <= 2147483647):
            return None
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, environment_id) is None:
                return None
            file = db.get(MemoryFile, (scope_id, filename))
            if file is None:
                return None
            item = db.get(MemoryRevision, (scope_id, filename, revision if revision is not None else file.latest))
            return item.public() if item else None

    def list_files(self, username, scope_id, *, environment_id=None):
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, environment_id) is None:
                return None
            files = db.scalars(
                select(MemoryFile).where(MemoryFile.scope_id == scope_id).order_by(MemoryFile.filename)
            ).all()
            items = []
            for file in files:
                current = db.get(MemoryRevision, (scope_id, file.filename, file.latest)) if file.latest else None
                items.append({
                    "filename": file.filename,
                    "latest": file.latest,
                    "sha256": current.sha256 if current else None,
                    "username": current.username if current else None,
                })
            return items

    def changes(self, username, scope_id, after, limit, *, environment_id=None):
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db:
            if ResearchAnswers._access(db, scope_id, username, environment_id) is None:
                return None
            if after < 0 or after > 2147483647:
                return {"items": [], "cursor": after, "has_more": False}
            rows = db.scalars(select(MemoryRevision).where(
                MemoryRevision.scope_id == scope_id, MemoryRevision.sequence > after,
            ).order_by(MemoryRevision.sequence).limit(limit + 1)).all()
            items = [row.public() for row in rows[:limit]]
            return {"items": items, "cursor": items[-1]["sequence"] if items else after, "has_more": len(rows) > limit}

    def save(self, username, scope_id, filename, change: MemoryChange, *, environment_id=None):
        if not change.confirmed:
            raise ValueError("Memory writes require explicit confirmation")
        if (
            "\x00" in filename
            or "\x00" in change.request_id
            or (change.expected_content is not None and "\x00" in change.expected_content)
        ):
            raise ValueError("Memory fields must not contain NUL characters")
        content = change.content.encode("utf-8")
        if b"\x00" in content:
            raise ValueError("Memory content must be UTF-8 text without NUL characters")
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        digest = fingerprint({"filename": filename, "change": change.model_dump(mode="json")})
        with Session(self.engine) as db, db.begin():
            scope = ResearchAnswers._access(db, scope_id, username, environment_id, write=True, lock=True)
            if scope is None:
                return None
            prior = db.scalar(select(MemoryRevision).where(MemoryRevision.scope_id == scope_id,
                                                           MemoryRevision.request_id == change.request_id))
            if prior is not None:
                if prior.username != username or prior.request_digest != digest:
                    raise MemoryConflict("Request ID already belongs to a different memory operation")
                return prior.public()
            file = db.get(MemoryFile, (scope_id, filename))
            if file is None:
                raise ValueError("Memory filename is not registered in this scope")
            current = db.get(MemoryRevision, (scope_id, filename, file.latest)) if file.latest else None
            if file.latest != change.expected_revision or (current.content if current else None) != change.expected_content:
                raise MemoryConflict("Memory revision or content changed")
            last = db.scalar(select(MemoryRevision.sequence).where(MemoryRevision.scope_id == scope_id)
                             .order_by(MemoryRevision.sequence.desc()).limit(1))
            if last is not None and last >= 2147483647:
                raise MemoryConflict("Memory sequence limit reached")
            item = MemoryRevision(scope_id=scope_id, filename=filename, revision=file.latest + 1,
                                  sequence=(last or 0) + 1, parent_revision=file.latest or None, content=change.content,
                                  sha256=sha256(content).hexdigest(), username=username, request_id=change.request_id,
                                  request_digest=digest)
            file.latest = item.revision
            db.add(item)
            queue_backup(db, scope, "memory", item.public())
            return item.public()
