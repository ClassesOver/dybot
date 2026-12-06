"""Persist Superpowers and HTTP MCP call traces in dybot."""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from time import time

from sqlalchemy import BigInteger, ForeignKey, Index, Integer, JSON, String, and_, case, delete, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column
from uuid import uuid4

from dybot.project_data.research_answers import DataScope, ResearchAnswers, ScopeMember
from dybot.runtime.store import Base, Environment, EnvironmentGrant, User


_trace_owner = ContextVar("superpowers_trace_owner", default=None)
class MCPTraceEvent(Base):
    __tablename__ = "mcp_trace_events"
    __table_args__ = (
        Index("ix_mcp_trace_owner_trace", "username", "trace_id", "created_at_ms"),
        Index("ix_mcp_trace_scope_created", "scope_id", "created_at_ms"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True,
                                    autoincrement=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), index=True)
    environment_id: Mapped[str | None] = mapped_column(ForeignKey("environments.id"), nullable=True)
    scope_id: Mapped[str | None] = mapped_column(ForeignKey("plugin_data_scopes.id"), nullable=True)
    trace_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    event: Mapped[dict] = mapped_column(JSON)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, default=lambda: int(time() * 1000), index=True)


class MCPTrace:
    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def workspace_id(workspace):
        from pathlib import Path

        return sha256(str(Path(workspace).resolve()).encode()).hexdigest()[:16]

    @contextmanager
    def call_context(self, username, environment_id, scope_id):
        token = _trace_owner.set((username, environment_id, scope_id))
        try:
            yield
        finally:
            _trace_owner.reset(token)

    def append(self, username, environment_id, scope_id, trace_id, event):
        from dybot.superpowers.engine.trace import redact, sanitize_trace_event
        if trace_id is not None:
            trace_id = trace_id[:128] if isinstance(trace_id, str) and trace_id and "\x00" not in trace_id else None

        safe = sanitize_trace_event(event)
        for field in ("memory_content", "research_content", "query"):
            safe.pop(field, None)
        if isinstance(safe.get("business_description"), str):
            safe["business_description"] = redact(safe["business_description"])[:200]
        if isinstance(safe.get("error_detail"), str):
            safe["error_detail"] = redact(safe["error_detail"])[:2000]
        safe.setdefault("trace_id", trace_id)
        safe.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        with Session(self.engine) as db, db.begin():
            db.add(MCPTraceEvent(username=username, environment_id=environment_id, scope_id=scope_id,
                                 trace_id=trace_id, event=safe))

    def start(self, username, environment_id, scope_id, business_description):
        if not isinstance(business_description, str) or "\x00" in business_description:
            raise ValueError("Business description must be valid text")
        description = business_description.strip()
        if not description or len(description) > 200:
            raise ValueError("Business description must contain 1 to 200 characters")
        trace_id = f"tr-{uuid4().hex}"
        self.append(username, environment_id, scope_id, trace_id, {
            "event": "trace.start", "status": "ok", "business_description": description,
        })
        return trace_id

    def has_started(self, username, environment_id, scope_id, trace_id):
        if (
            not isinstance(trace_id, str)
            or not trace_id
            or len(trace_id) > 128
            or "\x00" in trace_id
            or (environment_id is not None and "\x00" in environment_id)
            or (scope_id is not None and "\x00" in scope_id)
        ):
            return False
        with Session(self.engine) as db:
            return db.scalar(select(MCPTraceEvent.id).where(
                MCPTraceEvent.username == username,
                MCPTraceEvent.environment_id == environment_id,
                MCPTraceEvent.scope_id == scope_id,
                MCPTraceEvent.trace_id == trace_id,
                MCPTraceEvent.event["event"].as_string() == "trace.start",
            ).limit(1)) is not None

    def record_call(self, username, environment_id, scope_id, trace_id, tool, status, duration_ms, error_code):
        event = {"event": "tool.end", "trace_id": trace_id, "tool": tool, "status": status,
                 "duration_ms": duration_ms}
        if error_code is not None:
            event["error_code"] = error_code
        self.append(username, environment_id, scope_id, trace_id, event)

    def record_http_call(self, username, environment_id, scope_id, trace_id, tool, status, duration_ms,
                         error_code=None):
        event = {"event": "http.tool_call", "trace_id": trace_id, "tool": tool, "status": status,
                 "duration_ms": duration_ms}
        if error_code is not None:
            event["error_code"] = error_code
        self.append(username, environment_id, scope_id, trace_id, event)

    def list(self, username, *, start_ms=None, end_ms=None, environment_id=None, trace_id=None,
             scope_id=None, limit=500):
        if any(
            isinstance(value, str) and "\x00" in value
            for value in (environment_id, trace_id, scope_id)
        ):
            return []
        latest = func.max(MCPTraceEvent.created_at_ms)
        statement = (
            select(
                MCPTraceEvent.environment_id,
                Environment.name.label("environment_name"),
                MCPTraceEvent.scope_id,
                DataScope.project.label("project"),
                MCPTraceEvent.trace_id,
                func.max(case(
                    (MCPTraceEvent.event["event"].as_string() == "trace.start",
                     MCPTraceEvent.event["business_description"].as_string()),
                    else_=None,
                )).label("business_description"),
                func.min(MCPTraceEvent.created_at_ms).label("first_at_ms"),
                latest.label("last_at_ms"),
                func.count(MCPTraceEvent.id).label("event_count"),
            )
            .join(User, User.username == MCPTraceEvent.username)
            .outerjoin(Environment, Environment.id == MCPTraceEvent.environment_id)
            .outerjoin(DataScope, DataScope.id == MCPTraceEvent.scope_id)
            .outerjoin(ScopeMember, and_(ScopeMember.scope_id == MCPTraceEvent.scope_id,
                                         ScopeMember.username == username))
            .outerjoin(EnvironmentGrant, and_(EnvironmentGrant.username == username,
                                              EnvironmentGrant.environment_id == MCPTraceEvent.environment_id))
            .where(
                MCPTraceEvent.username == username,
                User.active.is_(True),
                MCPTraceEvent.trace_id.is_not(None),
                or_(
                    and_(
                        MCPTraceEvent.scope_id.is_(None),
                        or_(
                            MCPTraceEvent.environment_id.is_(None),
                            EnvironmentGrant.environment_id == MCPTraceEvent.environment_id,
                        ),
                    ),
                    and_(
                        DataScope.environment_id == MCPTraceEvent.environment_id,
                        ScopeMember.username == username,
                        EnvironmentGrant.environment_id == MCPTraceEvent.environment_id,
                    ),
                ),
            )
        )
        if environment_id is not None:
            statement = statement.where(MCPTraceEvent.environment_id == environment_id)
        if trace_id is not None:
            statement = statement.where(MCPTraceEvent.trace_id == trace_id,
                                        MCPTraceEvent.scope_id == scope_id)
            if environment_id is None:
                statement = statement.where(MCPTraceEvent.environment_id.is_(None))
        elif scope_id is not None:
            statement = statement.where(MCPTraceEvent.scope_id == scope_id)
        statement = statement.group_by(
            MCPTraceEvent.environment_id, Environment.name, MCPTraceEvent.scope_id, DataScope.project,
            MCPTraceEvent.trace_id,
        )
        if start_ms is not None:
            statement = statement.having(latest >= start_ms)
        if end_ms is not None:
            statement = statement.having(func.min(MCPTraceEvent.created_at_ms) < end_ms)
        statement = statement.order_by(latest.desc()).limit(limit)
        with Session(self.engine) as db:
            return [dict(row._mapping) for row in db.execute(statement)]

    def read(self, username, environment_id, scope_id, trace_id, *, after=0, limit=200, exact_context=False):
        if not 0 <= after <= 2**63 - 1:
            raise ValueError("after must be between 0 and 9223372036854775807")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if any(
            isinstance(value, str) and "\x00" in value
            for value in (environment_id, scope_id, trace_id)
        ):
            return []
        with Session(self.engine) as db:
            user = db.get(User, username)
            if user is None or not user.active:
                return []
            if scope_id is not None:
                if ResearchAnswers._access(db, scope_id, username, environment_id) is None:
                    return []
            elif environment_id is not None:
                if db.get(EnvironmentGrant, (username, environment_id)) is None:
                    return []
            statement = select(MCPTraceEvent).where(
                MCPTraceEvent.username == username,
                MCPTraceEvent.trace_id == trace_id,
            )
            if environment_id is not None:
                statement = statement.where(MCPTraceEvent.environment_id == environment_id)
            elif exact_context:
                statement = statement.where(MCPTraceEvent.environment_id.is_(None))
            if scope_id is not None:
                statement = statement.where(MCPTraceEvent.scope_id == scope_id)
            elif environment_id is not None or exact_context:
                statement = statement.where(MCPTraceEvent.scope_id.is_(None))
            if environment_id is None and scope_id is None and not exact_context:
                statement = (
                    statement
                    .outerjoin(DataScope, DataScope.id == MCPTraceEvent.scope_id)
                    .outerjoin(ScopeMember, and_(ScopeMember.scope_id == MCPTraceEvent.scope_id,
                                                 ScopeMember.username == username))
                    .outerjoin(EnvironmentGrant, and_(EnvironmentGrant.username == username,
                                                      EnvironmentGrant.environment_id == MCPTraceEvent.environment_id))
                    .where(or_(
                        and_(
                            MCPTraceEvent.scope_id.is_(None),
                            or_(
                                MCPTraceEvent.environment_id.is_(None),
                                EnvironmentGrant.environment_id == MCPTraceEvent.environment_id,
                            ),
                        ),
                        and_(
                            DataScope.environment_id == MCPTraceEvent.environment_id,
                            ScopeMember.username == username,
                            EnvironmentGrant.environment_id == MCPTraceEvent.environment_id,
                        ),
                    ))
                )
            rows = db.scalars(statement.order_by(MCPTraceEvent.id)
                              .offset(after).limit(limit)).all()
            items = []
            for index, row in enumerate(rows):
                entry = dict(row.event)
                if "offset" in entry:
                    entry.setdefault("query_offset", entry["offset"])
                entry["offset"] = index + after
                items.append(entry)
            return items

    @staticmethod
    def _context_authorized(db, username, environment_id, scope_id):
        if scope_id is None:
            return (
                environment_id is None
                or db.get(EnvironmentGrant, (username, environment_id)) is not None
            )
        if environment_id is None:
            return False
        scope = db.get(DataScope, scope_id)
        if scope is None or scope.environment_id != environment_id:
            return False
        return (
            db.get(ScopeMember, (scope_id, username)) is not None
            and db.get(EnvironmentGrant, (username, environment_id)) is not None
        )

    def delete(self, username, environment_id, scope_id, trace_id):
        if (
            not isinstance(trace_id, str)
            or not trace_id
            or "\x00" in trace_id
            or (environment_id is not None and "\x00" in environment_id)
            or (scope_id is not None and "\x00" in scope_id)
        ):
            return False
        with Session(self.engine) as db, db.begin():
            user = db.get(User, username)
            if user is None or not user.active:
                return False
            if not self._context_authorized(db, username, environment_id, scope_id):
                return False
            statement = delete(MCPTraceEvent).where(
                MCPTraceEvent.username == username,
                MCPTraceEvent.trace_id == trace_id,
                MCPTraceEvent.environment_id.is_(None) if environment_id is None
                else MCPTraceEvent.environment_id == environment_id,
                MCPTraceEvent.scope_id.is_(None) if scope_id is None
                else MCPTraceEvent.scope_id == scope_id,
            )
            result = db.execute(statement)
            return result.rowcount > 0

    def delete_many(self, username, traces):
        unique_keys = []
        seen = set()
        for item in traces:
            environment_id = item["environment_id"]
            scope_id = item["scope_id"]
            trace_id = item["trace_id"]
            if (
                not isinstance(trace_id, str)
                or not trace_id
                or "\x00" in trace_id
                or (environment_id is not None and "\x00" in environment_id)
                or (scope_id is not None and "\x00" in scope_id)
            ):
                continue
            key = (environment_id, scope_id, trace_id)
            if key in seen:
                continue
            seen.add(key)
            unique_keys.append(key)
        if not unique_keys:
            return 0
        with Session(self.engine) as db, db.begin():
            user = db.get(User, username)
            if user is None or not user.active:
                return 0
            auth_cache: dict[tuple[str | None, str | None], bool] = {}
            deleted_traces = 0
            for environment_id, scope_id, trace_id in unique_keys:
                ctx = (environment_id, scope_id)
                allowed = auth_cache.get(ctx)
                if allowed is None:
                    allowed = self._context_authorized(db, username, environment_id, scope_id)
                    auth_cache[ctx] = allowed
                if not allowed:
                    continue
                predicate = and_(
                    MCPTraceEvent.username == username,
                    MCPTraceEvent.environment_id.is_(None) if environment_id is None
                    else MCPTraceEvent.environment_id == environment_id,
                    MCPTraceEvent.scope_id.is_(None) if scope_id is None
                    else MCPTraceEvent.scope_id == scope_id,
                    MCPTraceEvent.trace_id == trace_id,
                )
                result = db.execute(delete(MCPTraceEvent).where(predicate))
                if result.rowcount > 0:
                    deleted_traces += 1
            return deleted_traces
