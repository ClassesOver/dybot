import os

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import ArtifactIntegrityError, Blob
from dybot.plugin_management.workspace.backup_runner import sync_next
from dybot.plugin_management.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.plugin_management.project_data.research_answers import AnswerChange, ResearchAnswers
from dybot.plugin_management.project_data.research_definition import TemplateDefinition
from dybot.plugin_management.project_data.research_templates import ResearchTemplates
from dybot.plugin_management.project_data.research_workbooks import WorkbookExport
from dybot.runtime.store import Store
from dybot.plugin_management.workspace.backup import BackupConflict, BackupEvent, SignedEntry, WorkspaceBackups
from dybot.plugin_management.workspace.restore import RestoreBatch, WorkspaceRestore
import dybot.plugin_management.workspace.restore as restore_module


def test_backup_retries_after_local_commit_and_checks_runner_scope(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'backups.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DYBOT_BACKUP_SIGNING_KEY", key.private_bytes_raw().hex())
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.add_environment("b", "B", "https://odoo.example", "b", "odoo", "PASSWORD")
    store.add_user("alice", "test-password")
    store.grant_environment("alice", "a")
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.register_scope("scope-b", "project-b", "b")
    answers.grant("scope-a", "alice", True)
    upload = answers.upload("alice", "scope-a", "attachment.xlsx", b"attachment")
    memory = ProjectMemory(store.engine)
    memory.register_file("scope-a", "notes.md")
    change = MemoryChange(request_id="write", expected_revision=0, expected_content=None, content="Notes", confirmed=True)
    memory.save("alice", "scope-a", "notes.md", change)
    memory.save("alice", "scope-a", "notes.md", change)

    credential = "a" * 48
    backups = WorkspaceBackups(store.engine)
    backups.register("scope-a", "runner-a", credential)
    backups.register("scope-b", "runner-b", "b" * 48)
    with TestClient(create_app(store), base_url="https://testserver",
                    headers={"Authorization": f"Bearer {credential}"}) as client:
        base = "/api/workspace-backups/scope-a"
        assert client.get("/api/workspace-backups/scope-b/next").status_code == 404
        assert client.post(f"{base}/2/ack", json={"sha256": "0" * 64}).status_code == 409
        first = client.get(f"{base}/next").json()["entry"]
        assert first["manifest"]["kind"] == "attachment"

        class InterruptedClient:
            def get(self, path):
                return client.get(path)

            def post(self, path, **kwargs):
                raise httpx.ReadTimeout("Connection interrupted before acknowledgement")

        root = tmp_path / "workspace"
        with pytest.raises(httpx.ReadTimeout):
            sync_next(InterruptedClient(), root, "scope-a", "runner-a", key.public_key())
        assert client.get(f"{base}/next").json()["acknowledged"] == 0
        blob = root / "runner-a" / "scope-a" / "blobs" / upload["sha256"]
        assert blob.read_bytes() == b"attachment"
        with monkeypatch.context() as patch:
            original_get = client.get

            def reject_duplicate_download(path):
                assert "/blobs/" not in path
                return original_get(path)

            patch.setattr(client, "get", reject_duplicate_download)
            assert sync_next(client, root, "scope-a", "runner-a", key.public_key()) == 1
        assert sync_next(client, root, "scope-a", "runner-a", key.public_key()) == 2
        assert sync_next(client, root, "scope-a", "runner-a", key.public_key()) is None
        assert client.post(f"{base}/1/ack", json={"sha256": first["sha256"]}).json() == {"acknowledged": 2}

        entry_path = root / "runner-a" / "scope-a" / "000000000002.json"
        original_entry = entry_path.read_bytes()
        entry = SignedEntry.model_validate_json(original_entry)
        public_key = key.public_key().public_bytes_raw().hex()
        with Session(store.engine) as db, db.begin():
            db.execute(delete(BackupEvent).where(BackupEvent.scope_id == "scope-a"))

        with pytest.raises(BackupConflict, match="different scope or Runner"):
            foreign = root / "runner-b" / "scope-b"
            foreign.mkdir(parents=True)
            (foreign / "000000000001.json").write_bytes(entry_path.with_stem("000000000001").read_bytes())
            backups.rebuild_index("scope-b", root, public_key)

        entry_path.write_text(entry.model_copy(update={"signature": "0" * 128}).model_dump_json(), encoding="utf-8")
        with pytest.raises(BackupConflict, match="signature"):
            backups.rebuild_index("scope-a", root, public_key)
        with Session(store.engine) as db:
            assert db.scalars(select(BackupEvent)).all() == []
        entry_path.unlink()
        with pytest.raises(BackupConflict, match="sequence gap"):
            backups.rebuild_index("scope-a", root, public_key)
        entry_path.write_bytes(original_entry)
        blob.write_bytes(b"corrupt")
        with pytest.raises(BackupConflict, match="attachment failed integrity verification"):
            backups.rebuild_index("scope-a", root, public_key)
        blob.write_bytes(b"attachment")
        assert backups.rebuild_index("scope-a", root, public_key) == {"added": 2, "latest": 2, "acknowledged": 2}
        assert backups.rebuild_index("scope-a", root, public_key) == {"added": 0, "latest": 2, "acknowledged": 2}

        memory.save("alice", "scope-a", "notes.md", MemoryChange(
            request_id="update", expected_revision=1, expected_content="Notes", content="Updated", confirmed=True,
        ))
        restores = WorkspaceRestore(store.engine)
        answers.grant("scope-a", "alice", True, can_restore=True)
        preview = restores.preview("alice", "scope-a", entry, public_key)
        assert preview["current"]["content"] == "Updated"
        assert preview["backup"]["content"] == "Notes"
        answers.grant("scope-a", "alice", True)
        assert restores.confirm("alice", "scope-a", preview["preview_id"], entry, public_key) is None
        answers.grant("scope-a", "alice", True, can_restore=True)
        restored = restores.confirm("alice", "scope-a", preview["preview_id"], entry, public_key)
        assert (restored["content"], restored["revision"], restored["parent_revision"], restored["restored_from"]) == (
            "Notes", 3, 2, 2,
        )
        assert memory.save("alice", "scope-a", "notes.md", change)["revision"] == 1

        assert not backups.revoke("scope-a", "runner-b")
        assert backups.revoke("scope-a", "runner-a")
        assert client.get(f"{base}/next").status_code == 404
        assert client.get(f"{base}/1/blobs/{upload['sha256']}").status_code == 404
        assert client.post(f"{base}/1/ack", json={"sha256": first["sha256"]}).status_code == 404
        backups.register("scope-a", "runner-a", "c" * 48)
        assert client.get(f"{base}/next").status_code == 404
        replacement = client.get(f"{base}/next", headers={"Authorization": "Bearer " + "c" * 48})
        assert replacement.json()["acknowledged"] == 2


def test_batch_restore_is_atomic_and_confirmation_replays(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_WORKSPACE_RESTORE_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'batch-restore.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.add_user("alice", "test-password")
    store.grant_environment("alice", "a")
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.grant("scope-a", "alice", True, can_restore=True)
    templates = ResearchTemplates(store.engine)
    definition = TemplateDefinition.model_validate({
        "title": "Claims",
        "questions": [{"id": "claim", "number": "1", "text": "Amount", "attachment": "proof"}],
        "attachments": [{"key": "proof", "name": "Proof", "fields": [{"key": "note", "label": "Note"}]}],
    })
    templates.publish("claims", "project-a", "expense", 0, definition)
    templates.activate("a", "claims", 1, 0)
    attachment = answers.upload("alice", "scope-a", "proof.txt", b"original attachment")
    original_answer = answers.save("alice", "scope-a", "answer", AnswerChange.model_validate({
        "request_id": "answer-one", "expected_revision": 0, "template_id": "claims",
        "items": {"claim": {"value": "original", "attachments": [attachment["id"]]}},
    }))
    memory = ProjectMemory(store.engine)
    memory.register_file("scope-a", "notes.md")
    original_memory = memory.save("alice", "scope-a", "notes.md", MemoryChange(
        request_id="memory-one", expected_revision=0, expected_content=None,
        content="original", confirmed=True,
    ))
    signing_key = Ed25519PrivateKey.generate()
    signing_hex = signing_key.private_bytes_raw().hex()
    public_key = signing_key.public_key().public_bytes_raw().hex()
    monkeypatch.setenv("DYBOT_BACKUP_SIGNING_KEY", signing_hex)
    backups = WorkspaceBackups(store.engine)
    runner_token = "b" * 48
    backups.register("scope-a", "runner-a", runner_token)
    entries = []
    while True:
        item = backups.next("scope-a", runner_token, signing_hex)["entry"]
        if item is None:
            break
        entries.append(SignedEntry.model_validate(item))
        backups.acknowledge("scope-a", item["manifest"]["sequence"], item["sha256"], runner_token)
    assert [entry.manifest["kind"] for entry in entries] == ["attachment", "answer", "memory"]

    answer_change = AnswerChange.model_validate({
        "request_id": "answer-two", "expected_revision": original_answer["revision"],
        "template_id": "claims", "items": {"claim": {"value": "current"}},
    })
    memory_change = MemoryChange(
        request_id="memory-two", expected_revision=original_memory["revision"],
        expected_content="original", content="current", confirmed=True,
    )
    answer_receipt = answers.save("alice", "scope-a", "answer", answer_change)
    memory_receipt = memory.save("alice", "scope-a", "notes.md", memory_change)

    restores = WorkspaceRestore(store.engine)
    batch = RestoreBatch(entries=entries[1:])
    preview = restores.restore_batch("alice", "scope-a", batch, public_key)
    queue_backup = restore_module.queue_backup
    with Session(store.engine) as db:
        initial_events = db.scalars(select(BackupEvent).where(BackupEvent.scope_id == "scope-a")).all()
    initial_event_count = len(initial_events)
    calls = 0

    def fail_after_first_restore(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("Injected batch backup failure")
        return queue_backup(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(restore_module, "queue_backup", fail_after_first_restore)
        with pytest.raises(RuntimeError, match="Injected batch backup failure"):
            restores.restore_batch("alice", "scope-a", batch, public_key, preview_id=preview["preview_id"])

    assert answers.read("alice", "scope-a", "answer")["items"]["claim"]["value"] == "current"
    assert memory.read("alice", "scope-a", "notes.md")["content"] == "current"
    with Session(store.engine) as db:
        events_after_failure = db.scalars(select(BackupEvent).where(BackupEvent.scope_id == "scope-a")).all()
    assert len(events_after_failure) == initial_event_count
    result = restores.restore_batch("alice", "scope-a", batch, public_key, preview_id=preview["preview_id"])
    assert len(result["entries"]) == 2
    replay = restores.restore_batch("alice", "scope-a", batch, public_key, preview_id=preview["preview_id"])
    assert replay == result
    assert answers.save("alice", "scope-a", "answer", answer_change) == answer_receipt
    assert memory.save("alice", "scope-a", "notes.md", memory_change) == memory_receipt
    restored_answer = answers.read("alice", "scope-a", "answer")
    assert restored_answer["revision"] == 3 and restored_answer["items"] == original_answer["items"]
    _, content = answers.download("alice", "scope-a", attachment["id"])
    assert content == b"original attachment"
    restored_memory = memory.read("alice", "scope-a", "notes.md")
    assert restored_memory["revision"] == 3 and restored_memory["content"] == "original"
    with Session(store.engine) as db:
        final_events = db.scalars(select(BackupEvent).where(BackupEvent.scope_id == "scope-a")).all()
    assert len(final_events) == initial_event_count + 2


def test_backup_backfill_preserves_live_sequences_and_is_atomic(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.add_user("alice", "test-password")
    store.grant_environment("alice", "a")
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.grant("scope-a", "alice", True)
    templates = ResearchTemplates(store.engine)
    definition = TemplateDefinition.model_validate({
        "title": "Claims",
        "questions": [{"id": "claim", "number": "1", "text": "Amount", "attachment": "support"}],
        "attachments": [{"key": "support", "name": "Support", "fields": [{"key": "amount", "label": "Amount"}]}],
    })
    templates.publish("claims", "project-a", "expense", 0, definition)
    templates.activate("a", "claims", 1, 0)
    memory = ProjectMemory(store.engine)
    memory.register_file("scope-a", "notes.md")

    with monkeypatch.context() as patch:
        patch.setattr("dybot.plugin_management.project_data.research_answers.queue_backup", lambda *args: None)
        patch.setattr("dybot.plugin_management.project_data.project_memory.queue_backup", lambda *args: None)
        attachment = answers.upload("alice", "scope-a", "attachment.xlsx", b"original")
        answer = answers.save("alice", "scope-a", "answer", AnswerChange.model_validate({
            "request_id": "draft", "expected_revision": 0, "template_id": "claims",
            "items": {"claim": {"value": 1, "attachments": [attachment["id"]]}},
        }))
        memory.save("alice", "scope-a", "notes.md", MemoryChange(
            request_id="legacy", expected_revision=0, expected_content=None, content="old", confirmed=True,
        ))

    command.downgrade(config, "0024_project_memory")
    command.upgrade(config, "head")
    live = memory.save("alice", "scope-a", "notes.md", MemoryChange(
        request_id="updated", expected_revision=1, expected_content="old", content="new", confirmed=True,
    ))
    with Session(store.engine) as db, db.begin():
        db.add(WorkbookExport(id="a" * 32, scope_id="scope-a", answer_id="answer", revision=answer["revision"]))
    backups = WorkspaceBackups(store.engine)
    token = "a" * 48
    key = Ed25519PrivateKey.generate().private_bytes_raw().hex()
    backups.register("scope-a", "runner-a", token)
    original_entry = backups.next("scope-a", token, key)["entry"]
    assert original_entry["manifest"]["record"] == live
    assert backups.acknowledge("scope-a", 1, original_entry["sha256"], token) == {"acknowledged": 1}

    def replace_blob(content):
        with Session(store.engine) as db, db.begin():
            db.execute(update(Blob).where(Blob.sha256 == attachment["sha256"]).values(content=content))

    replace_blob(b"damaged")
    with pytest.raises(ArtifactIntegrityError):
        backups.backfill("scope-a")
    assert backups.next("scope-a", token, key) == {"acknowledged": 1, "entry": None}
    replace_blob(b"original")
    assert backups.backfill("scope-a") == {"attachment": 1, "answer": 1, "memory": 1, "workbook_export": 1}
    assert backups.backfill("scope-a") == {"attachment": 0, "answer": 0, "memory": 0, "workbook_export": 0}
    with Session(store.engine) as db:
        events = db.scalars(select(BackupEvent).order_by(BackupEvent.sequence)).all()
        assert [(item.sequence, item.manifest["kind"]) for item in events] == [
            (1, "memory"), (2, "attachment"), (3, "answer"), (4, "memory"), (5, "workbook_export"),
        ]
        assert events[2].manifest["record"]["revision"] == answer["revision"]
        assert events[2].manifest["attachments"][attachment["id"]]["sha256"] == attachment["sha256"]
        assert events[2].manifest["template"] == definition.model_dump(mode="json")
        assert events[3].manifest["record"]["revision"] == 1
        assert events[4].manifest["record"] == {"id": "a" * 32, "answer_id": "answer", "revision": 1}
    assert backups.next("scope-a", token, key)["acknowledged"] == 1
