from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.plugin_management.project_data.project_memory import MemoryChange, MemoryConflict, ProjectMemory
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Store


def test_project_memory_history_confirmation_and_resume(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'memory.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.add_environment("b", "B", "https://odoo.example", "b", "odoo", "PASSWORD")
    for username in ("alice", "reader", "bob"):
        store.add_user(username, "test-password")
        store.grant_environment(username, "a")
        store.grant_environment(username, "b")
    roles = ResearchAnswers(store.engine)
    roles.register_scope("scope-a", "project-a", "a")
    roles.register_scope("scope-b", "project-b", "b")
    roles.grant("scope-a", "alice", True)
    roles.grant("scope-a", "reader", False)
    roles.grant("scope-b", "alice", True)
    memory = ProjectMemory(store.engine)
    for filename in ("notes.md", "index.md"):
        memory.register_file("scope-a", filename)
    memory.register_file("scope-b", "notes.md")

    tokens = {(username, env): store.issue(username, "mcp", environment_id=env)[0]
              for username in ("alice", "reader", "bob") for env in ("a", "b")}
    with TestClient(create_app(store), base_url="https://testserver") as api:
        def rpc_response(username, operation, *, endpoint="/dybot/mcp", environment=None, **arguments):
            environment = environment or arguments.get("scope_id", "scope-a").removeprefix("scope-")
            return api.post(endpoint, headers={"Authorization": f"Bearer {tokens[username, environment]}",
                                               "Accept": "application/json, text/event-stream"},
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": f"project_memory_{operation}", "arguments": {
                                      "scope_id": "scope-a", **arguments,
                                  }}})

        def rpc(username, operation, **kwargs):
            return rpc_response(username, operation, **kwargs).json()["result"]

        original = {"request_id": "initial", "expected_revision": 0, "expected_content": None,
                    "content": "# 初始记录\r\n", "confirmed": True}
        assert rpc("alice", "get", endpoint="/mcp", filename="notes.md")["isError"]
        assert rpc("reader", "save", filename="notes.md", change=original)["isError"]
        assert rpc("alice", "save", filename="unregistered.md", change=original)["isError"]
        assert rpc("alice", "save", filename="notes.md", change={**original, "confirmed": False})["isError"]
        first = rpc("alice", "save", filename="notes.md", change=original)["structuredContent"]
        assert first["sha256"] == sha256(original["content"].encode()).hexdigest()
        assert first["revision"] == first["sequence"] == 1
        other_project = rpc("alice", "save", scope_id="scope-b", filename="notes.md", change={
            **original, "content": "# Project B record\n",
        })["structuredContent"]
        assert rpc("alice", "get", scope_id="scope-a", filename="notes.md")["structuredContent"] == first
        assert rpc("alice", "get", scope_id="scope-b", filename="notes.md")["structuredContent"] == other_project
        assert rpc("reader", "get", environment="a",
                   scope_id="scope-b", filename="notes.md")["isError"]
        assert rpc("alice", "get", environment="a",
                   scope_id="scope-a", filename="notes.md")["structuredContent"] == first
        assert rpc("alice", "get", environment="a",
                   scope_id="scope-b", filename="notes.md")["isError"]
        assert rpc("alice", "get", environment="b",
                   scope_id="scope-b", filename="notes.md")["structuredContent"] == other_project
        denied_scope = api.post("/dybot/mcp",
                                headers={"Authorization": f"Bearer {tokens['reader', 'b']}",
                                         "Accept": "application/json, text/event-stream"},
                                json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                      "params": {"name": "project_memory_get", "arguments": {
                                          "scope_id": "scope-b", "filename": "notes.md",
                                      }}})
        assert denied_scope.status_code == 404
        assert rpc("alice", "save", filename="notes.md", change={
            **original, "request_id": "bad-content", "expected_revision": 1, "expected_content": "",
        })["isError"]

        def edit(n):
            try:
                return memory.save("alice", "scope-a", "notes.md", MemoryChange(
                    request_id=f"edit-{n}", expected_revision=1, expected_content=original["content"],
                    content=f"revision {n}", confirmed=True,
                ))
            except MemoryConflict:
                return None

        with ThreadPoolExecutor(2) as pool:
            committed = [item for item in pool.map(edit, (1, 2)) if item is not None]
        assert len(committed) == 1 and committed[0]["revision"] == 2
        second = rpc("alice", "save", filename="index.md", change={
            **original, "request_id": "index",
        })["structuredContent"]
        assert second["revision"] == 1 and second["sequence"] == 3
        assert rpc("alice", "save", filename="notes.md", change=original)["structuredContent"] == first
        assert rpc("reader", "get", filename="notes.md", revision=1)["structuredContent"] == first
        assert rpc_response("bob", "get", filename="notes.md", revision=1).status_code == 404
        assert api.post("/api/session", json={"username": "reader", "password": "test-password"}).is_success
        assert [item["filename"] for item in api.get("/api/plugin-scopes/scope-a/memory").json()] == ["index.md", "notes.md"]
        assert api.get("/api/plugin-scopes/scope-b/memory").status_code == 404
        page = rpc("reader", "changes", after=0, limit=1)["structuredContent"]
        assert page == {"items": [first], "cursor": 1, "has_more": True}
        resumed = rpc("reader", "changes", after=page["cursor"])["structuredContent"]
        assert resumed == {"items": [committed[0], second], "cursor": 3, "has_more": False}
        assert rpc_response("bob", "changes").status_code == 404
