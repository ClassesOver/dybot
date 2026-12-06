"""Store scoped research answers, attachments, and idempotent confirmation receipts."""

from hashlib import sha256
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import ForeignKey, ForeignKeyConstraint, Index, JSON, String, UniqueConstraint, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactIntegrityError, Blob
from dybot.project_data.research_definition import Key, TemplateDefinition
from dybot.project_data.research_templates import ResearchRevision, ResearchTemplate, ResearchTemplates, keys
from dybot.runtime.store import Base, Environment, EnvironmentGrant, User
from dybot.testbot.batches import fingerprint
from dybot.workspace.backup import queue_backup


class DataScope(Base):
    __tablename__ = "plugin_data_scopes"
    __table_args__ = (Index("uq_plugin_data_scopes_environment_id", "environment_id", unique=True),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    project: Mapped[str] = mapped_column(String(80))
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"))


def lock_data_scope(db: Session, scope_id: str):
    return db.scalar(update(DataScope).where(DataScope.id == scope_id).values(
        project=DataScope.project,
    ).returning(DataScope))


class ScopeMember(Base):
    __tablename__ = "plugin_scope_members"
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    can_write: Mapped[bool]
    can_restore: Mapped[bool] = mapped_column(server_default="false")


class ScopeArtifact(Base):
    __tablename__ = "plugin_scope_artifacts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"))
    name: Mapped[str] = mapped_column(String(240))
    sha256: Mapped[str] = mapped_column(ForeignKey("artifact_blobs.sha256"))


class AnswerRevision(Base):
    __tablename__ = "research_answer_revisions"
    __table_args__ = (
        UniqueConstraint("scope_id", "request_id"),
        ForeignKeyConstraint(["template_id", "template_revision"],
                             ["research_template_revisions.template_id", "research_template_revisions.revision"]),
    )
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    answer_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    template_id: Mapped[str] = mapped_column(String(80))
    template_revision: Mapped[int]
    status: Mapped[str] = mapped_column(String(12))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    request_digest: Mapped[str] = mapped_column(String(64))
    items: Mapped[dict] = mapped_column(JSON)
    restored_from: Mapped[int | None]

    def public(self):
        result = {name: getattr(self, name) for name in (
            "scope_id", "answer_id", "revision", "template_id", "template_revision", "status", "username", "request_id", "items",
        )}
        if self.restored_from is not None:
            result["restored_from"] = self.restored_from
        return result


class AnswerItem(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    value: JsonValue = None
    attachments: tuple[str, ...] = Field(default=(), max_length=30)


class AnswerChange(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    request_id: str = Field(min_length=1, max_length=120)
    expected_revision: int = Field(ge=0, lt=2147483647)
    template_id: Key
    items: dict[Key, AnswerItem] = Field(default_factory=dict, max_length=1000)


class AnswerConflict(ValueError):
    pass


class ScopeRegistrationConflict(ValueError):
    pass


class ResearchAnswers:
    def __init__(self, engine):
        self.engine = engine
        self.insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}[engine.dialect.name]

    def register_scope(self, scope_id, project, environment_id, *, owner=None):
        keys.validate_python(scope_id)
        keys.validate_python(project)
        try:
            with Session(self.engine) as db, db.begin():
                if db.get(Environment, environment_id) is None:
                    raise ValueError("Unknown environment")
                db.add(DataScope(id=scope_id, project=project, environment_id=environment_id))
                if owner and db.get(EnvironmentGrant, (owner, environment_id)) is not None:
                    db.flush()
                    db.add(ScopeMember(scope_id=scope_id, username=owner, can_write=True, can_restore=False))
        except IntegrityError as exc:
            raise ScopeRegistrationConflict("Environment or project scope already registered") from exc

    def scope_environment(self, username, scope_id):
        with Session(self.engine) as db:
            scope = self._access(db, scope_id, username, None)
            return scope.environment_id if scope is not None else None

    def scope_for_environment(self, username, environment_id):
        scopes = self.list_scopes(username, environment_id)
        return scopes[0]["scope_id"] if len(scopes) == 1 else None

    def list_scopes(self, username, environment_id=None, *, scope_id=None):
        if any(isinstance(value, str) and "\x00" in value for value in (username, environment_id, scope_id)):
            return []
        with Session(self.engine) as db:
            statement = (
                select(DataScope, Environment.name, ScopeMember.can_write, ScopeMember.can_restore)
                .join(ScopeMember, ScopeMember.scope_id == DataScope.id)
                .join(User, User.username == ScopeMember.username)
                .join(Environment, Environment.id == DataScope.environment_id)
                .join(EnvironmentGrant, (EnvironmentGrant.username == User.username)
                      & (EnvironmentGrant.environment_id == DataScope.environment_id))
                .where(User.username == username, User.active.is_(True))
                .order_by(DataScope.project, DataScope.id)
            )
            if environment_id is not None:
                statement = statement.where(DataScope.environment_id == environment_id)
            if scope_id is not None:
                statement = statement.where(DataScope.id == scope_id)
            return [{
                "scope_id": scope.id,
                "project": scope.project,
                "environment_id": scope.environment_id,
                "environment_name": environment_name,
                "can_write": can_write,
                "can_restore": can_restore,
            } for scope, environment_name, can_write, can_restore in db.execute(statement)]

    def grant(self, scope_id, username, can_write, *, can_restore=False):
        if any(isinstance(value, str) and "\x00" in value for value in (scope_id, username)):
            raise ValueError("Scope and environment grant required")
        if can_restore and not can_write:
            raise ValueError("Restore permission requires write access")
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None or db.get(EnvironmentGrant, (username, scope.environment_id)) is None:
                raise ValueError("Scope and environment grant required")
            permissions = {"can_write": can_write, "can_restore": can_restore}
            db.execute(self.insert(ScopeMember).values(scope_id=scope_id, username=username, **permissions)
                       .on_conflict_do_update(index_elements=[ScopeMember.scope_id, ScopeMember.username],
                                              set_=permissions))

    @staticmethod
    def _access(db, scope_id, username, environment_id, *, write=False, restore=False, lock=False,
                active_environment=False):
        if any(isinstance(value, str) and "\x00" in value for value in (scope_id, username, environment_id)):
            return None
        allowed = select(DataScope.id).join(ScopeMember).join(User).join(
            EnvironmentGrant, (EnvironmentGrant.username == User.username)
            & (EnvironmentGrant.environment_id == DataScope.environment_id),
        ).where(DataScope.id == scope_id, User.username == username, User.active.is_(True))
        if environment_id is not None:
            allowed = allowed.where(DataScope.environment_id == environment_id)
        if write or restore or active_environment:
            allowed = allowed.join(Environment, Environment.id == DataScope.environment_id).where(
                Environment.active.is_(True),
            )
        if write or restore:
            allowed = allowed.where(ScopeMember.can_write.is_(True))
        if restore:
            allowed = allowed.where(ScopeMember.can_restore.is_(True))
        if lock:
            db.execute(update(DataScope).where(DataScope.id.in_(allowed)).values(
                project=DataScope.project,
            ))
        return db.scalar(select(DataScope).where(DataScope.id.in_(allowed)))

    @staticmethod
    def _revision(db, scope_id, answer_id, revision=None):
        statement = select(AnswerRevision).where(AnswerRevision.scope_id == scope_id, AnswerRevision.answer_id == answer_id)
        if revision is not None:
            statement = statement.where(AnswerRevision.revision == revision)
        return db.scalar(statement.order_by(AnswerRevision.revision.desc()).limit(1))

    def read(self, username, scope_id, answer_id, revision=None, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in answer_id:
            return None
        if revision is not None and not 1 <= revision <= 2147483647:
            return None
        with Session(self.engine) as db:
            if self._access(db, scope_id, username, environment_id) is None:
                return None
            item = self._revision(db, scope_id, answer_id, revision)
            return item.public() if item else None

    def list(self, username, scope_id, *, environment_id=None):
        if "\x00" in scope_id:
            return None
        with Session(self.engine) as db:
            if self._access(db, scope_id, username, environment_id) is None:
                return None
            rows = db.scalars(
                select(AnswerRevision)
                .where(AnswerRevision.scope_id == scope_id)
                .order_by(AnswerRevision.answer_id, AnswerRevision.revision.desc())
            ).all()
            latest = []
            seen = set()
            for row in rows:
                if row.answer_id not in seen:
                    seen.add(row.answer_id)
                    latest.append(row.public())
            return latest

    def history(self, username, scope_id, answer_id, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in answer_id:
            return None
        with Session(self.engine) as db:
            if self._access(db, scope_id, username, environment_id) is None:
                return None
            rows = db.scalars(
                select(AnswerRevision)
                .where(AnswerRevision.scope_id == scope_id, AnswerRevision.answer_id == answer_id)
                .order_by(AnswerRevision.revision.desc())
            ).all()
            return [row.public() for row in rows]

    def save(self, username, scope_id, answer_id, change: AnswerChange, *, confirm=False, environment_id=None):
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        if "\x00" in change.request_id:
            raise ValueError("Request ID must not contain NUL characters")
        keys.validate_python(answer_id)
        digest = fingerprint({"answer_id": answer_id, "confirm": confirm, "change": change.model_dump(mode="json")})
        with Session(self.engine) as db, db.begin():
            scope = self._access(db, scope_id, username, environment_id, write=True, lock=True)
            if scope is None:
                return None
            receipt = db.scalar(select(AnswerRevision).where(AnswerRevision.scope_id == scope_id,
                                                            AnswerRevision.request_id == change.request_id))
            if receipt is not None:
                if receipt.request_digest != digest or receipt.username != username:
                    raise AnswerConflict("Request ID already belongs to a different answer operation")
                return receipt.public()
            current = self._revision(db, scope_id, answer_id)
            if (current.revision if current else 0) != change.expected_revision:
                raise AnswerConflict("Answer revision changed")
            template = db.get(ResearchTemplate, change.template_id)
            if template is None or template.project != scope.project:
                raise ValueError("Template is not available for this project")
            if current is None:
                selection = db.scalar(ResearchTemplates._selection(scope.environment_id, template.id))
                if selection is None:
                    raise ValueError("Template is not enabled for this environment")
                template_revision = selection.revision
            else:
                if current.template_id != template.id:
                    raise AnswerConflict("Answer is pinned to its original template")
                template_revision = current.template_revision
            if confirm and (current is None or current.status != "draft" or change.items):
                raise AnswerConflict("Confirmation requires an existing draft and no replacement items")
            items = current.items if confirm else change.model_dump(mode="json")["items"]
            definition = db.get(ResearchRevision, (template.id, template_revision)).definition
            attachments = self._validate_items(db, scope_id, items, TemplateDefinition.model_validate(definition), confirm)
            item = AnswerRevision(scope_id=scope_id, answer_id=answer_id, revision=change.expected_revision + 1,
                                  template_id=template.id, template_revision=template_revision,
                                  status="confirmed" if confirm else "draft", username=username,
                                  request_id=change.request_id, request_digest=digest, items=items)
            db.add(item)
            queue_backup(db, scope, "answer", {**item.public(), "request_digest": digest}, attachments, definition)
            return item.public()

    @staticmethod
    def _validate_items(db, scope_id, items, definition, confirm):
        questions = {question.id: question for question in definition.questions}
        if items.keys() - questions.keys():
            raise ValueError("Answer includes a question outside its template revision")
        references = {}
        for identifier, question in questions.items():
            item = items.get(identifier, {})
            attachments = item.get("attachments", [])
            if confirm and (item.get("value") is None or (question.attachment_required and not attachments)):
                raise ValueError(f"Question {identifier} is incomplete")
            if attachments and (not question.attachment or len(set(attachments)) != len(attachments)):
                raise ValueError(f"Invalid attachment list for question {identifier}")
            for artifact_id in attachments:
                row = ResearchAnswers._artifact(db, scope_id, artifact_id)
                if row is None:
                    raise ValueError("Attachment is not available in this scope")
                references[artifact_id] = {"name": row[0].name, "sha256": row[0].sha256, "size": len(row[1])}
        return references

    @staticmethod
    def _artifact(db, scope_id, artifact_id):
        row = db.execute(select(ScopeArtifact, Blob.content).join(Blob).where(
            ScopeArtifact.id == artifact_id, ScopeArtifact.scope_id == scope_id,
        )).one_or_none()
        if row is not None and sha256(row[1]).hexdigest() != row[0].sha256:
            raise ArtifactIntegrityError("Scope artifact failed digest verification")
        return row

    def upload(self, username, scope_id, name, content, *, environment_id=None):
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        if (not name or name in (".", "..") or len(name.encode("utf-8")) > 240
                or any(char in '/\\"' or not char.isprintable() for char in name) or len(content) > MAX_ARTIFACT_BYTES):
            raise ValueError("Invalid artifact name or content exceeds 8 MiB")
        digest = sha256(content).hexdigest()
        with Session(self.engine) as db, db.begin():
            scope = self._access(db, scope_id, username, environment_id, write=True, lock=True)
            if scope is None:
                return None
            db.execute(self.insert(Blob).values(sha256=digest, content=content).on_conflict_do_nothing(index_elements=[Blob.sha256]))
            if db.get(Blob, digest).content != content:
                raise ArtifactIntegrityError("Stored content does not match the artifact digest")
            item = ScopeArtifact(id=uuid4().hex, scope_id=scope_id, name=name, sha256=digest)
            db.add(item)
            queue_backup(db, scope, "attachment", {"id": item.id},
                         {item.id: {"name": name, "sha256": digest, "size": len(content)}})
            return {"id": item.id, "sha256": digest, "name": name}

    def download(self, username, scope_id, artifact_id, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in artifact_id:
            return None
        with Session(self.engine) as db:
            if self._access(db, scope_id, username, environment_id) is None:
                return None
            return self._artifact(db, scope_id, artifact_id)
