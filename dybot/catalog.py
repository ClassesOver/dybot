from sqlalchemy import ForeignKey, String, UniqueConstraint, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.store import Base, Environment, EnvironmentGrant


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


class Catalog:
    def __init__(self, engine):
        self.engine = engine

    def bind(self, identifier, service_id, environment_id):
        with Session(self.engine) as db, db.begin():
            if not db.get(Service, service_id) or not db.get(Environment, environment_id):
                raise ValueError("Unknown service or environment")
            db.add(Binding(id=identifier, service_id=service_id, environment_id=environment_id,
                           revision=1, enabled=True))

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
            .where(EnvironmentGrant.username == username)
        )

    def resolve(self, username, identifier):
        with Session(self.engine) as db:
            binding = db.scalar(self._authorized_bindings(username).where(
                Binding.id == identifier, Binding.enabled.is_(True),
                Binding.service_id == "environment-check",
            ))
            return binding.environment_id if binding else None

    def list(self, username, binding_id=None, show_disabled=False):
        with Session(self.engine) as db:
            statement = (
                self._authorized_bindings(username)
                .add_columns(Service, Category, Environment.name)
                .join(Service, Service.id == Binding.service_id)
                .join(Category, Category.id == Service.category_id)
                .join(Environment, Environment.id == Binding.environment_id)
                .order_by(Category.position, Category.id, Service.id, Binding.environment_id)
            )
            if binding_id is not None:
                statement = statement.where(Binding.id == binding_id)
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
