"""Ingest metadata from registered remote log generations."""

import json
from hashlib import sha256
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ForeignKey, JSON, BigInteger, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.project_data.research_answers import DataScope, ResearchAnswers, ScopeMember
from dybot.project_data.research_definition import Key
from dybot.project_data.research_templates import keys
from dybot.runtime.store import Base, EnvironmentGrant, Run, User


class TraceSource(Base):
    __tablename__ = "trace_sources"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"))
    workspace: Mapped[str] = mapped_column(String(80))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    revision: Mapped[str] = mapped_column(String(80))
    run_id: Mapped[str | None] = mapped_column(ForeignKey("runs.id"))
    token_digest: Mapped[str] = mapped_column(String(64))
    cursor: Mapped[int] = mapped_column(BigInteger)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("trace_sources.id"))
    unavailable: Mapped[bool] = mapped_column(server_default="false")
    enabled: Mapped[bool] = mapped_column(server_default="true")


class TraceLine(Base):
    __tablename__ = "trace_lines"
    source_id: Mapped[str] = mapped_column(ForeignKey("trace_sources.id"), primary_key=True)
    offset: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    end: Mapped[int] = mapped_column(BigInteger)
    metadata_json: Mapped[dict | None] = mapped_column(JSON)
    trace_id: Mapped[str | None] = mapped_column(String(80), index=True)


class TraceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event: Key
    trace_id: Key
    call_id: Key | None = None
    span_id: Key | None = None
    tool: Key | None = None
    status: Key | None = None
    timestamp: str | None = Field(default=None, pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)$")
    duration_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    error_code: int | Key | None = None
    count: int | None = Field(default=None, ge=0)
    output: Any | None = None

    @field_validator("output")
    @classmethod
    def validate_output(cls, value: Any) -> Any:
        if value is None:
            return None
        from dybot.superpowers.engine.trace import check_trace_output_depth
        check_trace_output_depth(value)
        try:
            serialized = json.dumps(value, allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("Trace output must be valid JSON without NaN or Infinity") from exc
        if len(serialized.encode("utf-8")) > 256 * 1024:
            raise ValueError("Trace output exceeds maximum size of 256 KiB")
        return value


Offset = Annotated[int, Field(ge=0, le=2**63 - 1)]


class TraceUploadLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    offset: Offset
    end: Offset
    event: TraceMetadata | None


class TraceUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lines: list[TraceUploadLine] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def contiguous(self):
        cursor = self.lines[0].offset
        for line in self.lines:
            if line.offset != cursor or line.end <= cursor:
                raise ValueError("Trace batch must span consecutive byte intervals")
            cursor = line.end
        return self


class TraceGeneration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: str = Field(pattern=r"^[0-9a-f]{32}$")


class TraceAvailability(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unavailable: bool


class RemoteTrace:
    def __init__(self, engine):
        self.engine = engine

    def register(self, source_id, scope_id, workspace, username, revision, token, run_id=None):
        for value in (source_id, workspace, revision):
            keys.validate_python(value)
        if len(token) < 32:
            raise ValueError("Trace credential must contain at least 32 characters")
        with Session(self.engine) as db, db.begin():
            scope = ResearchAnswers._access(db, scope_id, username, None, active_environment=True)
            if scope is None or db.get(TraceSource, source_id) is not None:
                raise ValueError("Unknown scope membership or source already registered")
            if run_id is not None:
                run = db.get(Run, run_id)
                if run is None or (run.environment_id, run.username) != (scope.environment_id, username):
                    raise ValueError("Run does not match the source identity")
            db.add(TraceSource(id=source_id, scope_id=scope_id, workspace=workspace, username=username,
                               revision=revision, run_id=run_id, token_digest=sha256(token.encode()).hexdigest(), cursor=0))

    def revoke(self, source_id):
        if "\x00" in source_id:
            return False
        with Session(self.engine) as db, db.begin():
            source = db.scalar(update(TraceSource).where(TraceSource.id == source_id)
                               .values(enabled=False).returning(TraceSource.id))
            if source is None:
                return False
            # Generation registration takes the same parent row lock before inserting a child.
            db.execute(update(TraceSource).where(TraceSource.parent_id == source_id).values(enabled=False))
            return True

    def ingest(self, source_id, token, batch):
        if "\x00" in source_id:
            return None
        with Session(self.engine) as db, db.begin():
            source = db.scalar(update(TraceSource).where(
                TraceSource.id == source_id, TraceSource.token_digest == sha256(token.encode()).hexdigest(),
                TraceSource.enabled.is_(True),
            ).values(cursor=TraceSource.cursor).returning(TraceSource))
            if source is None or ResearchAnswers._access(db, source.scope_id, source.username, None, active_environment=True) is None:
                return None
            for line in batch.lines:
                data = line.event.model_dump(exclude_none=True) if line.event else None
                if line.offset < source.cursor:
                    existing = db.get(TraceLine, (source.id, line.offset))
                    if existing is None or existing.end != line.end or existing.metadata_json != data:
                        raise ValueError("Trace replay differs from the committed interval")
                    continue
                if line.offset != source.cursor:
                    raise ValueError("Trace batch starts beyond the committed cursor")
                db.add(TraceLine(source_id=source.id, offset=line.offset, end=line.end, metadata_json=data,
                                 trace_id=line.event.trace_id if line.event else None))
                source.cursor = line.end
            return {"cursor": source.cursor}

    def register_generation(self, parent_id, token, generation):
        if "\x00" in parent_id:
            return None
        with Session(self.engine) as db, db.begin():
            parent = db.scalar(update(TraceSource).where(
                TraceSource.id == parent_id, TraceSource.parent_id.is_(None),
                TraceSource.token_digest == sha256(token.encode()).hexdigest(),
                TraceSource.enabled.is_(True),
            ).values(cursor=TraceSource.cursor).returning(TraceSource))
            if parent is None or ResearchAnswers._access(db, parent.scope_id, parent.username, None, active_environment=True) is None:
                return None
            identifier = sha256(f"{parent_id}:{generation}".encode()).hexdigest()
            existing = db.get(TraceSource, identifier)
            if existing is None:
                from sqlalchemy import func
                child_count = db.scalar(
                    select(func.count()).select_from(TraceSource).where(TraceSource.parent_id == parent.id)
                ) or 0
                if child_count >= 1024:
                    raise ValueError("Maximum trace generations exceeded for this source")
                db.add(TraceSource(id=identifier, parent_id=parent.id, scope_id=parent.scope_id,
                                   workspace=parent.workspace, username=parent.username, revision=parent.revision,
                                   run_id=parent.run_id, token_digest=parent.token_digest, cursor=0))
            elif existing.parent_id != parent_id:
                raise ValueError("Trace generation ID conflicts with another source")
            return {"source_id": identifier}

    def set_unavailable(self, source_id, token, unavailable):
        if "\x00" in source_id:
            return None
        with Session(self.engine) as db, db.begin():
            source = db.scalar(update(TraceSource).where(
                TraceSource.id == source_id, TraceSource.parent_id.is_not(None),
                TraceSource.token_digest == sha256(token.encode()).hexdigest(),
                TraceSource.enabled.is_(True),
            ).values(unavailable=unavailable).returning(TraceSource))
            if source is None or ResearchAnswers._access(db, source.scope_id, source.username, None, active_environment=True) is None:
                db.rollback()
                return None
            return {"cursor": source.cursor, "unavailable": source.unavailable}

    def cursor(self, source_id, token):
        if "\x00" in source_id:
            return None
        with Session(self.engine) as db:
            source = db.scalar(select(TraceSource).where(
                TraceSource.id == source_id, TraceSource.token_digest == sha256(token.encode()).hexdigest(),
                TraceSource.enabled.is_(True),
            ))
            if source is None or ResearchAnswers._access(db, source.scope_id, source.username, None, active_environment=True) is None:
                return None
            return {"cursor": source.cursor}

    def read(self, username, source_id, trace_id, after, limit, *, environment_id=None):
        if not 0 <= after <= 2**63 - 1:
            raise ValueError("after must be between 0 and 9223372036854775807")
        if not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        if "\x00" in source_id or "\x00" in trace_id:
            return None
        with Session(self.engine) as db:
            source = db.get(TraceSource, source_id)
            if source is None:
                return None
            scope = ResearchAnswers._access(db, source.scope_id, username, environment_id)
            if scope is None:
                return None
            rows = db.scalars(select(TraceLine).where(
                TraceLine.source_id == source_id, TraceLine.offset >= after,
                TraceLine.trace_id == trace_id,
            ).order_by(TraceLine.offset).limit(limit + 1)).all()
            items = [{"offset": row.offset, **(row.metadata_json or {})} for row in rows[:limit]]
            return {"source_id": source_id, "workspace": source.workspace, "scope_id": scope.id,
                    "environment_id": scope.environment_id, "username": source.username, "revision": source.revision,
                    "run_id": source.run_id, "events": items, "has_more": len(rows) > limit,
                    "gap": {"after": source.cursor, "reason": "source_file_unavailable"} if source.unavailable else None,
                    "cursor": rows[min(len(rows), limit) - 1].end if rows else max(after, source.cursor)}

    def list_sources(self, username, *, scope_id=None, environment_id=None, limit=500):
        if (scope_id is not None and "\x00" in scope_id) or (environment_id is not None and "\x00" in environment_id):
            return []
        with Session(self.engine) as db:
            allowed_scopes = (
                select(DataScope.id)
                .join(ScopeMember, ScopeMember.scope_id == DataScope.id)
                .join(User, User.username == ScopeMember.username)
                .join(EnvironmentGrant, (EnvironmentGrant.username == User.username)
                      & (EnvironmentGrant.environment_id == DataScope.environment_id))
                .where(User.username == username, User.active.is_(True))
            )
            if environment_id is not None:
                allowed_scopes = allowed_scopes.where(DataScope.environment_id == environment_id)
            if scope_id is not None:
                allowed_scopes = allowed_scopes.where(DataScope.id == scope_id)
            statement = (
                select(TraceSource, DataScope.project, DataScope.environment_id)
                .join(DataScope, DataScope.id == TraceSource.scope_id)
                .where(TraceSource.scope_id.in_(allowed_scopes))
                .order_by(TraceSource.scope_id, TraceSource.id)
                .limit(max(1, min(limit, 2000)))
            )
            return [{
                "source_id": source.id,
                "parent_id": source.parent_id,
                "scope_id": source.scope_id,
                "project": project,
                "environment_id": env_id,
                "workspace": source.workspace,
                "username": source.username,
                "revision": source.revision,
                "run_id": source.run_id,
                "cursor": source.cursor,
                "unavailable": source.unavailable,
                "enabled": source.enabled,
            } for source, project, env_id in db.execute(statement)]
