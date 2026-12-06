from time import time
from uuid import uuid4

from sqlalchemy import BigInteger, ForeignKey, Index, String, UniqueConstraint, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.runtime.store import Base, Environment, EnvironmentGrant, User
from dybot.tools.mcp_contract import discover_contract_digests, validate_upstream


class Category(Base):
    __tablename__ = "mcp_service_categories"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str]
    position: Mapped[int]


class Service(Base):
    __tablename__ = "mcp_services"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    category_id: Mapped[str] = mapped_column(ForeignKey("mcp_service_categories.id"))
    name: Mapped[str]
    source: Mapped[str]


class Binding(Base):
    __tablename__ = "mcp_environment_bindings"
    __table_args__ = (UniqueConstraint("service_id", "environment_id"),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("mcp_services.id"))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))
    revision: Mapped[int]
    enabled: Mapped[bool]


class UpstreamContractFields:
    endpoint: Mapped[str] = mapped_column(String(500))
    token_ref: Mapped[str] = mapped_column(String(128))
    tool_schema_digest: Mapped[str | None] = mapped_column(String(64))
    collection_fields: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    resource_schema_digest: Mapped[str | None] = mapped_column(String(64))
    collection_resources: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    resource_catalog: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class Upstream(Base, UpstreamContractFields):
    __tablename__ = "mcp_private_upstreams"
    __table_args__ = (UniqueConstraint("endpoint"),)
    binding_id: Mapped[str] = mapped_column(ForeignKey("mcp_environment_bindings.id"), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)


class MCPCallLog(Base):
    __tablename__ = "mcp_call_logs"
    __table_args__ = (Index("ix_mcp_call_logs_binding_created", "binding_id", "created_at_ms"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    binding_id: Mapped[str] = mapped_column(ForeignKey("mcp_environment_bindings.id"), index=True)
    service_id: Mapped[str] = mapped_column(ForeignKey("mcp_services.id"))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), index=True)
    binding_revision: Mapped[int]
    plugin_version: Mapped[str | None] = mapped_column(String(80))
    http_method: Mapped[str] = mapped_column(String(8))
    rpc_method: Mapped[str | None] = mapped_column(String(80))
    tool_name: Mapped[str | None] = mapped_column(String(80))
    status_code: Mapped[int]
    duration_ms: Mapped[int]
    created_at_ms: Mapped[int] = mapped_column(BigInteger, default=lambda: int(time() * 1000), index=True)

    def public(self):
        return {name: getattr(self, name) for name in (
            "id", "binding_id", "service_id", "username", "binding_revision", "plugin_version",
            "http_method", "rpc_method", "tool_name", "status_code", "duration_ms", "created_at_ms",
        )}


class Catalog:
    def __init__(self, engine):
        self.engine = engine

    def bind(self, identifier, service_id, environment_id):
        with Session(self.engine) as db, db.begin():
            if not db.get(Service, service_id) or not db.get(Environment, environment_id):
                raise ValueError("Unknown service or environment")
            db.add(Binding(id=identifier, service_id=service_id, environment_id=environment_id,
                           revision=1, enabled=True))

    def bind_upstream(self, identifier, service_id, environment_id, username, endpoint, token_ref):
        validate_upstream(endpoint, token_ref)
        with Session(self.engine) as db, db.begin():
            if db.get(EnvironmentGrant, (username, environment_id)) is None:
                raise ValueError("Environment grant required")
            service = db.get(Service, service_id)
            if service is None:
                db.add(Service(id=service_id, name=service_id, source="upstream", category_id="plugins"))
                db.flush()
            elif service.source != "upstream":
                raise ValueError("Service ID is already registered for a different source")
            binding = db.get(Binding, identifier)
            if binding is None:
                db.add(Binding(id=identifier, service_id=service_id, environment_id=environment_id,
                               revision=1, enabled=True))
                db.flush()
            elif (binding.service_id, binding.environment_id) != (service_id, environment_id):
                raise ValueError("Binding is already registered for a different service or environment")
            db.add(Upstream(binding_id=identifier, username=username, endpoint=endpoint, token_ref=token_ref))

    def update_upstream(self, identifier, username, expected_revision, endpoint, token_ref):
        validate_upstream(endpoint, token_ref)
        with Session(self.engine) as db, db.begin():
            binding = db.scalar(update(Binding).where(
                Binding.id == identifier, Binding.revision == expected_revision,
            ).values(revision=Binding.revision).returning(Binding))
            if binding is None:
                return False
            upstream = db.get(Upstream, (identifier, username))
            if upstream is None:
                raise ValueError("Private MCP endpoint not found for this account")
            if (upstream.endpoint, upstream.token_ref) == (endpoint, token_ref):
                return binding.revision
            duplicate = db.scalar(select(Upstream.binding_id).where(
                Upstream.endpoint == endpoint, Upstream.binding_id != identifier,
            ).limit(1))
            if duplicate is not None:
                raise ValueError("Private MCP endpoint is already registered")
            upstream.endpoint = endpoint
            upstream.token_ref = token_ref
            upstream.tool_schema_digest = None
            upstream.collection_fields = None
            upstream.resource_schema_digest = None
            upstream.collection_resources = None
            upstream.resource_catalog = None
            binding.revision += 1
            try:
                db.flush()
            except IntegrityError as exc:
                raise ValueError("Private MCP endpoint is already registered") from exc
            return binding.revision

    @staticmethod
    def collection_endpoint(db, binding, username):
        user = db.get(User, username)
        environment = db.get(Environment, binding.environment_id)
        if (user is None or not user.active
                or environment is None or not environment.active
                or db.get(EnvironmentGrant, (username, binding.environment_id)) is None):
            return None
        return db.get(Upstream, (binding.id, username))

    def refresh_upstream_contract(self, identifier, username, expected_revision):
        with Session(self.engine) as db:
            binding = db.get(Binding, identifier)
            if binding is None or not binding.enabled:
                raise ValueError("Enabled private MCP endpoint not found for this account")
            upstream = self.collection_endpoint(db, binding, username)
            if upstream is None:
                raise ValueError("Enabled private MCP endpoint not found for this account")
            if binding.revision != expected_revision:
                raise ValueError("Binding revision conflict")
            endpoint, token_ref = upstream.endpoint, upstream.token_ref
        tool_digest, resource_digest, resource_catalog = discover_contract_digests(endpoint, token_ref)
        with Session(self.engine) as db, db.begin():
            binding = db.scalar(update(Binding).where(
                Binding.id == identifier, Binding.revision == expected_revision, Binding.enabled.is_(True),
            ).values(revision=Binding.revision).returning(Binding))
            if binding is None:
                raise ValueError("Binding revision conflict")
            current = self.collection_endpoint(db, binding, username)
            if current is None:
                raise ValueError("Enabled private MCP endpoint not found for this account")
            if (current.tool_schema_digest, current.resource_schema_digest) != (tool_digest, resource_digest):
                current.tool_schema_digest = tool_digest
                current.resource_schema_digest = resource_digest
                current.resource_catalog = resource_catalog
                current.collection_fields = None
                current.collection_resources = None
                binding.revision += 1
            elif current.resource_catalog != resource_catalog:
                current.resource_catalog = resource_catalog
            return {"binding_id": identifier, "revision": binding.revision, "tool_schema_digest": tool_digest,
                    "resource_schema_digest": resource_digest}

    def configure_collection(self, identifier, username, expected_revision, tool, fields):
        if (not 1 <= len(tool) <= 128 or len(fields) > 64
                or any(not 1 <= len(field) <= 128 for field in fields)):
            raise ValueError("Invalid tool name or output field list")
        with Session(self.engine) as db, db.begin():
            binding = db.scalar(update(Binding).where(
                Binding.id == identifier, Binding.revision == expected_revision, Binding.enabled.is_(True),
            ).values(revision=Binding.revision).returning(Binding))
            if binding is None:
                raise ValueError("Binding revision conflict")
            upstream = self.collection_endpoint(db, binding, username)
            if upstream is None or upstream.tool_schema_digest is None:
                raise ValueError("Discover the private MCP tool contract first")
            existing = upstream.collection_fields or {}
            updated = dict(existing)
            if fields:
                updated[tool] = sorted(set(fields))
            else:
                updated.pop(tool, None)
            if updated != existing:
                upstream.collection_fields = updated
                binding.revision += 1
            return binding.revision

    def configure_resource_collection(self, identifier, username, expected_revision, uri, fields):
        if (not 1 <= len(uri) <= 500 or len(fields) > 64
                or any(not 1 <= len(field) <= 128 for field in fields)):
            raise ValueError("Invalid resource URI or output field list")
        with Session(self.engine) as db, db.begin():
            binding = db.scalar(update(Binding).where(
                Binding.id == identifier, Binding.revision == expected_revision, Binding.enabled.is_(True),
            ).values(revision=Binding.revision).returning(Binding))
            if binding is None:
                raise ValueError("Binding revision conflict")
            upstream = self.collection_endpoint(db, binding, username)
            if (upstream is None or upstream.resource_schema_digest is None
                    or not isinstance(upstream.resource_catalog, dict)
                    or uri not in upstream.resource_catalog):
                raise ValueError("Discover the private MCP resource contract first")
            existing = upstream.collection_resources or {}
            updated = dict(existing)
            if fields:
                updated[uri] = sorted(set(fields))
            else:
                updated.pop(uri, None)
            if updated != existing:
                upstream.collection_resources = updated
                binding.revision += 1
            return binding.revision

    def record_call(self, *, binding, username, http_method, rpc_method,
                    tool_name, status_code, duration_ms, binding_revision=None):
        clean_http = http_method.replace("\x00", "")[:16] if isinstance(http_method, str) else http_method
        clean_rpc = (rpc_method.replace("\x00", "")[:80] or None) if isinstance(rpc_method, str) else rpc_method
        clean_tool = (tool_name.replace("\x00", "")[:80] or None) if isinstance(tool_name, str) else tool_name
        with Session(self.engine) as db, db.begin():
            db.add(MCPCallLog(
                binding_id=binding.id, service_id=binding.service_id, username=username,
                binding_revision=binding_revision or binding.revision,
                http_method=clean_http, rpc_method=clean_rpc, tool_name=clean_tool,
                status_code=status_code, duration_ms=duration_ms,
            ))

    @staticmethod
    def _has_nul(*values):
        return any(isinstance(value, str) and "\x00" in value for value in values)

    def calls(self, username, binding_id, limit=50):
        if self._has_nul(username, binding_id):
            return None
        with Session(self.engine) as db:
            binding = db.scalar(self._authorized_bindings(username).where(Binding.id == binding_id))
            if binding is None:
                return None
            rows = db.scalars(select(MCPCallLog).where(
                MCPCallLog.binding_id == binding_id, MCPCallLog.username == username,
            ).order_by(MCPCallLog.created_at_ms.desc(), MCPCallLog.id.desc()).limit(limit)).all()
            return [item.public() for item in rows]

    def set_binding_enabled(self, identifier, enabled, expected_revision):
        with Session(self.engine) as db, db.begin():
            result = db.execute(update(Binding).where(
                Binding.id == identifier, Binding.revision == expected_revision,
            ).values(enabled=enabled, revision=Binding.revision + 1))
            return result.rowcount == 1

    def move_service(self, service_id, category_id):
        with Session(self.engine) as db, db.begin():
            service = db.get(Service, service_id)
            if service is None or db.get(Category, category_id) is None:
                raise ValueError("Unknown service or category")
            service.category_id = category_id

    def _authorized_bindings(self, username):
        return (
            select(Binding)
            .join(EnvironmentGrant, EnvironmentGrant.environment_id == Binding.environment_id)
            .join(User, User.username == EnvironmentGrant.username)
            .join(Environment, Environment.id == Binding.environment_id)
            .where(EnvironmentGrant.username == username, User.active.is_(True), Environment.active.is_(True))
        )

    def resolve_environment(self, username, environment_id):
        if self._has_nul(username, environment_id):
            return None
        with Session(self.engine) as db:
            return db.scalar(select(EnvironmentGrant.environment_id).join(User).join(Environment).where(
                EnvironmentGrant.username == username, EnvironmentGrant.environment_id == environment_id,
                User.active.is_(True), Environment.active.is_(True),
            ))

    def resolve(self, username, identifier):
        if self._has_nul(username, identifier):
            return None
        with Session(self.engine) as db:
            binding = db.scalar(
                self._authorized_bindings(username)
                .where(
                    Binding.id == identifier, Binding.enabled.is_(True),
                    Binding.service_id == "environment-check",
                )
            )
            return binding.environment_id if binding else None

    def resolve_upstream(self, username, identifier):
        if self._has_nul(username, identifier):
            return None
        with Session(self.engine) as db:
            return db.execute(
                self._authorized_bindings(username).add_columns(Upstream).join(
                    Upstream, (Upstream.binding_id == Binding.id) & (Upstream.username == username),
                ).where(
                    Binding.id == identifier, Binding.enabled.is_(True),
                )
            ).one_or_none()

    def private_service_binding(self, username, service_id, environment_id):
        if self._has_nul(username, service_id, environment_id):
            return None
        with Session(self.engine) as db:
            return db.scalar(select(Binding.id).join(Upstream, Upstream.binding_id == Binding.id).where(
                Binding.service_id == service_id, Binding.environment_id == environment_id,
                Upstream.username == username,
            ))

    def upstream_binding_for_audit(self, username, identifier):
        if self._has_nul(username, identifier):
            return None
        with Session(self.engine) as db:
            return db.scalar(self._authorized_bindings(username).join(
                Upstream, (Upstream.binding_id == Binding.id) & (Upstream.username == username),
            ).where(Binding.id == identifier))

    def list(self, username, binding_id=None, show_disabled=False, *, environment_id=None):
        if self._has_nul(username, binding_id, environment_id):
            return []
        with Session(self.engine) as db:
            statement = (
                self._authorized_bindings(username)
                .add_columns(Service, Category, Environment.name)
                .join(Service, Service.id == Binding.service_id)
                .join(Category, Category.id == Service.category_id)
                .outerjoin(Upstream, (Upstream.binding_id == Binding.id) & (Upstream.username == username))
                .where(or_(Service.source != "upstream", Upstream.username.is_not(None)))
                .order_by(Category.position, Category.id, Service.id, Binding.environment_id)
            )
            if binding_id is not None:
                statement = statement.where(Binding.id == binding_id)
            if environment_id is not None:
                statement = statement.where(Binding.environment_id == environment_id)
            if not show_disabled:
                statement = statement.where(Binding.enabled.is_(True))
            categories = {}
            services = {}
            for binding, service, category, environment_name in db.execute(statement):
                group = categories.setdefault(category.id, {
                    "id": category.id, "name": category.name, "services": [],
                })
                entry = services.get(service.id)
                if entry is None:
                    entry = {"id": service.id, "name": service.name, "source": service.source, "bindings": []}
                    services[service.id] = entry
                    group["services"].append(entry)
                entry["bindings"].append({
                    "id": binding.id, "environment_id": binding.environment_id,
                    "environment_name": environment_name, "revision": binding.revision,
                    "enabled": binding.enabled,
                })
            return list(categories.values())
