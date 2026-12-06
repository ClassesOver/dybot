"""Preview and confirm recovery from an indexed, signed workspace backup."""

from hashlib import sha256
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, JSON, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.project_data.project_memory import MemoryFile, MemoryRevision
from dybot.project_data.research_answers import AnswerRevision, DataScope, ResearchAnswers, lock_data_scope
from dybot.project_data.research_definition import TemplateDefinition
from dybot.project_data.research_templates import ResearchRevision
from dybot.project_data.research_workbooks import WorkbookExport
from dybot.runtime.store import Base
from dybot.workspace.backup import BackupConflict, BackupEvent, SignedEntry, encode_manifest, queue_backup


class RestoreBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[SignedEntry] = Field(min_length=1, max_length=100)


class RestorePreview(Base):
    __tablename__ = "workspace_restore_previews"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    scope_id: Mapped[str] = mapped_column(ForeignKey("plugin_data_scopes.id"))
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    digest: Mapped[str] = mapped_column(String(64))
    base_revision: Mapped[int]
    result: Mapped[dict | None] = mapped_column(JSON)
    batch_bases: Mapped[dict | None] = mapped_column(JSON)


class WorkspaceRestore:
    def __init__(self, engine):
        self.engine = engine

    def recover_workbook_export(self, scope_id, entry, public_key):
        if "\x00" in scope_id:
            raise BackupConflict("Restore the data scope first")
        with Session(self.engine) as db, db.begin():
            scope = lock_data_scope(db, scope_id)
            if scope is None:
                raise BackupConflict("Restore the data scope first")
            event = self._source(db, scope, entry, public_key)
            if event.manifest["kind"] != "workbook_export":
                raise BackupConflict("Select a workbook export backup entry")
            record = event.manifest["record"]
            answer = db.get(AnswerRevision, (scope_id, record["answer_id"], record["revision"]))
            if answer is None or db.get(ResearchRevision, (answer.template_id, answer.template_revision)) is None:
                raise BackupConflict("Restore the original answer and template revision first")
            existing = db.get(WorkbookExport, record["id"])
            if existing is None:
                db.add(WorkbookExport(scope_id=scope_id, **record))
            elif existing.scope_id != scope_id or existing.backup_record() != record:
                raise BackupConflict("Workbook export ID conflicts with an existing registration")
            return record

    @staticmethod
    def _source(db, scope, entry, public_key):
        try:
            key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        except ValueError as exc:
            raise BackupConflict("Backup signature could not be verified") from exc
        entry.verify(key)
        manifest = entry.manifest.copy()
        manifest.pop("runner_id", None)
        if (manifest.get("scope_id"), manifest.get("project"), manifest.get("environment_id")) != (
                scope.id, scope.project, scope.environment_id):
            raise BackupConflict("Backup belongs to a different data scope")
        event = db.get(BackupEvent, (scope.id, manifest.get("sequence")))
        if event is None or encode_manifest(event.manifest) != encode_manifest(manifest):
            raise BackupConflict("Backup is not indexed for this scope")
        return event

    @staticmethod
    def _inspect(db, scope, event):
        manifest = event.manifest
        source = manifest["record"]
        if manifest["kind"] == "answer":
            current = ResearchAnswers._revision(db, scope.id, source["answer_id"])
            if current is None or (current.template_id, current.template_revision) != (
                    source["template_id"], source["template_revision"]):
                raise BackupConflict("Answer or its pinned template is unavailable")
            snapshot = db.get(ResearchRevision, (current.template_id, current.template_revision))
            if snapshot is None or encode_manifest(snapshot.definition) != encode_manifest(manifest["template"]):
                raise BackupConflict("Backup template no longer matches its indexed revision")
            definition = TemplateDefinition.model_validate(snapshot.definition)
            attachments = ResearchAnswers._validate_items(db, scope.id, source["items"], definition,
                                                          source["status"] == "confirmed")
            if attachments != manifest["attachments"]:
                raise BackupConflict("Backup attachments do not match their indexed contents")
            return current, None
        if manifest["kind"] == "memory":
            file = db.get(MemoryFile, (scope.id, source["filename"]))
            current = db.get(MemoryRevision, (scope.id, file.filename, file.latest)) if file and file.latest else None
            if current is None or sha256(source["content"].encode()).hexdigest() != source["sha256"]:
                raise BackupConflict("Memory file or backup content is unavailable")
            return current, file
        raise BackupConflict("Select an answer or memory backup entry")

    def preview(self, username, scope_id, entry, public_key, *, environment_id=None):
        if "\x00" in scope_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db, db.begin():
            scope = ResearchAnswers._access(db, scope_id, username, environment_id, restore=True, lock=True)
            if scope is None:
                return None
            event = self._source(db, scope, entry, public_key)
            current, _ = self._inspect(db, scope, event)
            ticket = RestorePreview(id=uuid4().hex, scope_id=scope.id, username=username,
                                    digest=entry.sha256, base_revision=current.revision)
            db.add(ticket)
            return {"preview_id": ticket.id, "sha256": ticket.digest, "base_revision": ticket.base_revision,
                    "backup_sequence": event.sequence, "kind": event.manifest["kind"],
                    "current": current.public(), "backup": event.manifest["record"]}

    def confirm(self, username, scope_id, preview_id, entry, public_key, *, environment_id=None):
        if "\x00" in scope_id or "\x00" in preview_id or (environment_id is not None and "\x00" in environment_id):
            return None
        with Session(self.engine) as db, db.begin():
            scope = ResearchAnswers._access(db, scope_id, username, environment_id, restore=True, lock=True)
            if scope is None:
                return None
            ticket = db.get(RestorePreview, preview_id)
            if ticket is None or ticket.scope_id != scope_id or ticket.username != username or ticket.batch_bases is not None:
                return None
            event = self._source(db, scope, entry, public_key)
            if ticket.digest != entry.sha256:
                raise BackupConflict("Backup differs from the preview")
            if ticket.result is not None:
                return ticket.result
            current, file = self._inspect(db, scope, event)
            if current.revision != ticket.base_revision:
                raise BackupConflict("Current revision changed after the restore preview")
            ticket.result = self._restore(db, scope, username, ticket.digest, event, current, file)
            return ticket.result

    @staticmethod
    def _restore(db, scope, username, digest, event, current, file):
        if current.revision >= 2147483647:
            raise BackupConflict("Revision limit reached")
        source = event.manifest["record"]
        common = {"scope_id": scope.id, "revision": current.revision + 1, "username": username,
                  "request_id": uuid4().hex, "request_digest": digest, "restored_from": event.sequence}
        if file is None:
            item = AnswerRevision(**common, answer_id=current.answer_id, template_id=current.template_id,
                                  template_revision=current.template_revision, status=source["status"], items=source["items"])
            record = {**item.public(), "request_digest": digest}
        else:
            last = db.scalar(select(MemoryRevision.sequence).where(MemoryRevision.scope_id == scope.id)
                             .order_by(MemoryRevision.sequence.desc()).limit(1))
            item = MemoryRevision(**common, filename=file.filename, sequence=last + 1,
                                  parent_revision=file.latest, content=source["content"], sha256=source["sha256"])
            file.latest = item.revision
            record = item.public()
        db.add(item)
        queue_backup(db, scope, event.manifest["kind"], record, event.manifest["attachments"],
                     event.manifest.get("template"))
        return item.public()

    def restore_batch(self, username, scope_id, batch, public_key, *, preview_id=None):
        if "\x00" in scope_id or (preview_id is not None and "\x00" in preview_id):
            return None
        digest = sha256(encode_manifest(sorted(entry.sha256 for entry in batch.entries))).hexdigest()
        with Session(self.engine) as db, db.begin():
            scope = ResearchAnswers._access(db, scope_id, username, None, restore=True, lock=True)
            if scope is None:
                return None
            if preview_id is not None:
                ticket = db.get(RestorePreview, preview_id)
                if (ticket is None or ticket.scope_id != scope_id or ticket.username != username
                        or ticket.batch_bases is None):
                    return None
                if ticket.digest != digest:
                    raise BackupConflict("Backup entries differ from the preview")

            events = sorted((self._source(db, scope, entry, public_key) for entry in batch.entries),
                            key=lambda event: event.sequence)
            if preview_id is not None and ticket.result is not None:
                return ticket.result
            records = [(event, *self._inspect(db, scope, event)) for event in events]
            targets = {(event.manifest["kind"], file.filename if file is not None else current.answer_id)
                       for event, current, file in records}
            if len(targets) != len(records):
                raise BackupConflict("Select one backup revision per answer or memory file")
            bases = {str(event.sequence): current.revision for event, current, _ in records}
            if preview_id is None:
                ticket = RestorePreview(id=uuid4().hex, scope_id=scope_id, username=username, digest=digest,
                                        base_revision=0, batch_bases=bases)
                db.add(ticket)
                return {"preview_id": ticket.id, "sha256": digest, "entries": [
                    {"backup_sequence": event.sequence, "kind": event.manifest["kind"],
                     "current": current.public(), "backup": event.manifest["record"]}
                    for event, current, _ in records
                ]}
            if bases != ticket.batch_bases:
                raise BackupConflict("A current revision changed after the restore preview")
            ticket.result = {"entries": [
                self._restore(db, scope, username, digest, event, current, file) for event, current, file in records
            ]}
            return ticket.result
