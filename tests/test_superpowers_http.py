import json
import os
import sys
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from dybot.api import create_app
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Store
from dybot.superpowers.tracing import MCPTraceEvent
from dybot.superpowers.workspace import workspace_for_scope
from dybot.superpowers.tracing import MCPTrace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/dybot/mcp-server/src"))


def _setup(tmp_path, monkeypatch, *, can_write=False):
    workspace_root = tmp_path / "workspaces"
    if os.name == "nt" and workspace_root.drive.endswith(":"):
        # 模板修订和答卷版本使用长标识。
        workspace_root = Path("\\\\?\\" + str(workspace_root))
    (workspace_root / "scope-a").mkdir(parents=True)
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(workspace_root))
    url = f"sqlite:///{tmp_path / 'superpowers.db'}"
    store = Store(url)
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "alice-long-password")
    store.add_environment("env-a", "Environment A", "https://odoo.example:443", "db-a", "odoo", "ODDO_PASSWORD")
    store.grant_environment("alice", "env-a")
    scopes = ResearchAnswers(store.engine)
    scopes.register_scope("scope-a", "project-a", "env-a")
    scopes.grant("scope-a", "alice", can_write)
    token, _ = store.issue("alice", "mcp", environment_id="env-a")
    return store, token, workspace_root


def _rpc(client, token, method, params, identifier):
    return client.post(
        "/dybot/mcp",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        json={"jsonrpc": "2.0", "id": identifier, "method": method, "params": params},
    )


def _start_trace(client, token, description, identifier="trace-start"):
    response = _rpc(client, token, "tools/call", {
        "name": "dy_trace_start", "arguments": {"business_description": description},
    }, identifier)
    result = response.json()["result"]
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])["trace_id"]


def test_superpowers_tools_are_published_over_bound_http_and_traced(tmp_path, monkeypatch):
    store, token, _ = _setup(tmp_path, monkeypatch)
    with TestClient(create_app(store)) as client:
        from server import enabled_tools

        local_names = {name for name, _ in enabled_tools()}
        assert {"dy_memory_read", "dy_memory_search", "dy_memory_write"} <= local_names
        assert "dy_research_answers_import" not in local_names

        listed = _rpc(client, token, "tools/list", {}, 1)
        assert listed.is_success
        names = {item["name"] for item in listed.json()["result"]["tools"]}
        assert "dy_odoo_environment_info" in names
        assert "dy_trace_read" in names
        assert "dy_trace_start" in names
        assert "dy_memory_read" not in names
        assert "dy_module_memory_read" in names
        assert "dy_research_answers_import" in names

        without_trace = _rpc(client, token, "tools/call", {
            "name": "dy_odoo_environment_info", "arguments": {"trace_id": "caller-made-id"},
        }, 2)
        assert without_trace.json()["result"]["isError"] is True
        trace_id = _start_trace(client, token, "Inspect Odoo environment", 2)
        assert trace_id.startswith("tr-")
        result = _rpc(client, token, "tools/call", {
            "name": "dy_odoo_environment_info", "arguments": {"trace_id": trace_id},
        }, 3)
        assert result.is_success
        data = json.loads(result.json()["result"]["content"][0]["text"])
        assert data["environment"] == "env-a"

        trace = _rpc(client, token, "tools/call", {
            "name": "dy_trace_read", "arguments": {"trace_id": trace_id},
        }, 4)
        events = json.loads(trace.json()["result"]["content"][0]["text"])
        assert any(event.get("tool") == "dy_odoo_environment_info" for event in events)
        summaries = MCPTrace(store.engine).list("alice")
        assert summaries[0]["trace_id"] == trace_id
        assert summaries[0]["business_description"] == "Inspect Odoo environment"


def test_superpowers_scope_requires_environment_bound_token(tmp_path, monkeypatch):
    store, _, _ = _setup(tmp_path, monkeypatch)
    token, _ = store.issue("alice", "mcp")
    with TestClient(create_app(store)) as client:
        response = _rpc(client, token, "tools/call", {
            "name": "dy_odoo_environment_info", "arguments": {"trace_id": "unbound-scope"},
        }, 1)
        assert response.status_code == 403


def test_http_odoo_tools_use_the_saved_environment_password(tmp_path, monkeypatch):
    from dybot.runtime.store import Environment, encrypt_environment_password
    from dybot.superpowers.engine.odoo_jsonrpc import OdooSettings

    store, token, _ = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("ODDO_PASSWORD", "unused-process-value")
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-key")
    passwords = []

    def capture_settings(*args):
        passwords.append(OdooSettings.from_environment().password)
        return {}, None

    monkeypatch.setattr("dybot.superpowers.runtime.execute_tool", capture_settings)
    with TestClient(create_app(store)) as client:
        trace_id = _start_trace(client, token, "Verify saved Odoo password", 0)
        params = {"name": "dy_odoo_environment_info", "arguments": {"trace_id": trace_id}}
        assert not _rpc(client, token, "tools/call", params, 1).json()["result"]["isError"]
        with Session(store.engine) as db, db.begin():
            db.get(Environment, "env-a").password_ciphertext = encrypt_environment_password("saved-value")
        assert not _rpc(client, token, "tools/call", params, 2).json()["result"]["isError"]
    assert passwords == ["", "saved-value"]


def test_read_only_tools_preserve_historical_answers_until_writer_initializes(tmp_path_factory, monkeypatch):
    from dybot.superpowers.engine.qa_store import read_qa

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "plugins/dybot/mcp-server/tests"))
    from test_qa_migrations import historical_state, migration_api

    store, token, root = _setup(tmp_path_factory.mktemp("qa"), monkeypatch)
    workspace = root / "scope-a"
    old, original = historical_state(workspace, monkeypatch)
    migration_api(monkeypatch, old)

    def files():
        return {path.relative_to(workspace): path.read_bytes() for path in workspace.rglob("*") if path.is_file()}

    with TestClient(create_app(store)) as client:
        def call(name, **arguments):
            result = _rpc(client, token, "tools/call", {
                "name": name, "arguments": {"trace_id": trace_id, **arguments},
            }, 1).json()["result"]
            assert not result["isError"], result
            return result["content"][0]["text"]

        started = _rpc(client, token, "tools/call", {
            "name": "dy_trace_start", "arguments": {"business_description": "Check QA migration behavior"},
        }, "trace-start")
        trace_id = json.loads(started.json()["result"]["content"][0]["text"])["trace_id"]

        before = files()
        session = call("dy_session_initialize", source="startup")
        assert '"migration_status": "blocked"' in session
        for name in ("dy_module_memory_read", "dy_research_progress"):
            assert json.loads(call(name, module="expense"))["migration_status"] == "blocked"
        assert files() == before

        scopes = ResearchAnswers(store.engine)
        scopes.grant("scope-a", "alice", True)
        call("dy_session_initialize", source="resume")
        current = read_qa(workspace, "expense")
        assert current["version_number"] == original["version_number"] + 1
        scopes.grant("scope-a", "alice", False)
        after = files()
        assert json.loads(call("dy_module_memory_read", module="expense"))["answer_version"] == current["answer_version"]
        assert '"migration_status": "skipped_read_only"' in call("dy_session_initialize", source="resume")
        assert files() == after


def test_http_mcp_excludes_local_and_removed_tools(tmp_path, monkeypatch):
    store, token, _ = _setup(tmp_path, monkeypatch)
    excluded = {
        "dy_memory_read", "dy_memory_search", "dy_memory_write",
        "dy_odoo_analyze_requirements", "dy_odoo_design_solution",
    }
    with TestClient(create_app(store), base_url="https://testserver") as client:
        login = client.post("/api/session", json={"username": "alice", "password": "alice-long-password"})
        assert login.is_success
        catalog = client.get("/api/mcp/superpowers/tools")
        assert catalog.is_success
        assert excluded.isdisjoint(tool["name"] for tool in catalog.json())

        url = "/dybot/mcp"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        listed = client.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listed.is_success
        names = {tool["name"] for tool in listed.json()["result"]["tools"]}
        importer = next(tool for tool in listed.json()["result"]["tools"] if tool["name"] == "dy_research_answers_import")
        upload_route = client.app.url_path_for("upload_research_file")
        assert f"{upload_route}?name=" in importer["description"]
        assert excluded.isdisjoint(names)
        assert "dy_odoo_validate_plan" in names

        for name in sorted(excluded):
            call = client.post(url, headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": {}},
            })
            assert call.is_success
            result = call.json()["result"]
            assert result["isError"] and "Unknown tool" in result["content"][0]["text"]


def test_research_import_uses_project_workspace_relative_paths(tmp_path, monkeypatch):
    store, token, workspace_root = _setup(tmp_path, monkeypatch, can_write=True)
    with TestClient(create_app(store)) as client:
        trace_id = _start_trace(client, token, "Import expense answers")
        outside_path = tmp_path / "outside.csv"
        outside_path.write_text("Question,Answer\n", encoding="utf-8")
        rejected = _rpc(client, token, "tools/call", {
            "name": "dy_research_answers_import",
            "arguments": {"trace_id": trace_id, "path": str(outside_path)},
        }, 1)
        assert rejected.is_success
        assert rejected.json()["result"]["isError"] is True

        (workspace_root / "scope-a" / "answers.csv").write_text("Question,Answer\n", encoding="utf-8")
        imported = _rpc(client, token, "tools/call", {
            "name": "dy_research_answers_import",
            "arguments": {"trace_id": trace_id, "path": "answers.csv",
                               "module": "expense", "mode": "attachment_only"},
        }, 2)
        assert imported.is_success
        assert imported.json()["result"]["isError"] is False, imported.json()


def test_research_file_upload_and_import(tmp_path_factory, monkeypatch):
    from dybot.artifacts import MAX_ARTIFACT_BYTES

    store, token, root = _setup(tmp_path_factory.mktemp("upload"), monkeypatch)
    url = "/api/superpowers/uploads"
    headers = {"Authorization": f"Bearer {token}"}
    name = "项目附件.csv"
    local_file = root.parent / name
    local_file.write_bytes("问题,答复\n费用,确认\n".encode())
    content = local_file.read_bytes()
    with TestClient(create_app(store)) as client:
        trace_id = _start_trace(client, token, "Import project attachments")

        def upload(filename, body):
            return client.post(url, params={"name": filename}, headers=headers, content=body)

        def call(tool, **arguments):
            result = _rpc(client, token, "tools/call", {
                "name": tool, "arguments": {"trace_id": trace_id, **arguments},
            }, 1).json()["result"]
            assert not result["isError"], result
            return json.loads(result["content"][0]["text"])

        assert client.post(url, params={"name": name}, content=content).status_code == 401
        assert upload(name, content).status_code == 404  # 项目只读成员
        scopes = ResearchAnswers(store.engine)
        scopes.grant("scope-a", "alice", True)
        assert upload("../file.csv", content).status_code == 422
        assert upload("file.exe", content).status_code == 422
        assert upload(name, b"").status_code == 422
        assert upload(name, b"x" * (MAX_ARTIFACT_BYTES + 1)).status_code == 413
        assert client.post(url, params={"name": name}, headers=headers, files={"file": (name, content)}).status_code == 415

        response = upload(name, content)
        assert response.status_code == 201, response.text
        receipt = response.json()
        assert receipt["sha256"] == sha256(content).hexdigest() and receipt["size"] == len(content)
        assert upload(name, content).json() == receipt
        assert upload(name, content + b"\n").json()["path"] != receipt["path"]
        assert (root / "scope-a" / receipt["path"]).read_bytes() == content
        result = call("dy_research_answers_import", module="expense", mode="attachment_only", path=receipt["path"])
        assert result["source_sha256"] == receipt["sha256"] and result["attachments"]
        assert result["can_write_confirmed"] is False

        store.add_environment("env-b", "Environment B", "https://odoo.example", "db-b", "odoo", "PASSWORD")
        store.grant_environment("alice", "env-b")
        scopes.register_scope("scope-b", "project-b", "env-b")
        other_token, _ = store.issue("alice", "mcp", environment_id="env-b")
        other_headers = {"Authorization": f"Bearer {other_token}", "Accept": "application/json"}
        assert client.post(url, params={"name": name}, headers=other_headers, content=content).status_code == 404
        scopes.grant("scope-b", "alice", True)
        other_trace_id = _start_trace(client, other_token, "Import attachment in another environment", 2)
        other = client.post("/dybot/mcp", headers=other_headers,
                            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                                "name": "dy_research_answers_import", "arguments": {
                                    "trace_id": other_trace_id, "path": receipt["path"], "module": "expense",
                                    "mode": "attachment_only"}}})
        assert other.json()["result"]["isError"]

        exported = call("dy_research_unanswered_export", module="expense", confirmed=True)
        workbook = Path(exported["path"]).read_bytes()
        xlsx = upload("正式答卷.xlsx", workbook)
        assert xlsx.status_code == 201
        imported = call("dy_research_answers_import", module="expense", mode="full_workbook", path=xlsx.json()["path"])
        assert imported["source_sha256"] == sha256(workbook).hexdigest() and imported["import_id"]


def test_memory_trace_upload_is_central_and_redacted(tmp_path, monkeypatch):
    store, token, _ = _setup(tmp_path, monkeypatch)
    with TestClient(create_app(store)) as client:
        trace_id = _start_trace(client, token, "Read project memory")
        response = client.post(
            "/api/mcp-traces/events",
            headers={"Authorization": f"Bearer {token}"},
            json={"trace_id": trace_id, "event": {
                "event": "memory.read", "tool": "dy_memory_read", "status": "ok",
                "memory_content": "private project contents", "span_id": "span-1",
            }},
        )
        assert response.status_code == 200
        trace = _rpc(client, token, "tools/call", {
            "name": "dy_trace_read", "arguments": {"trace_id": trace_id},
        }, 1)
        events = json.loads(trace.json()["result"]["content"][0]["text"])
        memory_event = next(event for event in events if event["event"] == "memory.read")
        assert "memory_content" not in memory_event


def test_workspace_is_derived_from_scope_and_write_uses_existing_scope_grant(tmp_path, monkeypatch):
    store, _, workspace_root = _setup(tmp_path, monkeypatch, can_write=False)
    workspace = workspace_for_scope(store.engine, "alice", "env-a", "scope-a")
    assert workspace == workspace_root / "scope-a"
    try:
        workspace_for_scope(store.engine, "alice", "env-a", "scope-a", write=True)
    except ValueError as exc:
        assert str(exc) == "Project data scope not found"
    else:
        raise AssertionError("A read-only scope must not authorize Superpowers write tools")


def test_official_answers_use_server_storage_across_sessions(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_templates import load_template

    store, token, root = _setup(tmp_path, monkeypatch, can_write=True)
    (root / "scope-a").rmdir()
    client_dir = tmp_path / "local-memory"
    client_dir.mkdir()
    monkeypatch.setenv("DY_WORKSPACE_ROOT", str(client_dir))
    template = load_template("expense")
    answer = {"question_id": template["questions"][0]["question_id"], "answer": "项目调研确认",
              "research_complete": False, "expected_revision": None}
    with TestClient(create_app(store)) as client:
        trace_id = _start_trace(client, token, "Save and verify official expense answers")
        save = _rpc(client, token, "tools/call", {"name": "dy_research_answers_save", "arguments": {
            "trace_id": trace_id, "module": "expense", "scope": "测试项目",
            "template_revision": template["revision"], "batch_id": "first-save", "confirmed": True,
            "answers": [answer],
        }}, 1).json()["result"]
        assert not save["isError"], save
        saved = json.loads(save["content"][0]["text"])
        assert Path(saved["path"]).is_relative_to(root / "scope-a")
        assert Path(saved["path"]).is_file()
    with TestClient(create_app(store)) as client:
        read = _rpc(client, token, "tools/call", {"name": "dy_module_memory_read", "arguments": {
            "trace_id": trace_id, "module": "expense", "scope_id": saved["scope_id"],
        }}, 1).json()["result"]
        assert not read["isError"], read
        data = json.loads(read["content"][0]["text"])
        assert data["answer_version"] == saved["answer_version"]
        assert any(row["answer"] == answer["answer"] for row in data["records"])
    assert not list(client_dir.iterdir())


def test_project_memory_browser_is_scoped_and_read_only(tmp_path, monkeypatch):
    store, _, root = _setup(tmp_path, monkeypatch)
    project = root / "scope-a"
    project.rmdir()
    path = "/api/superpowers/files/scope-a"
    with TestClient(create_app(store), base_url="https://testserver") as client:
        assert client.get(path).status_code == 401
        assert client.post("/api/session", json={"username": "alice", "password": "alice-long-password"}).is_success
        assert client.get(path).json() == []
        assert not project.exists()
        (project / "reports").mkdir(parents=True)
        (project / "reports" / "说明.md").write_text("正式答卷", encoding="utf-8")
        assert client.get(path).json() == [{"name": "reports", "directory": True, "size": None}]
        assert client.get(path, params={"path": "reports"}).json()[0]["name"] == "说明.md"
        preview = client.get(path, params={"path": "reports/说明.md"})
        assert preview.text == "正式答卷"
        assert preview.headers["content-type"].startswith("text/plain")
        assert preview.headers["content-disposition"].startswith("inline")
        download = client.get(path, params={"path": "reports/说明.md", "download": True})
        assert download.headers["content-disposition"].startswith("attachment")
        assert download.content == preview.content
        assert client.delete(path, params={"path": "reports/说明.md"}).status_code == 405
        assert client.get(path, params={"path": "../scope-b"}).status_code == 404
        store.add_environment("env-b", "Environment B", "https://odoo.example", "db-b", "odoo", "PASSWORD")
        ResearchAnswers(store.engine).register_scope("scope-b", "other", "env-b")
        assert client.get("/api/superpowers/files/scope-b").status_code == 404
        assert not (root / "scope-b").exists()


def test_trace_records_are_filtered_by_date_and_grouped_by_environment(tmp_path, monkeypatch):
    store, _, workspace_root = _setup(tmp_path, monkeypatch)
    (workspace_root / "scope-b").mkdir()
    store.add_environment("env-b", "Environment B", "https://odoo-b.example:443", "db-b", "odoo", "ODDO_PASSWORD")
    store.grant_environment("alice", "env-b")
    scopes = ResearchAnswers(store.engine)
    scopes.register_scope("scope-b", "project-b", "env-b")
    scopes.grant("scope-b", "alice", True)

    def timestamp(day):
        return int(datetime(2026, 6, day, 12, tzinfo=timezone.utc).timestamp() * 1000)

    with Session(store.engine) as db, db.begin():
        db.add_all([
            MCPTraceEvent(username="alice", environment_id="env-a", scope_id="scope-a",
                          trace_id="shared-trace", event={"event": "tool.end", "tool": "lookup"},
                          created_at_ms=timestamp(1)),
            MCPTraceEvent(username="alice", environment_id="env-b", scope_id="scope-b",
                          trace_id="shared-trace", event={"event": "tool.end", "tool": "read"},
                          created_at_ms=timestamp(2)),
        ])

    with TestClient(create_app(store), base_url="https://testserver") as client:
        login = client.post("/api/session", json={"username": "alice", "password": "alice-long-password"})
        assert login.is_success
        all_rows = client.get("/api/superpowers/traces").json()
        assert isinstance(all_rows, list), all_rows
        assert {(row["environment_id"], row["trace_id"]) for row in all_rows} == {
            ("env-a", "shared-trace"), ("env-b", "shared-trace"),
        }
        filtered = client.get("/api/superpowers/traces", params={
            "start_ms": timestamp(2) - 86_400_000,
            "end_ms": timestamp(2) + 86_400_000,
            "environment_id": "env-b",
        }).json()
        assert [(row["environment_id"], row["project"]) for row in filtered] == [("env-b", "project-b")]

        events = client.get("/api/superpowers/traces/shared-trace/events", params={
            "environment_id": "env-a", "scope_id": "scope-a",
        }).json()
        assert [event["tool"] for event in events] == ["lookup"]
        assert client.get("/api/superpowers/traces/shared-trace/events",
                          params={"scope_id": "scope-a"}).status_code == 404

        csrf_headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        assert client.delete("/api/superpowers/traces/shared-trace", params={
            "environment_id": "env-a", "scope_id": "scope-a",
        }).status_code == 403
        deleted = client.delete("/api/superpowers/traces/shared-trace", params={
            "environment_id": "env-a", "scope_id": "scope-a",
        }, headers=csrf_headers)
        assert deleted.status_code == 204
        remaining = client.get("/api/superpowers/traces").json()
        assert [(row["environment_id"], row["trace_id"]) for row in remaining] == [
            ("env-b", "shared-trace"),
        ]
        assert client.request("DELETE", "/api/superpowers/traces", json={"traces": [
            {"trace_id": "shared-trace", "environment_id": "env-b", "scope_id": "scope-b"},
        ]}).status_code == 403
        batch_deleted = client.request("DELETE", "/api/superpowers/traces", json={"traces": [
            {"trace_id": "shared-trace", "environment_id": "env-b", "scope_id": "scope-b"},
            {"trace_id": "missing-trace", "environment_id": "env-a", "scope_id": "scope-a"},
        ]}, headers=csrf_headers)
        assert batch_deleted.status_code == 200
        assert batch_deleted.json() == {"deleted_count": 1}
        assert client.get("/api/superpowers/traces").json() == []
