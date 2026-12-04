from hashlib import sha256
from io import BytesIO

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.plugin_management.project_data.research_definition import TemplateDefinition, render
from dybot.plugin_management.project_data.research_templates import ResearchRevision, ResearchTemplates
from dybot.runtime.store import Store


def test_publish_switch_and_read_pinned_research_template(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'research.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    for environment in ("a", "b", "c"):
        store.add_environment(environment, environment.upper(), "https://odoo.example", environment, "odoo", "PASSWORD")
    store.grant_environment("alice", "a")
    store.grant_environment("alice", "b")
    token, _ = store.issue("alice", "mcp")
    templates = ResearchTemplates(store.engine)
    content = {"title": "Expenses", "questions": [
        {"id": "claim", "number": "1.2", "text": "=Literal", "attachment": "claims"},
    ], "attachments": [{"key": "claims", "name": "Claims", "fields": [
        {"key": "code", "label": "Code"}, {"key": "amount", "label": "Amount", "type": "integer"},
    ]}]}
    original = TemplateDefinition.model_validate(content)
    preview = render(original)
    assert render(original) == preview
    assert templates.publish("expenses", "research", "expense", 0, original) == 1
    assert templates.activate("a", "expenses", 1, 0) == 1
    assert templates.activate("b", "expenses", 1, 0) == 1
    assert templates.activate("c", "expenses", 1, 0) == 1

    content["questions"][0].update(text="Revised question", attachment_required=True)
    fields = content["attachments"][0]["fields"]
    fields.reverse()
    fields[0]["required"] = True
    revised = TemplateDefinition.model_validate(content)
    assert templates.publish("expenses", "research", "expense", 1, revised) == 2
    with pytest.raises(ValueError, match="revision conflict"):
        templates.publish("expenses", "research", "expense", 1, revised)
    assert templates.activate("a", "expenses", 2, 1) == 2
    with pytest.raises(ValueError, match="selection changed"):
        templates.activate("a", "expenses", 1, 1)

    with TestClient(create_app(store), base_url="https://testserver") as api:
        assert api.post("/api/session", json={"username": "alice", "password": "alice-password"}).is_success
        metadata = api.get("/api/environments/a/research-templates/expenses").json()
        assert metadata["revision"] == 2 and metadata["definition"]["questions"][0]["id"] == "claim"
        data = api.get("/api/environments/a/research-templates/expenses/2/xlsx").content
        assert sha256(data).hexdigest() == metadata["sha256"]["xlsx"]
        workbook = load_workbook(BytesIO(data))
        assert workbook["问题"]["A2"].value == "1.2"
        assert workbook["问题"]["B2"].value == "Revised question"
        assert workbook["问题"]["F2"].value == "是"
        assert workbook["Claims"]["A1"].value == "Amount"
        rule, = workbook["Claims"].data_validations.dataValidation
        assert str(rule.sqref) == "A4:A1048576" and not rule.allowBlank
        workbook.close()
        old = api.get("/api/environments/a/research-templates/expenses/1/xlsx").content
        assert old == preview["xlsx"]
        old_workbook = load_workbook(BytesIO(old))
        assert old_workbook["问题"]["B2"].data_type == "s"
        old_workbook.close()
        assert api.get("/api/environments/b/research-templates/expenses").json()["revision"] == 1
        assert api.get("/api/environments/b/research-templates/expenses/2/xlsx").status_code == 404
        assert api.get("/api/environments/c/research-templates/expenses/1/xlsx").status_code == 404

        def rpc(method, params):
            return api.post("/mcp", headers={"Authorization": f"Bearer {token}",
                                             "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).json()

        reply = rpc("tools/call", {"name": "research_template_get", "arguments": {
            "environment_id": "a", "template_id": "expenses", "revision": 1,
        }})["result"]
        assert "structuredContent" in reply, reply
        item = reply["structuredContent"]
        assert item["revision"] == 1
        result = rpc("resources/read", {"uri": item["resources"]["json"]})["result"]
        assert result["contents"][0]["blob"]

    content["questions"][0]["reuse"] = "claim"
    with pytest.raises(ValueError, match="acyclic"):
        TemplateDefinition.model_validate(content)


def test_web_template_editor_scopes_and_conflicts(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'template-editor.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    templates = ResearchTemplates(store.engine)
    for username in ("alice", "bob", "reader"):
        store.add_user(username, "test-password")
    for environment in ("a", "b"):
        store.add_environment(environment, environment, "https://odoo.example", environment, "odoo", "PASSWORD")
        store.grant_environment("alice", environment)
    store.grant_environment("reader", "a")
    templates.set_editor("alice", "research", True)
    templates.set_editor("bob", "research", True)
    templates.set_activator("alice", "a", True)
    root = "/api/research-templates"
    definition = {"title": "Expenses", "questions": [{"id": "q1", "number": "1", "text": "Original"}]}
    initial = {"project": "research", "module": "expense", "expected_revision": 0, "definition": definition}
    base_url = "https://testserver"

    def sign_in(client, username):
        response = client.post("/api/session", json={"username": username, "password": "test-password"})
        return {"X-CSRF-Token": response.json()["csrf_token"]}

    with TestClient(create_app(store), base_url=base_url) as alice, \
            TestClient(create_app(store), base_url=base_url) as bob, \
            TestClient(create_app(store), base_url=base_url) as reader:
        alice_csrf = sign_in(alice, "alice")
        bob_csrf = sign_in(bob, "bob")
        reader_csrf = sign_in(reader, "reader")
        assert alice.get(root).json() == {"projects": ["research"], "templates": [],
                                         "environments": [{"id": "a", "name": "a"}]}
        assert reader.get(root).json()["projects"] == []
        assert alice.post(f"{root}/expenses/publish", json=initial).status_code == 403
        assert reader.post(f"{root}/preview/research/xlsx", json=definition, headers=reader_csrf).status_code == 403
        assert reader.post(f"{root}/expenses/publish", json=initial, headers=reader_csrf).status_code == 403
        assert alice.post(f"{root}/expenses/publish", json={**initial, "project": "other"},
                          headers=alice_csrf).status_code == 403
        preview = alice.post(f"{root}/preview/research/xlsx", json=definition, headers=alice_csrf)
        assert preview.is_success
        assert alice.post(f"{root}/expenses/publish", json=initial, headers=alice_csrf).json() == {"revision": 1}
        assert alice.post(f"{root}/duplicate/publish", json=initial, headers=alice_csrf).status_code == 409
        assert alice.post(f"{root}/alternate/publish", json=initial, headers=alice_csrf).status_code == 409
        assert [row["id"] for row in alice.get(root).json()["templates"]] == ["expenses"]
        assert reader.get(f"{root}/expenses").status_code == 404
        baseline = bob.get(f"{root}/expenses").json()
        assert baseline["revision"] == 1
        assert alice.post(f"{root}/expenses/activate/a", headers=alice_csrf,
                          json={"revision": 1, "expected_sequence": 0}).json() == {"revision": 1, "sequence": 1}
        templates.activate("b", "expenses", 1, 0)
        assert reader.get("/api/environments/a/research-templates/expenses/1/xlsx").content == preview.content
        definition["questions"][0]["text"] = "Updated"
        change = {**initial, "expected_revision": baseline["revision"]}
        assert alice.post(f"{root}/expenses/publish", json=change, headers=alice_csrf).json() == {"revision": 2}
        assert bob.post(f"{root}/expenses/publish", json=change, headers=bob_csrf).status_code == 409
        activation = {"revision": 2, "expected_sequence": 1}
        assert alice.post(f"{root}/expenses/activate/b", json=activation, headers=alice_csrf).status_code == 403
        assert alice.post(f"{root}/expenses/activate/a", json=activation, headers=alice_csrf).json()["sequence"] == 2
        assert alice.post(f"{root}/expenses/activate/a", json=activation, headers=alice_csrf).status_code == 409
        assert alice.get("/api/environments/b/research-templates/expenses").json()["revision"] == 1
        assert reader.get("/api/environments/a/research-templates/expenses?revision=1").json()["revision"] == 1
        templates.set_editor("alice", "research", False)
        assert alice.post(f"{root}/expenses/activate/a", json=activation, headers=alice_csrf).status_code == 403

    with Session(store.engine) as db:
        assert db.get(ResearchRevision, ("expenses", 2)).published_by == "alice"
