import asyncio
import json
import os
import socket
from io import BytesIO
from threading import Thread
from time import monotonic, sleep
from zipfile import ZipFile

import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from sqlalchemy import delete, update
from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.responses import Response

from dybot.api import create_app
from dybot.tools.catalog import Catalog
from dybot.plugin_management.deployments import PluginDeployments
from dybot.plugin_management.drafts import DraftChanges, PluginBaseline, PluginDraftConflict, PluginDrafts
from dybot.plugin_management.releases import RELEASE_CHECKS, PluginReleases
from dybot.plugin_management.project_data.research_answers import ResearchAnswers, ScopeMember
from dybot.runtime.runner import run_cycle, run_once, run_test_once
from dybot.runtime.store import EnvironmentGrant, Run, Store
from dybot.testbot.batches import Batches, ODOO_CHECK, ODOO_CHECK_REVISION


def test_mcp_catalog_respects_environment_grants_and_binding_scope(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'catalog.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    catalog = Catalog(store.engine)
    Batches(store.engine).register_odoo_check()
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    for environment in ("a", "b"):
        store.add_environment(environment, environment.upper(), "https://odoo.example",
                              environment, "odoo", "ODOO_PASSWORD")
        store.grant_environment("alice", environment)
        catalog.bind("check-" + environment, "environment-check", environment)
    store.grant_environment("bob", "b")
    alice, _ = store.issue("alice", "mcp")
    bob, _ = store.issue("bob", "mcp")

    with TestClient(create_app(store), base_url="https://testserver") as api:
        def rpc(token, method, params, path="/mcp"):
            return api.post(path, headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {token}",
            }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        tools_path = "/api/mcp/testbot/tools"
        assert api.get(tools_path).status_code == 401
        assert api.post("/api/session", json={"username": "bob", "password": "bob-password"}).is_success
        listed = api.get(tools_path).json()
        published = rpc(bob, "tools/list", {}).json()["result"]["tools"]
        assert {item["name"]: item["description"] for item in listed} == {
            tool["name"]: tool["description"] for tool in published if tool["name"].startswith("test_")
        }
        assert any(item["name"] == "test_batch_start" for item in listed)

        uri = {"uri": "dybot://mcp/catalog"}
        result = rpc(bob, "resources/read", uri).json()["result"]
        categories = json.loads(result["contents"][0]["text"])
        services = [service for category in categories for service in category["services"]]
        assert [binding["id"] for service in services for binding in service["bindings"]] == ["check-b"]

        path_a = "/mcp?binding_id=check-a"
        assert rpc(bob, "resources/read", uri, path_a).status_code == 404
        assert rpc(alice, "resources/read", uri, path_a + "&binding_id=check-b").status_code == 400
        assert rpc(alice, "resources/read", uri, "/mcp?binding_id=check-a&data_scope_id=scope-a").status_code == 400
        assert rpc(alice, "resources/read", uri, "/mcp?unknown=value").status_code == 400
        assert rpc(alice, "resources/read", uri, "/mcp?binding_id=check-a&binding_id=check-b").status_code == 400
        start = {"name": "environment_check_start", "arguments": {"environment_id": "b", "request_id": "x"}}
        assert rpc(alice, "tools/call", start, path_a).json()["result"]["isError"]
        accepted = rpc(alice, "tools/call", start).json()["result"]["structuredContent"]
        read = {"name": "run_get", "arguments": {"run_id": accepted["id"]}}
        assert rpc(alice, "tools/call", read, path_a).json()["result"]["isError"]
        start["arguments"] = {"environment_id": "a", "request_id": "bound-check"}
        queued = rpc(alice, "tools/call", start, path_a).json()["result"]["structuredContent"]
        target = {"environment_id": "a", "script_id": ODOO_CHECK, "revision": ODOO_CHECK_REVISION}
        single = {"name": "test_run_start", "arguments": {
            "environment_id": "a", "script_id": ODOO_CHECK,
            "script_revision": ODOO_CHECK_REVISION, "request_id": "bound-batch",
        }}
        batch_start = {"name": "test_batch_start", "arguments": {
            "targets": [target], "request_id": "bound-batch",
        }}
        submitted = rpc(alice, "tools/call", batch_start, path_a).json()["result"]
        assert not submitted["isError"], submitted
        queued_batch = json.loads(submitted["content"][0]["text"])
        assert catalog.set_binding_enabled("check-a", False, expected_revision=1)
        assert rpc(alice, "resources/read", uri, path_a).status_code == 404
        assert rpc(alice, "tools/call", read, "/mcp?binding_id=check-b").json()["result"]["structuredContent"] == accepted
        assert catalog.set_binding_enabled("check-a", True, expected_revision=2)
        assert rpc(alice, "tools/call", start, path_a).json()["result"]["structuredContent"] == queued
        replay = rpc(alice, "tools/call", single, path_a).json()["result"]["structuredContent"]
        assert replay == {"run_id": queued_batch["runs"][0]["id"], "batch_id": queued_batch["id"]}
        probed = []

        def probe(environment):
            probed.append(environment.id)
            return {"uid": 1}

        assert run_once(store, probe)
        assert run_once(store, probe)
        assert probed == ["b"]
        stale = store.get_run("alice", queued["id"])
        assert stale["status"] == "not_executed"
        assert stale["result"] == {"code": "binding_revision_conflict"}
        assert run_test_once(store, probe)
        assert probed == ["b"]
        report = rpc(alice, "tools/call", {
            "name": "test_report_get", "arguments": {"run_id": replay["run_id"]},
        }, path_a).json()["result"]["structuredContent"]
        assert report["result"]["result"] == "not_executed"
        assert report["result"]["diagnostic"] == "binding_revision_conflict"
        assert {item["name"] for item in report["reports"]} == {"report.html", "report.junit.xml"}
        for artifact in report["reports"]:
            content = Batches(store.engine).artifacts.read("alice", artifact["id"])[1]
            assert b"binding_revision_conflict" in content
        unbound = {**single, "arguments": {**single["arguments"], "request_id": "unbound-batch"}}
        assert not rpc(alice, "tools/call", unbound).json()["result"]["isError"]
        assert rpc(alice, "tools/call", unbound, path_a).json()["result"]["isError"]
        fresh_single = {**single, "arguments": {**single["arguments"], "request_id": "fresh-bound-batch"}}
        started = rpc(alice, "tools/call", fresh_single, path_a).json()["result"]["structuredContent"]
        assert run_test_once(store, probe)
        assert run_test_once(store, probe)
        assert probed == ["b", "a", "a"]
        assert store.get_run("alice", started["run_id"])["result"]["result"] == "passed"
        fresh = rpc(alice, "tools/call", {
            **start, "arguments": {**start["arguments"], "request_id": "fresh-bound-check"},
        }, path_a).json()["result"]["structuredContent"]
        assert run_once(store, probe)
        assert probed == ["b", "a", "a", "a"]
        assert store.get_run("alice", fresh["id"])["status"] == "succeeded"
        scoped, _ = store.issue("bob", "mcp", environment_id="b")
        auto = rpc(scoped, "tools/call", {"name": "environment_check_start",
                                         "arguments": {"request_id": "token-check"}})
        assert auto.json()["result"]["structuredContent"]["environment_id"] == "b"


def test_private_mcp_binding_forwards_live_http_and_isolates_sessions(tmp_path, monkeypatch, caplog):
    url = os.getenv("DYBOT_MCP_CATALOG_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'upstream.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("PRIVATE_MCP_TOKEN", "private-upstream-token")
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    catalog = Catalog(store.engine)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "ODOO_PASSWORD")
    for username in ("alice", "bob"):
        store.add_user(username, username + "-password")
        store.grant_environment(username, "a")
    alice, _ = store.issue("alice", "mcp")
    alice_other_token, _ = store.issue("alice", "mcp")
    bob, _ = store.issue("bob", "mcp")

    upstream = FastMCP("private-plugin", host="127.0.0.1", json_response=True)
    calls = []
    routes = []

    @upstream.tool()
    def dy_session_initialize(trace_id: str, source: str) -> dict[str, str]:
        calls.append((trace_id, source))
        return {"trace_id": trace_id, "source": source}

    @upstream.resource("file:///reports/summary.json", mime_type="application/json")
    def summary_resource() -> str:
        return json.dumps({"total": 200, "customer": "restricted"})

    handlers = upstream._mcp_server.request_handlers
    original_call = handlers[types.CallToolRequest]

    async def validate_tool(request):
        if (request.params.name == "dy_session_initialize"
                and request.params.arguments.get("source") != "startup"):
            raise McpError(types.ErrorData(code=-32602, message="Invalid source"))
        return await original_call(request)

    handlers[types.CallToolRequest] = validate_tool
    upstream_app = upstream.streamable_http_app()

    async def authenticated(scope, receive, send):
        if scope["type"] == "http" and Headers(scope=scope).get("authorization") != "Bearer private-upstream-token":
            await Response(status_code=401)(scope, receive, send)
            return
        if scope["type"] == "http":
            routes.append(scope["path"])
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}

        async def delayed_send(message):
            if message["type"] == "http.response.body":
                await asyncio.sleep(0.03)
            await send(message)

        await upstream_app(scope, receive, delayed_send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        catalog.bind_upstream("plugin-a", "private-plugin", "a", "alice", f"http://127.0.0.1:{port}/mcp",
                              "PRIVATE_MCP_TOKEN")
        server = uvicorn.Server(uvicorn.Config(authenticated, log_level="error"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 5
            while not server.started and worker.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            with TestClient(create_app(store), base_url="https://testserver") as api:
                path = "/mcp?binding_id=plugin-a"

                def rpc(token, method, params=None, session=None, *, notification=False, url=path):
                    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
                    if session:
                        headers.update({"Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-03-26"})
                    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
                    if not notification:
                        body["id"] = 1
                    return api.post(url, headers=headers, json=body)

                params = {"protocolVersion": "2025-03-26", "capabilities": {},
                          "clientInfo": {"name": "verification", "version": "1"}}
                service_url = "/mcp?service_id=private-plugin"
                assert rpc(alice, "initialize", params, url=service_url).status_code == 403
                scoped_bob, _ = store.issue("bob", "mcp", environment_id="a")
                assert rpc(scoped_bob, "initialize", params, url=service_url).status_code == 404
                scoped_alice, _ = store.issue("alice", "mcp", environment_id="a")
                assert rpc(scoped_alice, "initialize", params, url=service_url).json()["result"]["serverInfo"]["name"] == "private-plugin"
                hello = rpc(alice, "initialize", params)
                assert hello.json()["result"]["serverInfo"]["name"] == "private-plugin"
                session = hello.headers["mcp-session-id"]
                assert rpc(alice_other_token, "tools/list", session=session).status_code == 404
                assert rpc(bob, "initialize", params).status_code == 404
                uri = {"uri": "dybot://mcp/catalog"}
                assert "private-plugin" not in rpc(bob, "resources/read", uri, url="/mcp").text
                assert "private-plugin" in rpc(alice, "resources/read", uri, url="/mcp").text
                assert rpc(alice, "notifications/initialized", session=session, notification=True).status_code == 202
                discovered = rpc(alice, "tools/list", session=session).json()["result"]["tools"]
                assert [tool["name"] for tool in discovered] == ["dy_session_initialize"]
                arguments = {"trace_id": "debug-01", "source": "startup"}
                call = {"name": "dy_session_initialize", "arguments": arguments}
                assert rpc(alice, "tools/call", call, session).json()["result"]["structuredContent"] == arguments
                invalid = {**call, "arguments": {**arguments, "source": "invalid"}}
                assert rpc(alice, "tools/call", invalid, session).json()["error"]["code"] == -32602
                deleted = api.delete(path, headers={"Authorization": f"Bearer {alice}", "Mcp-Session-Id": session,
                                                    "MCP-Protocol-Version": "2025-03-26"})
                assert deleted.is_success
                assert rpc(alice, "tools/list", session=session).status_code == 404
                before_rotation = rpc(alice, "initialize", params).headers["mcp-session-id"]
                assert rpc(alice, "notifications/initialized", session=before_rotation,
                           notification=True).is_success
                monkeypatch.setenv("PRIVATE_MCP_TOKEN_ROTATED", "private-upstream-token")
                assert catalog.update_upstream(
                    "plugin-a", "alice", 1, f"http://127.0.0.1:{port}/rotated/mcp",
                    "PRIVATE_MCP_TOKEN_ROTATED",
                ) == 2
                assert rpc(alice, "tools/list", session=before_rotation).status_code == 404
                rotated = rpc(alice, "initialize", params).headers["mcp-session-id"]
                assert routes[-1] == "/rotated/mcp"
                assert rpc(alice, "notifications/initialized", session=rotated,
                           notification=True).is_success
                assert rpc(alice, "tools/list", session=rotated).is_success
                assert catalog.update_upstream(
                    "plugin-a", "alice", 2, f"http://127.0.0.1:{port}/rotated/mcp",
                    "PRIVATE_MCP_TOKEN_ROTATED",
                ) == 2
                assert catalog.update_upstream(
                    "plugin-a", "alice", 1, f"http://127.0.0.1:{port}/mcp", "PRIVATE_MCP_TOKEN",
                ) is False
                scopes = ResearchAnswers(store.engine)
                scopes.register_scope("plugin-scope", "private-plugin", "a")
                scopes.grant("plugin-scope", "alice", True)
                commit = "a" * 40
                with Session(store.engine) as db, db.begin():
                    db.add(PluginBaseline(scope_id="plugin-scope", commit=commit, files={
                        ".codex-plugin/plugin.json": '{"name": "example", "version": "1.0.0"}',
                        "skills/example/SKILL.md": "Version 1",
                        "hooks/hooks.json": '{"hooks": {}}',
                    }))
                drafts = PluginDrafts(store.engine)
                draft = drafts.create("alice", "plugin-scope", commit)
                drafts.save("alice", "plugin-scope", draft["id"], DraftChanges(
                    expected_revision=1, files={"skills/example/SKILL.md": "Version 2"},
                ))
                releases = PluginReleases(store.engine)
                deployments = PluginDeployments(store.engine)
                for revision in (1, 2):
                    version = f"v{revision}"
                    content, digest = releases.export_candidate("plugin-scope", draft["id"], revision)
                    if revision == 1:
                        installed = tmp_path / "installed"
                        with ZipFile(BytesIO(content)) as archive:
                            archive.extractall(installed)
                    releases.record_test("plugin-scope", draft["id"], revision, digest,
                                         b'<testsuite><testcase name="test"/></testsuite>', 0)
                    for check in RELEASE_CHECKS:
                        releases.record_release_check("plugin-scope", draft["id"], revision, check, digest,
                                                      b'<testsuite><testcase name="test"/></testsuite>', 0)
                    releases.publish("plugin-scope", draft["id"], revision, version)
                    deployments.register("plugin-a", "alice", version, "plugin-scope", "plugin-scope",
                                         f"http://127.0.0.1:{port}/{version}/mcp", "PRIVATE_MCP_TOKEN", digest)

                deployments.activate("plugin-a", "plugin-scope", "v1", 0)
                assert deployments.verify_host("plugin-a", "alice", 1, installed)["files"] == 3
                assert deployments.status("alice", "plugin-a")["host_verified"] is True
                hook = installed / "hooks" / "hooks.json"
                original_hook = hook.read_bytes()
                hook.write_bytes(b"tampered")
                with pytest.raises(ValueError, match="Installed plugin file does not match"):
                    deployments.verify_host("plugin-a", "alice", 1, installed)
                assert deployments.status("alice", "plugin-a")["host_verified"] is False
                hook.write_bytes(original_hook)
                deployments.verify_host("plugin-a", "alice", 1, installed)
                old = rpc(alice, "initialize", params).headers["mcp-session-id"]
                assert routes[-1] == "/v1/mcp"
                assert rpc(alice, "notifications/initialized", session=old, notification=True).is_success
                deployments.activate("plugin-a", "plugin-scope", "v2", 1)
                session = rpc(alice, "initialize", params).headers["mcp-session-id"]
                assert routes[-1] == "/v2/mcp"
                assert rpc(alice, "tools/list", session=old).is_success
                assert routes[-1] == "/v1/mcp"
                with pytest.raises(PluginDraftConflict, match="selection changed"):
                    deployments.activate("plugin-a", "plugin-scope", "v1", 1)
                deployments.activate("plugin-a", "plugin-scope", "v1", 2)
                assert rpc(alice, "initialize", params).is_success
                assert routes[-1] == "/v1/mcp"
                assert deployments.status("alice", "plugin-a")["host_verified"] is False
                with pytest.raises(PluginDraftConflict, match="selection or binding changed"):
                    deployments.verify_host("plugin-a", "alice", 1, installed)
                deployments.verify_host("plugin-a", "alice", 3, installed)
                assert deployments.status("alice", "plugin-a")["host_verified"] is True
                revoked = rpc(alice_other_token, "initialize", params).headers["mcp-session-id"]
                assert rpc(alice_other_token, "notifications/initialized", session=revoked, notification=True).is_success
                store.revoke(alice_other_token, "mcp", "alice")
                assert rpc(alice_other_token, "tools/call", call, revoked).status_code == 401
                grant_session = rpc(alice, "initialize", params).headers["mcp-session-id"]
                assert rpc(alice, "notifications/initialized", session=grant_session,
                           notification=True).is_success
                with Session(store.engine) as db, db.begin():
                    db.delete(db.get(EnvironmentGrant, ("alice", "a")))
                assert rpc(alice, "tools/list", session=grant_session).status_code == 404
                store.grant_environment("alice", "a")
                alice_session = api.post("/api/session", json={
                    "username": "alice", "password": "alice-password",
                }).json()["csrf_token"]
                calls_response = api.get("/api/mcp/bindings/plugin-a/calls",
                                         headers={"X-CSRF-Token": alice_session})
                assert calls_response.status_code == 200
                call_records = calls_response.json()
                assert any(item["tool_name"] == "dy_session_initialize"
                           and item["status_code"] == 200 and item["binding_revision"] == 1
                           and item["duration_ms"] >= 20
                           for item in call_records)
                assert any(item["rpc_method"] == "tools/call" and item["tool_name"] == "dy_session_initialize"
                           for item in call_records)
                assert {item["plugin_version"] for item in call_records} >= {None, "v1", "v2"}
                assert "debug-01" not in calls_response.text
                with monkeypatch.context() as patch:
                    def fail_audit(self, **kwargs):
                        raise OSError("audit database unavailable")

                    patch.setattr(Catalog, "record_call", fail_audit)
                    assert rpc(alice, "tools/call", call, grant_session).json()["result"][
                        "structuredContent"] == arguments
                assert "Could not persist MCP call metadata" in caplog.text
                assert "private-upstream-token" not in caplog.text
                with TestClient(create_app(store), base_url="https://testserver") as bob_api:
                    bob_session = bob_api.post("/api/session", json={
                        "username": "bob", "password": "bob-password",
                    }).json()["csrf_token"]
                    bob_calls = bob_api.get("/api/mcp/bindings/plugin-a/calls",
                                            headers={"X-CSRF-Token": bob_session})
                    assert bob_calls.status_code == 200 and bob_calls.json() == []
                assert catalog.set_binding_enabled("plugin-a", False, 2)
                assert rpc(alice, "tools/list", session=session).status_code == 404
                assert rpc(alice, "tools/call", call, session).status_code == 404
                denied = rpc(alice, "initialize", params)
                assert denied.status_code == 404
                assert "private-plugin" not in rpc(alice, "resources/read", uri, url="/mcp").text
                assert calls == [("debug-01", "startup"), ("debug-01", "startup")]
                audit = api.get("/api/mcp/bindings/plugin-a/calls",
                                headers={"X-CSRF-Token": alice_session}).json()
                assert any(item["status_code"] == 404 and item["binding_revision"] == 3
                           and item["http_method"] == "POST" for item in audit)

                @upstream.tool()
                def read_total() -> dict[str, int]:
                    return {"total": 200}

                assert catalog.set_binding_enabled("plugin-a", True, 3)
                first_release = catalog.refresh_upstream_contract("plugin-a", "alice", 4, expected_selection=3)
                assert routes[-1] == "/v1/mcp"
                assert first_release["revision"] == 5
                assert catalog.configure_collection(
                    "plugin-a", "alice", 5, "read_total", ["total"], expected_selection=3,
                ) == 6
                resource_uri = "file:///reports/summary.json"
                assert catalog.configure_resource_collection(
                    "plugin-a", "alice", 6, resource_uri, ["total"], expected_selection=3,
                ) == 7

                def collect_release(revision, sequence, request_id):
                    return rpc(alice, "tools/call", {
                        "name": "mcp_tool_collection_start", "arguments": {"data": {
                            "binding_id": "plugin-a", "expected_revision": revision,
                            "expected_selection": sequence, "tool": "read_total", "request_id": request_id,
                        }},
                    }, url="/mcp").json()["result"]

                v1 = collect_release(7, 3, "release-v1")["structuredContent"]
                assert run_cycle(store, once=True)
                assert routes[-1] == "/v1/mcp"
                artifact_v1 = store.get_run("alice", v1["id"])["result"]["artifact"]
                content_v1 = Batches(store.engine).artifacts.read("alice", artifact_v1["id"])[1]
                assert json.loads(content_v1)["plugin_version"] == "v1"
                resource_v1 = rpc(alice, "tools/call", {
                    "name": "mcp_tool_collection_start", "arguments": {"data": {
                        "binding_id": "plugin-a", "expected_revision": 7, "expected_selection": 3,
                        "resource_uri": resource_uri, "request_id": "release-v1-resource",
                    }},
                }, url="/mcp").json()["result"]["structuredContent"]
                assert run_cycle(store, once=True)
                assert routes[-1] == "/v1/mcp"
                resource_artifact_v1 = store.get_run("alice", resource_v1["id"])["result"]["artifact"]
                resource_content_v1 = Batches(store.engine).artifacts.read("alice", resource_artifact_v1["id"])[1]
                assert json.loads(resource_content_v1)["plugin_version"] == "v1"
                assert json.loads(resource_content_v1)["data"] == {"total": 200}
                stale_release = collect_release(7, 3, "stale-release")["structuredContent"]
                deployments.activate("plugin-a", "plugin-scope", "v2", 3)
                count = len(routes)
                assert run_cycle(store, once=True)
                assert len(routes) == count
                assert store.get_run("alice", stale_release["id"])["result"] == {"code": "binding_revision_conflict"}
                assert collect_release(7, 3, "new-stale-release")["isError"]
                assert collect_release(7, 4, "release-v2")["isError"]
                second_release = catalog.refresh_upstream_contract("plugin-a", "alice", 7, expected_selection=4)
                assert routes[-1] == "/v2/mcp"
                assert second_release["revision"] == 8
                assert second_release["tool_schema_digest"] == first_release["tool_schema_digest"]
                assert catalog.configure_collection(
                    "plugin-a", "alice", 8, "read_total", ["total"], expected_selection=4,
                ) == 9
                assert catalog.configure_resource_collection(
                    "plugin-a", "alice", 9, resource_uri, ["total"], expected_selection=4,
                ) == 10
                v2 = collect_release(10, 4, "release-v2")["structuredContent"]
                assert run_cycle(store, once=True)
                assert routes[-1] == "/v2/mcp"
                artifact_v2 = store.get_run("alice", v2["id"])["result"]["artifact"]
                content_v2 = Batches(store.engine).artifacts.read("alice", artifact_v2["id"])[1]
                assert json.loads(content_v2)["plugin_version"] == "v2"
                resource_v2 = rpc(alice, "tools/call", {
                    "name": "mcp_tool_collection_start", "arguments": {"data": {
                        "binding_id": "plugin-a", "expected_revision": 10, "expected_selection": 4,
                        "resource_uri": resource_uri, "request_id": "release-v2-resource",
                    }},
                }, url="/mcp").json()["result"]["structuredContent"]
                assert run_cycle(store, once=True)
                assert routes[-1] == "/v2/mcp"
                resource_artifact_v2 = store.get_run("alice", resource_v2["id"])["result"]["artifact"]
                resource_content_v2 = Batches(store.engine).artifacts.read("alice", resource_artifact_v2["id"])[1]
                assert json.loads(resource_content_v2)["plugin_version"] == "v2"
                stale_on_rollback = collect_release(10, 4, "stale-on-rollback")["structuredContent"]
                deployments.activate("plugin-a", "plugin-scope", "v1", 4)
                count = len(routes)
                assert run_cycle(store, once=True)
                assert len(routes) == count
                assert store.get_run("alice", stale_on_rollback["id"])["result"] == {
                    "code": "binding_revision_conflict",
                }
                restored = collect_release(10, 5, "restored-v1")["structuredContent"]
                assert run_cycle(store, once=True)
                assert routes[-1] == "/v1/mcp"
                assert store.get_run("alice", restored["id"])["status"] == "succeeded"
                with Session(store.engine) as db, db.begin():
                    db.execute(delete(ScopeMember).where(ScopeMember.scope_id == "plugin-scope"))
                assert store.get_run("alice", v2["id"]) is None
                assert Batches(store.engine).artifacts.read("alice", artifact_v2["id"]) is None
                assert store.get_run("alice", resource_v2["id"]) is None
                assert Batches(store.engine).artifacts.read("alice", resource_artifact_v2["id"]) is None
                assert collect_release(8, 4, "release-v2")["isError"]
                upstream.remove_tool("read_total")

                endpoint = f"http://127.0.0.1:{port}/contract"
                catalog.bind_upstream("contract-a", "private-contract", "a", "alice",
                                      endpoint, "PRIVATE_MCP_TOKEN")
                contract_path = "/mcp?binding_id=contract-a"

                @upstream._mcp_server.list_tools()
                async def paginated_tools(request: types.ListToolsRequest) -> types.ListToolsResult:
                    if request.params and request.params.cursor == "next":
                        return types.ListToolsResult(tools=await upstream.list_tools())
                    return types.ListToolsResult(tools=[], nextCursor="next")

                first = catalog.refresh_upstream_contract("contract-a", "alice", 1)
                assert first["revision"] == 2
                assert len(first["tool_schema_digest"]) == 64
                assert catalog.refresh_upstream_contract("contract-a", "alice", 2) == first
                old_session = rpc(alice, "initialize", params, url=contract_path).headers["mcp-session-id"]

                collected = []

                def revised_contract(trace_id: int, source: str) -> dict[str, str]:
                    collected.append(trace_id)
                    return {"trace_id": str(trace_id), "source": source}

                upstream.remove_tool("dy_session_initialize")
                upstream.add_tool(revised_contract, name="dy_session_initialize")
                changed = catalog.refresh_upstream_contract("contract-a", "alice", 2)
                assert changed["revision"] == 3
                assert changed["tool_schema_digest"] != first["tool_schema_digest"]
                assert rpc(alice, "tools/list", session=old_session, url=contract_path).status_code == 404
                with pytest.raises(ValueError, match="Binding revision conflict"):
                    catalog.refresh_upstream_contract("contract-a", "alice", 2)
                with pytest.raises(ValueError, match="not found for this account"):
                    catalog.refresh_upstream_contract("contract-a", "bob", 3)
                monkeypatch.setenv("PRIVATE_MCP_TOKEN", "rejected-token")
                with pytest.raises(ValueError, match="Could not discover"):
                    catalog.refresh_upstream_contract("contract-a", "alice", 3)
                binding, registration = catalog.resolve_upstream("alice", "contract-a")
                assert binding.revision == 3
                assert registration.tool_schema_digest == changed["tool_schema_digest"]
                monkeypatch.setenv("PRIVATE_MCP_TOKEN", "private-upstream-token")

                def collect(token, revision, request_id, trace_id=42):
                    return rpc(token, "tools/call", {
                        "name": "mcp_tool_collection_start",
                        "arguments": {"data": {
                            "binding_id": "contract-a", "expected_revision": revision,
                            "tool": "dy_session_initialize", "arguments": {"trace_id": trace_id, "source": "startup"},
                            "request_id": request_id,
                        }},
                    }, url="/mcp").json()["result"]

                assert collect(alice, 3, "collect")["isError"]
                assert catalog.configure_collection(
                    "contract-a", "alice", 3, "dy_session_initialize", ["trace_id"],
                ) == 4
                assert collect(bob, 4, "collect")["isError"]
                pending = collect(alice, 4, "collect")["structuredContent"]
                assert collect(alice, 4, "collect")["structuredContent"] == pending
                assert collect(alice, 4, "collect", 43)["isError"]
                assert not run_once(store)
                assert run_cycle(store, once=True)
                assert collected == [42]
                artifact = store.get_run("alice", pending["id"])["result"]["artifact"]
                assert store.get_run("bob", pending["id"]) is None
                assert Batches(store.engine).artifacts.read("bob", artifact["id"]) is None
                _, body = Batches(store.engine).artifacts.read("alice", artifact["id"])
                evidence = json.loads(body)
                assert evidence["data"] == {"trace_id": "42"}
                assert evidence["binding_revision"] == 4
                assert evidence["tool_schema_digest"] == changed["tool_schema_digest"]

                resource_uri = "file:///reports/summary.json"
                assert "resource_schema_digest" in changed
                assert catalog.configure_resource_collection(
                    "contract-a", "alice", 4, resource_uri, ["total"],
                ) == 5

                def collect_resource(request_id, uri=resource_uri):
                    return rpc(alice, "tools/call", {
                        "name": "mcp_tool_collection_start", "arguments": {"data": {
                            "binding_id": "contract-a", "expected_revision": 5,
                            "resource_uri": uri, "request_id": request_id,
                        }},
                    }, url="/mcp").json()["result"]

                assert collect_resource("resource-unapproved", "file:///private/secret.json")["isError"]
                resource_run = collect_resource("resource-approved")["structuredContent"]
                assert run_cycle(store, once=True)
                resource_artifact = store.get_run("alice", resource_run["id"])["result"]["artifact"]
                resource_data = json.loads(Batches(store.engine).artifacts.read("alice", resource_artifact["id"])[1])
                assert resource_data["resource_uri"] == resource_uri
                assert resource_data["resource_schema_digest"] == changed["resource_schema_digest"]
                assert resource_data["mime_type"] == "application/json"
                assert resource_data["data"] == {"total": 200}
                stale_resource = collect_resource("stale-resource")["structuredContent"]

                @upstream.resource("file:///reports/new.json", mime_type="application/json")
                def new_resource() -> str:
                    return json.dumps({"value": "new"})

                assert run_cycle(store, once=True)
                stale_resource = store.get_run("alice", stale_resource["id"])
                assert stale_resource["status"] == "not_executed"
                assert stale_resource["result"] == {"code": "binding_revision_conflict"}

                stale = collect(alice, 5, "stale")["structuredContent"]
                upstream.remove_tool("dy_session_initialize")
                upstream.add_tool(dy_session_initialize)
                assert run_cycle(store, once=True)
                stale = store.get_run("alice", stale["id"])
                assert stale["status"] == "not_executed"
                assert stale["result"] == {"code": "binding_revision_conflict"}
                assert len(calls) == 2

                revoked = collect(alice, 5, "revoked")["structuredContent"]
                with Session(store.engine) as db, db.begin():
                    db.delete(db.get(EnvironmentGrant, ("alice", "a")))
                assert run_cycle(store, once=True)
                store.grant_environment("alice", "a")
                assert store.get_run("alice", revoked["id"])["result"] == {"code": "authorization_revoked"}

                expired = collect(alice, 5, "expired")["structuredContent"]
                with Session(store.engine) as db, db.begin():
                    db.execute(update(Run).where(Run.id == expired["id"]).values(status="running", lease_until=0))
                assert run_cycle(store, once=True)
                assert store.get_run("alice", expired["id"])["result"] == {"code": "tool_execution_unknown"}
                assert not run_cycle(store, once=True)
                assert len(calls) == 2
                rotated = collect(alice, 5, "rotated")["structuredContent"]
                assert catalog.update_upstream(
                    "contract-a", "alice", 5, endpoint + "-new", "PRIVATE_MCP_TOKEN",
                ) == 6
                assert catalog.resolve_upstream("alice", "contract-a")[1].tool_schema_digest is None
                assert run_cycle(store, once=True)
                assert store.get_run("alice", rotated["id"])["result"] == {"code": "binding_revision_conflict"}
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive()
        command.check(Config("alembic.ini"))
