"""Publish transactional workspace backup entries to their assigned Runner."""

from hashlib import sha256
from hmac import compare_digest

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import ForeignKey, JSON, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.artifacts import ArtifactIntegrityError, Blob
from dybot.runtime.store import Base
from dybot.testbot.reports import canonical


class BackupEvent(Base):
    __tablename__ = "workspace_backup_events"
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    sequence: Mapped[int] = mapped_column(primary_key=True)
    manifest: Mapped[dict] = mapped_column(JSON)


class BackupRunner(Base):
    __tablename__ = "workspace_backup_runners"
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"), primary_key=True)
    runner_id: Mapped[str] = mapped_column(String(80))
    token_digest: Mapped[str] = mapped_column(String(64), unique=True)
    acknowledged: Mapped[int]
    enabled: Mapped[bool] = mapped_column(server_default="true")


def encode_manifest(manifest):
    return canonical(manifest).encode("utf-8")


def queue_backup(db, scope, kind, record, attachments=None, template=None):
    """Append while the caller holds the scope's write lock."""
    last = db.scalar(select(BackupEvent.sequence).where(BackupEvent.scope_id == scope.id)
                     .order_by(BackupEvent.sequence.desc()).limit(1))
    sequence = (last or 0) + 1
    manifest = {
        "format": 1, "scope_id": scope.id, "project": scope.project, "environment_id": scope.environment_id,
        "sequence": sequence, "kind": kind, "record": record, "attachments": attachments or {},
    }
    if template is not None:
        manifest["template"] = template
    db.add(BackupEvent(scope_id=scope.id, sequence=sequence, manifest=manifest))


class BackupConflict(ValueError):
    pass


class SignedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: dict[str, JsonValue]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    signature: str = Field(pattern=r"^[0-9a-f]{128}$")

    def verify(self, public_key):
        data = encode_manifest(self.manifest)
        try:
            public_key.verify(bytes.fromhex(self.signature), data)
        except InvalidSignature as exc:
            raise BackupConflict("Backup signature could not be verified") from exc
        if sha256(data).hexdigest() != self.sha256:
            raise BackupConflict("Backup manifest digest does not match")


class WorkspaceBackups:
    def __init__(self, engine):
        self.engine = engine

    def rebuild_index(self, scope_id, root, verify_key):
        from dybot.project_data.research_answers import DataScope, ResearchAnswers, lock_data_scope
        from dybot.project_data.research_templates import keys

        keys.validate_python(scope_id)
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(verify_key))
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            # Lock the Runner row so acknowledgements cannot advance during index repair.
            runner = db.scalar(update(BackupRunner).where(BackupRunner.scope_id == scope_id).values(
                acknowledged=BackupRunner.acknowledged,
            ).returning(BackupRunner))
            if scope is None or runner is None:
                raise BackupConflict("Restore the data scope and Runner registration first")
            directory = root / runner.runner_id / scope_id
            if root.is_symlink() or (root / runner.runner_id).is_symlink() or directory.is_symlink():
                raise BackupConflict("Workspace backup directory cannot be a symlink")
            paths = sorted(
                path for path in directory.glob("*.json")
                if path.stem.isascii() and path.stem.isdecimal() and not path.is_symlink()
            )
            if not paths:
                raise BackupConflict("No signed entries found in the registered Runner workspace")
            blobs_dir = directory / "blobs"
            if blobs_dir.is_symlink():
                raise BackupConflict("Workspace backup blobs directory cannot be a symlink")
            indexed = set(db.scalars(select(BackupEvent.sequence).where(BackupEvent.scope_id == scope_id)))
            checked_blobs = set()
            added = 0
            for sequence, path in enumerate(paths, 1):
                if path.is_symlink():
                    raise BackupConflict("Workspace backup entry cannot be a symlink")
                entry = SignedEntry.model_validate_json(path.read_bytes())
                entry.verify(key)
                manifest = entry.manifest.copy()
                runner_id = manifest.pop("runner_id", None)
                if (manifest.get("scope_id"), manifest.get("project"), manifest.get("environment_id"), runner_id) != (
                    scope_id, scope.project, scope.environment_id, runner.runner_id,
                ):
                    raise BackupConflict("Backup belongs to a different scope or Runner")
                if (path.name != f"{sequence:012d}.json" or manifest.get("sequence") != sequence
                        or manifest.get("format") != 1):
                    raise BackupConflict("Workspace backup entries must form a continuous sequence")
                for artifact_id, reference in manifest["attachments"].items():
                    row = ResearchAnswers._artifact(db, scope_id, artifact_id)
                    if row is None or reference != {"name": row[0].name, "sha256": row[0].sha256, "size": len(row[1])}:
                        raise BackupConflict("Backup attachment differs from its restored center record")
                    digest = row[0].sha256
                    if digest not in checked_blobs:
                        blob_path = blobs_dir / digest
                        if blob_path.is_symlink():
                            raise BackupConflict("Workspace backup attachment cannot be a symlink")
                        with blob_path.open("rb") as blob:
                            if blob.read(len(row[1]) + 1) != row[1]:
                                raise BackupConflict("Workspace backup attachment failed integrity verification")
                        checked_blobs.add(digest)
                if sequence in indexed:
                    event = db.get(BackupEvent, (scope_id, sequence))
                    if encode_manifest(event.manifest) != encode_manifest(manifest):
                        raise BackupConflict("Backup conflicts with an existing index entry")
                else:
                    db.add(BackupEvent(scope_id=scope_id, sequence=sequence, manifest=manifest))
                    indexed.add(sequence)
                    added += 1
            latest = max(indexed)
            if min(indexed) != 1 or len(indexed) != latest or runner.acknowledged > latest:
                raise BackupConflict("Rebuilt index has a sequence gap")
            return {"added": added, "latest": latest, "acknowledged": runner.acknowledged}

    def backfill(self, scope_id):
        if not isinstance(scope_id, str) or "\x00" in scope_id:
            raise ValueError("Unknown data scope")
        from dybot.project_data.project_memory import MemoryRevision
        from dybot.project_data.research_answers import (
            AnswerRevision, DataScope, ResearchAnswers, ScopeArtifact, lock_data_scope,
        )
        from dybot.project_data.research_definition import TemplateDefinition
        from dybot.project_data.research_templates import ResearchRevision
        from dybot.project_data.research_workbooks import WorkbookExport

        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None:
                raise ValueError("Unknown data scope")
            manifest = BackupEvent.manifest
            record = manifest["record"]
            indexed = {tuple(row) for row in db.execute(select(
                manifest["kind"].as_string(), record["id"].as_string(), record["answer_id"].as_string(),
                record["filename"].as_string(), record["revision"].as_integer(),
            ).where(BackupEvent.scope_id == scope_id))}
            added = {"attachment": 0, "answer": 0, "memory": 0, "workbook_export": 0}

            for artifact in db.scalars(select(ScopeArtifact).where(ScopeArtifact.scope_id == scope_id)
                                       .order_by(ScopeArtifact.id)):
                if ("attachment", artifact.id, None, None, None) in indexed:
                    continue
                row = ResearchAnswers._artifact(db, scope_id, artifact.id)
                if row is None:
                    raise ArtifactIntegrityError("Historical attachment is missing its blob")
                queue_backup(db, scope, "attachment", {"id": artifact.id}, {
                    artifact.id: {"name": artifact.name, "sha256": artifact.sha256, "size": len(row[1])},
                })
                added["attachment"] += 1

            for answer in db.scalars(select(AnswerRevision).where(AnswerRevision.scope_id == scope_id)
                                     .order_by(AnswerRevision.answer_id, AnswerRevision.revision)):
                if ("answer", None, answer.answer_id, None, answer.revision) in indexed:
                    continue
                snapshot = db.get(ResearchRevision, (answer.template_id, answer.template_revision))
                if snapshot is None:
                    raise ArtifactIntegrityError("Historical answer is missing its template revision")
                definition = TemplateDefinition.model_validate(snapshot.definition)
                attachments = ResearchAnswers._validate_items(db, scope_id, answer.items, definition, False)
                queue_backup(db, scope, "answer", {**answer.public(), "request_digest": answer.request_digest},
                             attachments, snapshot.definition)
                added["answer"] += 1

            for memory in db.scalars(select(MemoryRevision).where(MemoryRevision.scope_id == scope_id)
                                     .order_by(MemoryRevision.sequence)):
                if ("memory", None, None, memory.filename, memory.revision) in indexed:
                    continue
                if sha256(memory.content.encode("utf-8")).hexdigest() != memory.sha256:
                    raise ArtifactIntegrityError("Historical memory failed integrity verification")
                queue_backup(db, scope, "memory", memory.public())
                added["memory"] += 1
            for export in db.scalars(select(WorkbookExport).where(WorkbookExport.scope_id == scope_id)
                                     .order_by(WorkbookExport.id)):
                if ("workbook_export", export.id, export.answer_id, None, export.revision) not in indexed:
                    queue_backup(db, scope, "workbook_export", export.backup_record())
                    added["workbook_export"] += 1
            return added

    def register(self, scope_id, runner_id, token):
        if not isinstance(scope_id, str) or "\x00" in scope_id:
            raise ValueError("Unknown data scope")
        from dybot.project_data.research_answers import DataScope, lock_data_scope
        from dybot.project_data.research_templates import keys

        keys.validate_python(runner_id)
        if len(token) < 32:
            raise ValueError("Runner credential must contain at least 32 characters")
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None:
                raise ValueError("Unknown data scope")
            runner = db.get(BackupRunner, scope_id)
            digest = sha256(token.encode()).hexdigest()
            if runner is None:
                db.add(BackupRunner(scope_id=scope_id, runner_id=runner_id, token_digest=digest, acknowledged=0))
            else:
                if runner.runner_id != runner_id:
                    runner.acknowledged = 0
                runner.runner_id = runner_id
                runner.token_digest = digest
                runner.enabled = True

    def revoke(self, scope_id, runner_id):
        if not isinstance(scope_id, str) or not isinstance(runner_id, str) or "\x00" in scope_id or "\x00" in runner_id:
            return False
        with Session(self.engine) as db, db.begin():
            return db.scalar(update(BackupRunner).where(
                BackupRunner.scope_id == scope_id, BackupRunner.runner_id == runner_id,
            ).values(enabled=False).returning(BackupRunner.runner_id)) is not None

    def status(self, username, scope_id, *, environment_id=None):
        from dybot.project_data.research_answers import ResearchAnswers

        with Session(self.engine) as db:
            scope = ResearchAnswers._access(db, scope_id, username, environment_id)
            if scope is None:
                return None
            latest = db.scalar(
                select(BackupEvent.sequence).where(BackupEvent.scope_id == scope_id)
                .order_by(BackupEvent.sequence.desc()).limit(1)
            ) or 0
            runner = db.get(BackupRunner, scope_id)
            events = db.scalars(
                select(BackupEvent).where(BackupEvent.scope_id == scope_id)
                .order_by(BackupEvent.sequence.desc()).limit(25)
            ).all()
            return {
                "scope_id": scope.id,
                "project": scope.project,
                "environment_id": scope.environment_id,
                "latest_sequence": latest,
                "runner": {
                    "runner_id": runner.runner_id,
                    "acknowledged": runner.acknowledged,
                    "enabled": runner.enabled,
                } if runner else None,
                "recent_events": [{
                    "sequence": event.sequence,
                    "kind": event.manifest["kind"],
                    "record_id": (
                        event.manifest["record"].get("answer_id")
                        or event.manifest["record"].get("filename")
                        or event.manifest["record"].get("id")
                    ),
                    "revision": event.manifest["record"].get("revision"),
                } for event in events],
            }

    @staticmethod
    def _authorized(db, scope_id, token):
        if "\x00" in scope_id:
            return None
        runner = db.get(BackupRunner, scope_id)
        if runner is None or not runner.enabled or not compare_digest(
            runner.token_digest, sha256(token.encode()).hexdigest()
        ):
            return None
        return runner

    def next(self, scope_id, token, signing_key):
        with Session(self.engine) as db:
            runner = self._authorized(db, scope_id, token)
            if runner is None:
                return None
            if runner.acknowledged >= 2147483647:
                return {"acknowledged": runner.acknowledged, "entry": None}
            event = db.get(BackupEvent, (scope_id, runner.acknowledged + 1))
            if event is None:
                return {"acknowledged": runner.acknowledged, "entry": None}
            manifest = {**event.manifest, "runner_id": runner.runner_id}
            data = encode_manifest(manifest)
            key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(signing_key))
            return {"acknowledged": runner.acknowledged, "entry": {
                "manifest": manifest, "sha256": sha256(data).hexdigest(), "signature": key.sign(data).hex(),
            }}

    def blob(self, scope_id, sequence, digest, token):
        if "\x00" in scope_id or "\x00" in digest or not 1 <= sequence <= 2147483647:
            return None
        with Session(self.engine) as db:
            if self._authorized(db, scope_id, token) is None:
                return None
            event = db.get(BackupEvent, (scope_id, sequence))
            if event is None or not any(item["sha256"] == digest for item in event.manifest["attachments"].values()):
                return None
            blob = db.get(Blob, digest)
            if blob is None or sha256(blob.content).hexdigest() != digest:
                raise ArtifactIntegrityError("Backup artifact failed integrity verification")
            return blob.content

    def acknowledge(self, scope_id, sequence, digest, token):
        if "\x00" in scope_id:
            return None
        with Session(self.engine) as db, db.begin():
            token_digest = sha256(token.encode()).hexdigest()
            runner = db.scalar(update(BackupRunner).where(
                BackupRunner.scope_id == scope_id, BackupRunner.token_digest == token_digest,
                BackupRunner.enabled.is_(True),
            ).values(acknowledged=BackupRunner.acknowledged).returning(BackupRunner))
            if runner is None:
                return None
            if not 1 <= sequence <= 2147483647:
                raise BackupConflict("Backup sequence is not available for acknowledgement")
            event = db.get(BackupEvent, (scope_id, sequence))
            if event is None or sequence > runner.acknowledged + 1:
                raise BackupConflict("Backup sequence is not available for acknowledgement")
            manifest = {**event.manifest, "runner_id": runner.runner_id}
            if not compare_digest(sha256(encode_manifest(manifest)).hexdigest(), digest):
                raise BackupConflict("Backup manifest digest does not match")
            runner.acknowledged = max(sequence, runner.acknowledged)
            return {"acknowledged": runner.acknowledged}
