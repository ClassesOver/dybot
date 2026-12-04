"""Version editable plugin snapshots imported from trusted Git checkouts."""

import difflib
import re
import subprocess
from hashlib import sha256
from pathlib import PurePosixPath, PureWindowsPath
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, ForeignKeyConstraint, JSON, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactIntegrityError
from dybot.plugin_management.project_data.research_answers import DataScope, ResearchAnswers, lock_data_scope
from dybot.plugin_management.project_data.research_templates import keys
from dybot.runtime.store import Base
from dybot.testbot.batches import fingerprint


class PluginBaseline(Base):
    __tablename__ = "plugin_git_baselines"
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    commit: Mapped[str] = mapped_column(String(64), primary_key=True)
    files: Mapped[dict] = mapped_column(JSON)


class PluginDraft(Base):
    __tablename__ = "plugin_drafts"
    __table_args__ = (ForeignKeyConstraint(
        ["scope_id", "commit"], ["plugin_git_baselines.scope_id", "plugin_git_baselines.commit"],
    ),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"))
    commit: Mapped[str] = mapped_column(String(64))
    latest: Mapped[int]


class PluginDraftRevision(Base):
    __tablename__ = "plugin_draft_revisions"
    draft_id: Mapped[str] = mapped_column(ForeignKey("plugin_drafts.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    files: Mapped[dict] = mapped_column(JSON)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    sha256: Mapped[str] = mapped_column(String(64))


class PluginDraftReleaseBase(Base):
    __tablename__ = "plugin_draft_release_bases"
    __table_args__ = (ForeignKeyConstraint(
        ["scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"],
    ),)
    draft_id: Mapped[str] = mapped_column(ForeignKey("plugin_drafts.id"), primary_key=True)
    scope_id: Mapped[str] = mapped_column(String(80))
    version: Mapped[str] = mapped_column(String(80))


class DraftChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, lt=2147483647)
    files: dict[str, str | None] = Field(min_length=1, max_length=500)


class PluginDraftConflict(ValueError):
    pass


def package_path(path):
    parts = path.split("/")
    if (len(path) > 240 or any(
            not part or part.casefold() in {".", "..", ".git"} or part.endswith((".", " "))
            or PureWindowsPath(part).is_reserved() or not re.fullmatch(r"[\w.()+ @-]+", part)
            for part in parts)):
        raise ValueError("Invalid plugin package path")
    return path


def validate_files(files):
    aliases = {path.casefold() for path in files}
    if len(aliases) != len(files) or any(
        parent.as_posix().casefold() in aliases for path in files
        for parent in PurePosixPath(path).parents
    ):
        raise ValueError("Package paths conflict")
    if sum(len(value.encode("utf-8")) for value in files.values()) > MAX_ARTIFACT_BYTES:
        raise ValueError("Plugin snapshot exceeds 8 MiB")


def file_diff(path, before, after):
    old_name = f"a/{path}" if before is not None else "/dev/null"
    new_name = f"b/{path}" if after is not None else "/dev/null"
    lines = list(difflib.unified_diff(
        (before or "").splitlines(keepends=True), (after or "").splitlines(keepends=True),
        fromfile=old_name, tofile=new_name,
    ))
    if not lines:
        return f"--- {old_name}\n+++ {new_name}\n"
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


def read_git_package(repo, commit, directory):
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", commit):
        raise ValueError("Expected a full Git commit ID")
    directory = "" if directory == "." else package_path(directory)

    def git(*args):
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=30)
        if result.returncode != 0:
            raise ValueError("Could not read the requested Git commit and package directory")
        return result.stdout

    if git("cat-file", "-t", commit).strip() != b"commit":
        raise ValueError("Git baseline must identify a commit")
    tree = commit + ":" + directory if directory else commit
    files = {}
    size = 0
    for entry in git("ls-tree", "-r", "-z", "-l", tree).split(b"\0")[:-1]:
        descriptor, name = entry.split(b"\t", 1)
        mode, kind, blob, length = descriptor.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("Plugin Git package must contain regular files")
        size += int(length)
        if size > MAX_ARTIFACT_BYTES:
            raise ValueError("Plugin snapshot exceeds 8 MiB")
        path = package_path(name.decode("utf-8"))
        content = git("cat-file", "blob", blob.decode("ascii")).decode("utf-8")
        if "\0" in content:
            raise ValueError("Plugin Git package must contain UTF-8 text files")
        files[path] = content
    if not files:
        raise ValueError("Git package is empty")
    validate_files(files)
    return files


def _authorized_draft(db, username, scope_id, draft_id):
    if ResearchAnswers._access(db, scope_id, username, None) is None:
        return None
    draft = db.get(PluginDraft, draft_id)
    return draft if draft is not None and draft.scope_id == scope_id else None


class PluginDrafts:
    def __init__(self, engine):
        self.engine = engine

    def import_baseline(self, scope_id, repo, commit, directory):
        keys.validate_python(scope_id)
        files = read_git_package(repo, commit, directory)
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None:
                raise ValueError("Data scope not found")
            prior = db.get(PluginBaseline, (scope_id, commit))
            if prior is None:
                db.add(PluginBaseline(scope_id=scope_id, commit=commit, files=files))
            elif prior.files != files:
                raise PluginDraftConflict("Git baseline already has a different snapshot")
        return {"commit": commit, "sha256": fingerprint(files), "files": len(files)}

    @staticmethod
    def _snapshot(db, draft, username, files, release=None):
        revision = PluginDraftRevision(draft_id=draft.id, revision=draft.latest, username=username,
                                       files=files, sha256=fingerprint(files))
        db.add(revision)
        return PluginDrafts._public(draft, revision, release)

    @staticmethod
    def _public(draft, revision, release=None):
        result = {"id": draft.id, "scope_id": draft.scope_id, "commit": draft.commit,
                  "revision": revision.revision, "username": revision.username,
                  "sha256": revision.sha256, "files": revision.files}
        if release is not None:
            result["base_release"] = release.version
        return result

    def create(self, username, scope_id, commit=None, *, version=None):
        from dybot.plugin_management.releases import PluginRelease, candidate_zip

        if (commit is None) == (version is None):
            raise ValueError("Select a Git commit or a release version")
        with Session(self.engine) as db, db.begin():
            if ResearchAnswers._access(db, scope_id, username, None, write=True, lock=True) is None:
                return None
            if version is None:
                base = db.get(PluginBaseline, (scope_id, commit))
                if base is None:
                    return None
                files = base.files
            else:
                release = db.get(PluginRelease, (scope_id, version))
                if release is None:
                    return None
                source = db.get(PluginDraft, release.draft_id)
                snapshot = db.get(PluginDraftRevision, (release.draft_id, release.revision))
                if (source is None or source.scope_id != scope_id or snapshot is None
                        or sha256(release.content).hexdigest() != release.sha256
                        or candidate_zip(snapshot.files) != release.content):
                    raise ArtifactIntegrityError("Release bytes do not match the published draft snapshot")
                commit, files = source.commit, snapshot.files
            draft = PluginDraft(id=uuid4().hex, scope_id=scope_id, commit=commit, latest=1)
            db.add(draft)
            db.flush()
            origin = None
            if version is not None:
                origin = PluginDraftReleaseBase(draft_id=draft.id, scope_id=scope_id, version=version)
                db.add(origin)
            return self._snapshot(db, draft, username, files, origin)

    def read(self, username, scope_id, draft_id, revision, *, diff=False):
        if revision is not None and not 1 <= revision <= 2147483647:
            return None
        with Session(self.engine) as db:
            draft = _authorized_draft(db, username, scope_id, draft_id)
            if draft is None:
                return None
            current = db.get(PluginDraftRevision, (draft.id, draft.latest if revision is None else revision))
            if current is None:
                return None
            origin = db.get(PluginDraftReleaseBase, draft.id)
            result = self._public(draft, current, origin)
            if diff:
                base = db.get(PluginDraftRevision, (draft.id, 1)).files
                result["diff"] = {
                    path: file_diff(path, base.get(path), current.files.get(path))
                    for path in sorted(base.keys() | current.files.keys()) if base.get(path) != current.files.get(path)
                }
            return result

    def save(self, username, scope_id, draft_id, change):
        for path, value in change.files.items():
            package_path(path)
            if value is not None and "\0" in value:
                raise ValueError("Plugin source must be text")
        with Session(self.engine) as db, db.begin():
            if ResearchAnswers._access(db, scope_id, username, None, write=True, lock=True) is None:
                return None
            draft = db.get(PluginDraft, draft_id)
            if draft is None or draft.scope_id != scope_id:
                return None
            if draft.latest != change.expected_revision:
                raise PluginDraftConflict("Plugin draft revision changed")
            files = dict(db.get(PluginDraftRevision, (draft_id, draft.latest)).files)
            for path, value in change.files.items():
                if value is None:
                    files.pop(path, None)
                else:
                    files[path] = value
            validate_files(files)
            draft.latest += 1
            return self._snapshot(db, draft, username, files, db.get(PluginDraftReleaseBase, draft.id))
