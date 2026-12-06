"""Publish immutable research templates and select revisions per environment."""

from hashlib import sha256

from pydantic import TypeAdapter
from sqlalchemy import ForeignKey, ForeignKeyConstraint, Integer, JSON, LargeBinary, String, UniqueConstraint, delete, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactIntegrityError
from dybot.project_data.research_definition import GENERATOR_VERSION, Key, TemplateDefinition, render
from dybot.runtime.store import Base, Environment, EnvironmentGrant, User

keys = TypeAdapter(Key)


class TemplateForbidden(Exception):
    pass


class TemplateConflict(ValueError):
    pass


class ResearchTemplateGrant(Base):
    __tablename__ = "research_template_grants"
    username: Mapped[str] = mapped_column(ForeignKey("users.username"), primary_key=True)
    project: Mapped[str] = mapped_column(String(80), primary_key=True)


class ResearchTemplate(Base):
    __tablename__ = "research_templates"
    __table_args__ = (UniqueConstraint("project", "module"),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    project: Mapped[str] = mapped_column(String(80))
    module: Mapped[str] = mapped_column(String(80))
    latest: Mapped[int]


class ResearchRevision(Base):
    __tablename__ = "research_template_revisions"
    template_id: Mapped[str] = mapped_column(ForeignKey("research_templates.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    definition: Mapped[dict] = mapped_column(JSON)
    generator: Mapped[str] = mapped_column(String(80))
    published_by: Mapped[str | None] = mapped_column(String(80))


class ResearchArtifact(Base):
    __tablename__ = "research_template_artifacts"
    __table_args__ = (ForeignKeyConstraint(["template_id", "revision"],
                                          ["research_template_revisions.template_id", "research_template_revisions.revision"]),)
    template_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(4), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)


class ResearchSelection(Base):
    __tablename__ = "research_template_selections"
    __table_args__ = (ForeignKeyConstraint(["template_id", "revision"],
                                          ["research_template_revisions.template_id", "research_template_revisions.revision"]),)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    template_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int]


class ResearchTemplates:
    def __init__(self, engine):
        self.engine = engine
        self.insert = {"sqlite": sqlite_insert, "postgresql": postgres_insert}[engine.dialect.name]

    def set_editor(self, username, project, enabled):
        keys.validate_python(project)
        with Session(self.engine) as db, db.begin():
            if enabled:
                if db.get(User, username) is None:
                    raise ValueError("Unknown user")
                db.execute(self.insert(ResearchTemplateGrant).values(username=username, project=project)
                           .on_conflict_do_nothing())
            else:
                db.execute(delete(ResearchTemplateGrant).filter_by(username=username, project=project))

    def set_activator(self, username, environment_id, enabled):
        with Session(self.engine) as db, db.begin():
            result = db.execute(update(EnvironmentGrant).filter_by(username=username, environment_id=environment_id)
                                .values(research_template_activate=enabled))
            if not result.rowcount:
                raise ValueError("Environment membership is required")

    @staticmethod
    def _authorize(db, username, project, *, lock=False):
        user = db.get(User, username)
        if user is None or not user.active or db.get(ResearchTemplateGrant, (username, project), with_for_update=lock) is None:
            raise TemplateForbidden("当前账号没有该项目的模板维护权限。")

    def catalog(self, username):
        with Session(self.engine) as db:
            user = db.get(User, username)
            if user is None or not user.active:
                return {"projects": [], "templates": [], "environments": []}
            grants = select(ResearchTemplateGrant.project).filter_by(username=username)
            rows = db.scalars(select(ResearchTemplate).where(ResearchTemplate.project.in_(grants))
                              .order_by(ResearchTemplate.project, ResearchTemplate.module)).all()
            environments = db.execute(select(Environment.id, Environment.name).join(EnvironmentGrant)
                                      .where(EnvironmentGrant.username == username,
                                             EnvironmentGrant.research_template_activate,
                                             Environment.active.is_(True))
                                      .order_by(Environment.name, Environment.id))
            return {"projects": sorted(db.scalars(grants)), "templates": [
                {"id": row.id, "project": row.project, "module": row.module, "revision": row.latest} for row in rows
            ], "environments": [dict(row._mapping) for row in environments]}

    def editor_snapshot(self, username, template_id):
        with Session(self.engine) as db:
            template = db.scalar(select(ResearchTemplate).join(
                ResearchTemplateGrant, ResearchTemplateGrant.project == ResearchTemplate.project,
            ).join(
                User, User.username == ResearchTemplateGrant.username,
            ).where(ResearchTemplate.id == template_id, ResearchTemplateGrant.username == username,
                    User.active.is_(True)))
            if template is None:
                return None
            snapshot = db.get(ResearchRevision, (template.id, template.latest))
            return {"id": template.id, "project": template.project, "module": template.module,
                    "revision": snapshot.revision, "definition": snapshot.definition}

    @staticmethod
    def render_artifacts(definition):
        artifacts = render(definition)
        if any(len(content) > MAX_ARTIFACT_BYTES for content in artifacts.values()):
            raise ValueError("Template artifacts are limited to 8 MiB each")
        return artifacts

    def preview(self, username, project, definition):
        with Session(self.engine) as db:
            self._authorize(db, username, project)
        return self.render_artifacts(definition)

    def publish(self, template_id, project, module, expected_revision, definition: TemplateDefinition, *, username=None):
        for key in (template_id, project, module):
            keys.validate_python(key)
        artifacts = (self.render_artifacts(definition) if username is None
                     else self.preview(username, project, definition))
        revision = expected_revision + 1
        with Session(self.engine) as db, db.begin():
            if username is not None:
                self._authorize(db, username, project, lock=True)
            if expected_revision == 0:
                db.execute(self.insert(ResearchTemplate).values(id=template_id, project=project, module=module, latest=0)
                           .on_conflict_do_nothing())
            changed = db.scalar(update(ResearchTemplate).where(
                ResearchTemplate.id == template_id, ResearchTemplate.project == project,
                ResearchTemplate.module == module, ResearchTemplate.latest == expected_revision,
            ).values(latest=revision).returning(ResearchTemplate.id))
            if changed is None:
                raise TemplateConflict("Template identity or revision conflict")
            db.add(ResearchRevision(template_id=template_id, revision=revision, generator=GENERATOR_VERSION,
                                    definition=definition.model_dump(mode="json"), published_by=username))
            db.flush()
            for kind, content in artifacts.items():
                db.add(ResearchArtifact(template_id=template_id, revision=revision, kind=kind,
                                        sha256=sha256(content).hexdigest(), content=content))
        return revision

    def activate(self, environment_id, template_id, revision, expected_sequence, *, username=None):
        with Session(self.engine) as db, db.begin():
            if username is not None:
                template = db.get(ResearchTemplate, template_id)
                if template is None:
                    raise TemplateForbidden("当前账号没有该项目的模板维护权限。")
                self._authorize(db, username, template.project, lock=True)
                grant = db.get(EnvironmentGrant, (username, environment_id), with_for_update=True)
                if grant is None or not grant.research_template_activate:
                    raise TemplateForbidden("当前账号没有目标环境的模板启用权限。")
            # Serialize environment selections with publication and with other selections of this template.
            db.execute(update(ResearchTemplate).where(ResearchTemplate.id == template_id).values(latest=ResearchTemplate.latest))
            environment = db.get(Environment, environment_id)
            if environment is None or not environment.active or db.get(ResearchRevision, (template_id, revision)) is None:
                raise ValueError("Unknown environment or template revision")
            current = db.scalar(self._selection(environment_id, template_id))
            if (current.sequence if current else 0) != expected_sequence:
                raise TemplateConflict("Template selection changed")
            sequence = expected_sequence + 1
            db.add(ResearchSelection(environment_id=environment_id, template_id=template_id,
                                     sequence=sequence, revision=revision))
            return sequence

    @staticmethod
    def _selection(environment_id, template_id):
        return select(ResearchSelection).where(ResearchSelection.environment_id == environment_id,
                                               ResearchSelection.template_id == template_id).order_by(
            ResearchSelection.sequence.desc()).limit(1)

    def read(self, username, environment_id, template_id, revision=None, *, kind=None):
        if (
            "\x00" in environment_id
            or "\x00" in template_id
            or (kind is not None and "\x00" in kind)
        ):
            return None
        if revision is not None and not 1 <= revision <= 2147483647:
            return None
        with Session(self.engine) as db:
            user = db.get(User, username)
            if user is None or not user.active or db.get(EnvironmentGrant, (username, environment_id)) is None:
                return None
            selection = self._selection(environment_id, template_id)
            if revision is not None:
                selection = selection.where(ResearchSelection.revision == revision)
            selected = db.scalar(selection)
            if selected is None:
                return None
            revision = selected.revision
            if kind is not None:
                artifact = db.get(ResearchArtifact, (template_id, revision, kind))
                if artifact is None:
                    return None
                if sha256(artifact.content).hexdigest() != artifact.sha256:
                    raise ArtifactIntegrityError("Template artifact failed digest verification")
                return artifact.content
            template = db.get(ResearchTemplate, template_id)
            snapshot = db.get(ResearchRevision, (template_id, revision))
            digests = dict(db.execute(select(ResearchArtifact.kind, ResearchArtifact.sha256).where(
                ResearchArtifact.template_id == template_id, ResearchArtifact.revision == revision,
            )).all())
            return {"id": template.id, "project": template.project, "module": template.module, "revision": revision,
                    "sequence": selected.sequence, "generator": snapshot.generator, "definition": snapshot.definition,
                    "sha256": digests}
