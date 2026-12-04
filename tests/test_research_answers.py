from io import BytesIO
import pytest
from openpyxl import load_workbook
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import Blob
from dybot.plugin_management.project_data.project_memory import MemoryChange, ProjectMemory
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.plugin_management.project_data.research_definition import TemplateDefinition
from dybot.plugin_management.project_data.research_templates import ResearchTemplates
from dybot.plugin_management.project_data.research_workbooks import WorkbookExport
from dybot.runtime.store import Store
from dybot.plugin_management.workspace.backup import BackupConflict, SignedEntry, WorkspaceBackups
from dybot.plugin_management.workspace.restore import WorkspaceRestore


def test_scoped_attachments_and_confirmed_answer_replay(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'answers.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.add_environment("b", "B", "https://odoo.example", "b", "odoo", "PASSWORD")
    for username in ("alice", "bob"):
        store.add_user(username, "test-password")
        store.grant_environment(username, "a")
        store.grant_environment(username, "b")
    alice, _ = store.issue("alice", "mcp", environment_id="a")
    alice_b, _ = store.issue("alice", "mcp", environment_id="b")
    bob_a, _ = store.issue("bob", "mcp", environment_id="a")
    bob, _ = store.issue("bob", "mcp", environment_id="b")
    templates = ResearchTemplates(store.engine)
    definition = {
        "title": "Claims",
        "questions": [{"id": "claim", "number": "1", "text": "Amount", "attachment": "claims",
                       "attachment_required": True}],
        "attachments": [{"key": "claims", "name": "Claims", "fields": [{"key": "code", "label": "Code"}]}],
    }
    original = TemplateDefinition.model_validate(definition)
    templates.publish("expenses", "project-a", "expense", 0, original)
    templates.activate("a", "expenses", 1, 0)
    templates.publish("expenses-b", "project-b", "expense", 0, original)
    templates.activate("b", "expenses-b", 1, 0)
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.register_scope("scope-b", "project-b", "b")
    answers.grant("scope-a", "alice", True)
    answers.grant("scope-b", "bob", True)
    answers.grant("scope-b", "alice", True)
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("DYBOT_BACKUP_VERIFY_KEY", key.public_key().public_bytes_raw().hex())
    backups = WorkspaceBackups(store.engine)
    runner_token = "a" * 48
    backups.register("scope-a", "runner-a", runner_token)

    with TestClient(create_app(store), base_url="https://testserver") as api:
        def auth(token):
            return {"Authorization": f"Bearer {token}"}

        def rpc_response(token, name, arguments, endpoint="/dybot/mcp"):
            return api.post(endpoint, headers={**auth(token), "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments}})

        def rpc(token, name, arguments, endpoint="/dybot/mcp"):
            return rpc_response(token, name, arguments, endpoint).json()["result"]

        def save(request_id, expected, items=None, confirm=False, *, answer_id="sheet"):
            change = {"request_id": request_id, "expected_revision": expected, "template_id": "expenses"}
            if items is not None:
                change["items"] = items
            return rpc(alice, "research_answer_save", {"scope_id": "scope-a", "answer_id": answer_id,
                                                      "change": change, "confirm": confirm})

        uploaded = api.post("/api/plugin-scopes/scope-a/artifacts?name=claims.xlsx",
                            content=b"workbook-a", headers=auth(alice))
        assert uploaded.status_code == 201, uploaded.text
        artifact = uploaded.json()["id"]
        foreign = api.post("/api/plugin-scopes/scope-b/artifacts?name=claims.xlsx",
                           content=b"workbook-b", headers=auth(bob)).json()["id"]
        access = f"/api/plugin-scopes/scope-a/artifacts/{artifact}"
        assert api.get(access, headers=auth(alice)).content == b"workbook-a"
        assert api.get(access, headers=auth(bob)).status_code == 404
        assert api.get(access.replace("scope-a", "scope-b"), headers=auth(alice)).status_code == 404
        assert save("foreign", 0, {"claim": {"value": 10, "attachments": [foreign]}})["isError"]
        scope_b_answer = {"scope_id": "scope-b", "answer_id": "sheet", "change": {
            "request_id": "scope-b-cross-attachment", "expected_revision": 0, "template_id": "expenses-b",
            "items": {"claim": {"value": 10, "attachments": [artifact]}},
        }}
        assert rpc(alice_b, "research_answer_save", scope_b_answer)["isError"]
        scope_b_answer["change"]["request_id"] = "scope-b-own-attachment"
        scope_b_answer["change"]["items"]["claim"]["attachments"] = [foreign]
        scope_b_saved = rpc(alice_b, "research_answer_save", scope_b_answer)["structuredContent"]
        assert scope_b_saved["scope_id"] == "scope-b" and scope_b_saved["items"]["claim"]["attachments"] == [foreign]
        assert rpc(alice, "research_answer_get", {
            "scope_id": "scope-a", "answer_id": "sheet",
        }, endpoint="/mcp")["isError"]
        assert rpc(alice_b, "research_answer_get", {
            "scope_id": "scope-b", "answer_id": "sheet",
        })["structuredContent"] == scope_b_saved
        pinned = "/dybot/mcp"
        assert rpc(alice, "research_answer_get", {
            "scope_id": "scope-b", "answer_id": "sheet",
        }, endpoint=pinned)["isError"]
        assert rpc(alice, "research_answer_save", scope_b_answer, endpoint=pinned)["isError"]
        assert rpc_response(bob_a, "research_answer_get", {
            "scope_id": "scope-a", "answer_id": "sheet",
        }).status_code == 404
        assert save("draft", 0, {"claim": {"value": 10}})["structuredContent"]["revision"] == 1
        assert save("confirm", 1, confirm=True)["isError"]
        assert save("workbook-base", 0, {"claim": {"value": 10, "attachments": [artifact]}},
                    answer_id="workbook")["structuredContent"]["revision"] == 1
        response = api.post("/api/plugin-scopes/scope-a/answers/workbook/workbook", headers=auth(alice))
        assert response.is_success, response.text

        definition["questions"][0]["id"] = "new-charge"
        templates.publish("expenses", "project-a", "expense", 1, TemplateDefinition.model_validate(definition))
        templates.activate("a", "expenses", 2, 1)
        draft = save("draft-2", 1, {"claim": {"value": 10, "attachments": [artifact]}})["structuredContent"]
        assert draft["template_revision"] == 1
        confirmed = save("confirm", 2, confirm=True)["structuredContent"]
        assert confirmed["revision"] == 3 and confirmed["status"] == "confirmed"
        assert save("stale", 2)["isError"]
        assert save("draft-3", 3)["structuredContent"]["revision"] == 4
        assert save("confirm", 2, confirm=True)["structuredContent"] == confirmed

        export_id = response.headers["X-Workbook-Export-Id"]
        workbook = load_workbook(BytesIO(response.content))
        assert workbook["Answers"]["A2"].value == "claim"
        workbook["Answers"]["D2"] = "42"
        edited = BytesIO()
        workbook.save(edited)
        workbook.close()
        body = edited.getvalue()
        edited_id = api.post("/api/plugin-scopes/scope-a/artifacts?name=renamed.xlsx",
                             content=body, headers=auth(alice)).json()["id"]
        other_id = api.post("/api/plugin-scopes/scope-b/artifacts?name=renamed.xlsx",
                            content=body, headers=auth(bob)).json()["id"]
        request = {"scope_id": "scope-a", "export_id": export_id, "artifact_id": edited_id,
                   "request_id": "workbook-import"}
        tool = "research_workbook_stage"
        assert rpc(alice, tool, {**request, "scope_id": "scope-b"}, endpoint=pinned)["isError"]
        assert rpc(alice, tool, {**request, "artifact_id": other_id})["isError"]
        assert rpc_response(bob_a, tool, request).status_code == 404
        while True:
            backup = backups.next("scope-a", runner_token, key.private_bytes_raw().hex())["entry"]
            assert backup is not None
            manifest = backup["manifest"]
            backups.acknowledge("scope-a", manifest["sequence"], backup["sha256"], runner_token)
            if manifest["kind"] == "workbook_export":
                assert manifest["record"]["id"] == export_id
                break
        with Session(store.engine) as db, db.begin():
            db.delete(db.get(WorkbookExport, export_id))
        assert rpc(alice, tool, request)["isError"]
        restores = WorkspaceRestore(store.engine)
        signed = SignedEntry.model_validate(backup)
        verify_key = key.public_key().public_bytes_raw().hex()
        with pytest.raises(BackupConflict, match="different data scope"):
            restores.recover_workbook_export("scope-b", signed, verify_key)
        with pytest.raises(BackupConflict, match="signature"):
            restores.recover_workbook_export("scope-a", signed.model_copy(update={"signature": "0" * 128}), verify_key)
        assert restores.recover_workbook_export("scope-a", signed, verify_key)["id"] == export_id
        assert restores.recover_workbook_export("scope-a", signed, verify_key)["revision"] == 1
        staged = rpc(alice, tool, request)["structuredContent"]
        assert staged["status"] == "draft" and staged["template_revision"] == 1
        assert staged["items"]["claim"] == {"value": 42, "attachments": [artifact]}
        assert rpc(alice, tool, request)["structuredContent"] == staged
        assert save("workbook-confirm", staged["revision"], confirm=True,
                    answer_id="workbook")["structuredContent"]["status"] == "confirmed"
        assert rpc(alice, tool, {**request, "request_id": "stale-import"})["isError"]

        memory = ProjectMemory(store.engine)
        memory.register_file("scope-a", "notes.md")
        memory.save("alice", "scope-a", "notes.md", MemoryChange(
            request_id="notes-original", expected_revision=0, expected_content=None, content="before", confirmed=True,
        ))
        assert save("confirm", 4, confirm=True)["isError"]
        args = {"scope_id": "scope-a", "answer_id": "sheet", "revision": 3}
        assert rpc(alice, "research_answer_get", args)["structuredContent"] == confirmed
        assert rpc_response(bob_a, "research_answer_get", args).status_code == 404
        assert save("draft-4", 4, {"claim": {"value": 20, "attachments": [artifact]}})["structuredContent"]["revision"] == 5

        while True:
            entry = backups.next("scope-a", runner_token, key.private_bytes_raw().hex())["entry"]
            manifest = entry["manifest"]
            if manifest["kind"] == "answer" and manifest["record"]["revision"] == 3:
                break
            backups.acknowledge("scope-a", manifest["sequence"], entry["sha256"], runner_token)

        session = api.post("/api/session", json={"username": "alice", "password": "test-password"})
        csrf = {"X-CSRF-Token": session.json()["csrf_token"]}
        base = "/api/plugin-scopes/scope-a/restore"
        assert api.post(base + "/preview", json=entry, headers=csrf).status_code == 404
        answers.grant("scope-a", "alice", True, can_restore=True)
        answers.grant("scope-b", "alice", True, can_restore=True)
        assert api.post(base.replace("scope-a", "scope-b") + "/preview", json=entry, headers=csrf).status_code == 409
        altered = {**entry, "signature": "0" * 128}
        assert api.post(base + "/preview", json=altered, headers=csrf).status_code == 409

        def preview():
            reply = api.post(base + "/preview", json=entry, headers=csrf)
            assert reply.is_success, reply.text
            return reply.json()

        def restore(ticket):
            return api.post(f"{base}/{ticket['preview_id']}/confirm", json=entry, headers=csrf)

        def replace_attachment(content):
            with Session(store.engine) as db, db.begin():
                db.execute(update(Blob).where(Blob.sha256 == uploaded.json()["sha256"]).values(content=content))

        replace_attachment(b"damaged")
        assert api.get(access, headers=auth(alice)).status_code == 409
        assert save("corrupt-confirm", 5, confirm=True)["isError"]
        assert rpc(alice, "research_answer_get", {**args, "revision": 6})["isError"]
        replace_attachment(b"workbook-a")
        stale = preview()
        assert stale["base_revision"] == 5 and stale["backup"]["revision"] == 3
        assert save("after-preview", 5)["structuredContent"]["revision"] == 6
        assert restore(stale).status_code == 409
        ticket = preview()
        replace_attachment(b"damaged")
        assert restore(ticket).status_code == 409
        assert rpc(alice, "research_answer_get", {**args, "revision": 7})["isError"]
        replace_attachment(b"workbook-a")
        restored = restore(ticket).json()
        assert restored["revision"] == 7 and restored["items"] == confirmed["items"]
        assert restored["restored_from"] == manifest["sequence"]
        assert restore(ticket).json() == restored
        assert save("confirm", 2, confirm=True)["structuredContent"] == confirmed
        assert [row["answer_id"] for row in api.get("/api/plugin-scopes/scope-a/answers").json()] == ["sheet", "workbook"]
        assert [row["revision"] for row in api.get("/api/plugin-scopes/scope-a/answers/sheet/revisions").json()] == [7, 6, 5, 4, 3, 2, 1]
        backup_status = api.get("/api/plugin-scopes/scope-a/backup-status").json()
        assert backup_status["runner"]["runner_id"] == "runner-a"
        assert backup_status["latest_sequence"] > backup_status["runner"]["acknowledged"]

        signing_key = key.private_bytes_raw().hex()
        while True:
            saved_entry = backups.next("scope-a", runner_token, signing_key)["entry"]
            assert saved_entry is not None
            saved_manifest = saved_entry["manifest"]
            if saved_manifest["kind"] == "memory":
                break
            backups.acknowledge("scope-a", saved_manifest["sequence"], saved_entry["sha256"], runner_token)
        batch = {"entries": [entry, saved_entry]}
        batch_url = base + "/batch"
        assert api.post(batch_url + "/preview", json={"entries": [entry, entry]}, headers=csrf).status_code == 409
        initial = api.post(batch_url + "/preview", json=batch, headers=csrf)
        assert initial.status_code == 200, initial.text
        memory.save("alice", "scope-a", "notes.md", MemoryChange(
            request_id="notes-edit", expected_revision=1, expected_content="before", content="after", confirmed=True,
        ))

        def restore_batch(preview, payload):
            return api.post(f"{batch_url}/{preview['preview_id']}/confirm", json=payload, headers=csrf)

        assert restore_batch(initial.json(), batch).status_code == 409
        assert answers.read("alice", "scope-a", "sheet") == restored
        snapshot = api.post(batch_url + "/preview", json=batch, headers=csrf).json()
        assert restore_batch(snapshot, {"entries": [entry]}).status_code == 409
        replace_attachment(b"damaged")
        assert restore_batch(snapshot, batch).status_code == 409
        assert memory.read("alice", "scope-a", "notes.md")["content"] == "after"
        assert answers.read("alice", "scope-a", "sheet") == restored
        replace_attachment(b"workbook-a")
        applied = restore_batch(snapshot, {"entries": list(reversed(batch["entries"]))})
        assert applied.status_code == 200, applied.text
        new_answer, new_memory = applied.json()["entries"]
        assert new_answer["revision"] == 8 and new_answer["items"] == confirmed["items"]
        assert new_memory["revision"] == 3 and new_memory["content"] == "before"
        assert restore_batch(snapshot, batch).json() == applied.json()
        assert save("confirm", 2, confirm=True)["structuredContent"] == confirmed
