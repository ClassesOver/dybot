"""Select published plugin endpoints for new MCP sessions."""

import stat
from hashlib import sha256
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from sqlalchemy import ForeignKey, ForeignKeyConstraint, String, UniqueConstraint, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column
from sqlalchemy.types import JSON

from dybot.tools.catalog import Binding, Upstream
from dybot.tools.mcp_contract import validate_upstream
from dybot.plugin_management.drafts import PluginDraftConflict, package_path
from dybot.plugin_management.releases import PluginRelease
from dybot.plugin_management.project_data.research_answers import DataScope, ResearchAnswers
from dybot.runtime.store import Base


class PluginEndpoint(Base):
    __tablename__ = "plugin_release_endpoints"
    __table_args__ = (
        ForeignKeyConstraint(["binding_id", "username"], ["mcp_private_upstreams.binding_id", "mcp_private_upstreams.username"]),
        ForeignKeyConstraint(["release_scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"]),
        UniqueConstraint("endpoint"),
    )
    binding_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    version: Mapped[str] = mapped_column(String(80), primary_key=True)
    release_scope_id: Mapped[str] = mapped_column(String(80))
    access_scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"))
    endpoint: Mapped[str] = mapped_column(String(500))
    token_ref: Mapped[str] = mapped_column(String(128))
    tool_schema_digest: Mapped[str | None] = mapped_column(String(64))
    collection_fields: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    resource_schema_digest: Mapped[str | None] = mapped_column(String(64))
    collection_resources: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    resource_catalog: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class PluginSelection(Base):
    __tablename__ = "plugin_release_selections"
    __table_args__ = (ForeignKeyConstraint(
        ["release_scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"],
    ),)
    binding_id: Mapped[str] = mapped_column(ForeignKey("mcp_environment_bindings.id"), primary_key=True)
    release_scope_id: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(80))
    sequence: Mapped[int]


class PluginHostCheck(Base):
    __tablename__ = "plugin_host_checks"
    __table_args__ = (ForeignKeyConstraint(
        ["binding_id", "username"], ["mcp_private_upstreams.binding_id", "mcp_private_upstreams.username"],
    ),)
    binding_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    username: Mapped[str] = mapped_column(String(80), primary_key=True)
    sequence: Mapped[int] = mapped_column(primary_key=True)
    binding_revision: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))


def verify_installed_files(package, root):
    with ZipFile(BytesIO(package)) as archive:
        names = set(archive.namelist())
        if ".codex-plugin/plugin.json" not in names:
            raise ValueError("Published archive lacks a Codex plugin manifest")
        for name in names:
            path = root
            for part in package_path(name).split("/"):
                path = path / part
                metadata = path.lstat()
                if path.is_symlink() or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError(f"Installed plugin path is redirected: {name}")
            expected = archive.getinfo(name)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != expected.file_size:
                raise ValueError(f"Installed plugin file does not match: {name}")
            with path.open("rb") as source:
                if source.read(expected.file_size + 1) != archive.read(expected):
                    raise ValueError(f"Installed plugin file does not match: {name}")
        for directory in ("skills", "hooks"):
            folder = root / directory
            if folder.is_symlink() or folder.is_junction():
                raise ValueError(f"Installed plugin directory is redirected: {directory}")
            for path in folder.rglob("*"):
                if path.is_symlink() or path.is_junction() or (
                    not path.is_dir() and path.relative_to(root).as_posix() not in names
                ):
                    raise ValueError(f"Unexpected installed skill or hook entry: {path.relative_to(root)}")
        return len(names)


class PluginDeployments:
    def __init__(self, engine):
        self.engine = engine

    @staticmethod
    def _lock_binding(db, binding_id):
        binding = db.scalar(update(Binding).where(Binding.id == binding_id).values(
            revision=Binding.revision,
        ).returning(Binding))
        if binding is None:
            raise ValueError("MCP binding not found")
        return binding

    def register(self, binding_id, username, version, release_scope_id, access_scope_id, endpoint, token_ref,
                 package_sha256):
        validate_upstream(endpoint, token_ref)
        with Session(self.engine) as db, db.begin():
            binding = self._lock_binding(db, binding_id)
            release = db.get(PluginRelease, (release_scope_id, version))
            access = ResearchAnswers._access(db, access_scope_id, username, binding.environment_id)
            if (release is None or release.sha256 != package_sha256 or access is None
                    or access.project != db.get(DataScope, release_scope_id).project
                    or db.get(Upstream, (binding_id, username)) is None):
                raise ValueError("Expected a matching release digest, project scope and private binding")
            prior = db.get(PluginEndpoint, (binding_id, username, version))
            values = {"release_scope_id": release_scope_id, "access_scope_id": access_scope_id,
                      "endpoint": endpoint, "token_ref": token_ref}
            if prior is None:
                db.add(PluginEndpoint(binding_id=binding_id, username=username, version=version, **values))
            elif any(getattr(prior, key) != value for key, value in values.items()):
                raise PluginDraftConflict("Release endpoint already registered with different settings")

    def activate(self, binding_id, release_scope_id, version, expected_sequence):
        with Session(self.engine) as db, db.begin():
            self._lock_binding(db, binding_id)
            pointer = db.get(PluginSelection, binding_id)
            if (pointer.sequence if pointer else 0) != expected_sequence:
                raise PluginDraftConflict("Plugin selection changed")
            endpoint = db.scalar(select(PluginEndpoint.binding_id).where(
                PluginEndpoint.binding_id == binding_id, PluginEndpoint.version == version,
                PluginEndpoint.release_scope_id == release_scope_id,
            ).limit(1))
            if endpoint is None:
                raise ValueError("Release has no registered endpoint for this environment")
            if pointer is None:
                pointer = PluginSelection(binding_id=binding_id)
                db.add(pointer)
            pointer.release_scope_id = release_scope_id
            pointer.version = version
            pointer.sequence = expected_sequence + 1
            return {"version": version, "sequence": pointer.sequence}

    def resolve(self, username, binding_id, pinned_version=None):
        with Session(self.engine) as db:
            pointer = db.get(PluginSelection, binding_id)
            if pointer is None:
                return False, None
            binding = db.get(Binding, binding_id)
            route = self.authorized_endpoint(db, binding, username, pointer, pinned_version)
            if not binding.enabled or route is None:
                return True, None
            return True, (binding, route)

    @staticmethod
    def authorized_endpoint(db, binding, username, pointer, pinned_version=None):
        route = db.get(PluginEndpoint, (binding.id, username, pinned_version or pointer.version))
        if (route is None or (pinned_version is None and route.release_scope_id != pointer.release_scope_id)
                or ResearchAnswers._access(db, route.access_scope_id, username, binding.environment_id) is None):
            return None
        return route

    def status(self, username, binding_id):
        with Session(self.engine) as db:
            pointer = db.get(PluginSelection, binding_id)
            binding = db.get(Binding, binding_id)
            if pointer is None or binding is None or self.authorized_endpoint(db, binding, username, pointer) is None:
                return None
            release = db.get(PluginRelease, (pointer.release_scope_id, pointer.version))
            check = db.get(PluginHostCheck, (binding_id, username, pointer.sequence))
            verified = bool(check and check.sha256 == release.sha256 and check.binding_revision == binding.revision)
            return {"version": pointer.version, "sha256": release.sha256, "sequence": pointer.sequence,
                    "enabled": binding.enabled, "host_verified": verified}

    def verify_host(self, binding_id, username, expected_sequence, installed_directory):
        failure = None
        with Session(self.engine) as db, db.begin():
            binding = self._lock_binding(db, binding_id)
            pointer = db.get(PluginSelection, binding_id)
            if not binding.enabled or pointer is None or pointer.sequence != expected_sequence:
                raise PluginDraftConflict("Plugin selection or binding changed")
            if self.authorized_endpoint(db, binding, username, pointer) is None:
                raise ValueError("No authorized plugin endpoint for this account")
            release = db.get(PluginRelease, (pointer.release_scope_id, pointer.version))
            check = db.get(PluginHostCheck, (binding_id, username, pointer.sequence))
            try:
                if sha256(release.content).hexdigest() != release.sha256:
                    raise ValueError("Published package failed digest verification")
                root = installed_directory.resolve(strict=True)
                count = verify_installed_files(release.content, root)
            except (ValueError, OSError, BadZipFile) as exc:
                failure = exc
                if check is not None:
                    db.delete(check)
            else:
                if check is None:
                    check = PluginHostCheck(binding_id=binding_id, username=username, sequence=pointer.sequence)
                    db.add(check)
                check.binding_revision = binding.revision
                check.sha256 = release.sha256
                return {"version": release.version, "sha256": release.sha256, "sequence": pointer.sequence, "files": count}
        raise ValueError(str(failure)) from failure
