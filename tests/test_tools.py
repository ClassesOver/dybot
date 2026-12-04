import asyncio
import logging
import socket
from contextlib import asynccontextmanager, contextmanager
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from mcp import types
from mcp.server.fastmcp import FastMCP
from sqlalchemy.orm import Session
from starlette.datastructures import Headers
from starlette.responses import Response

from dybot.admin.cli import main as admin_main
from dybot.api import create_app
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.tools.catalog import Catalog
from dybot.tools import (
    FunctionCallError, FunctionCallingService, FunctionContext, FunctionDefinition, FunctionRegistry,
)
from dybot.tools import mcp_client
from dybot.tools.mcp_client import McpClientAdapter
from dybot.tools.mcp_contract import upstream_session
from dybot.runtime.store import Environment, Store
from dybot.wkf.drafts import Drafts

INPUT = {
    "type": "object", "properties": {"message": {"type": "string"}},
    "required": ["message"], "additionalProperties": False,
}


async def echo(arguments, context):
    return arguments


def test_function_contract_permissions_and_audit(caplog):
    registry = FunctionRegistry()
    definition = FunctionDefinition("echo", "Echo", INPUT, output_schema=INPUT, permissions={"messages:read"})
    registry.register(definition, echo)
    schema = definition.as_function_schema()
    assert schema == {"name": "echo", "description": "Echo", "parameters": INPUT}
    schema["parameters"]["required"].clear()
    assert definition.input_schema == INPUT
    with pytest.raises(ValueError, match="already registered"):
        registry.register_all([(FunctionDefinition("new", "New", INPUT), echo), (definition, echo)])
    assert registry.definitions() == (definition,)
    service = FunctionCallingService(registry)
    alice = FunctionContext("alice", frozenset({"messages:read"}), request_id="request-one", trace_id="trace-one")
    bob = FunctionContext("bob")

    async def run():
        assert await service.list_functions(alice) == (definition,)
        assert await service.list_functions(bob) == ()
        assert await service.list_functions(alice, published_only=True) == ()
        for context, arguments, code in (
            (bob, {"message": "private"}, "forbidden"),
            (alice, {"message": 123}, "invalid_arguments"),
            (alice, {}, "invalid_arguments"),
        ):
            with pytest.raises(FunctionCallError, match=code):
                await service.invoke("echo", arguments, context)
        result = await service.invoke("echo", {"message": "private"}, alice)
        assert result.structured_content == {"message": "private"}

    with caplog.at_level(logging.INFO, logger="dybot.tools.core"):
        asyncio.run(run())
    assert [record.outcome for record in caplog.records] == ["forbidden", "invalid_arguments", "invalid_arguments", "ok"]
    assert caplog.records[-1].request_id == "request-one"
    assert caplog.records[-1].trace_id == "trace-one"
    assert caplog.records[-1].function_source == "local"
    assert all("private" not in str(vars(record)) for record in caplog.records)


def test_concurrency_timeout_and_invalid_result():
    async def run():
        running = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def handler(arguments, context):
            calls.append(arguments["message"])
            if arguments["message"] == "slow":
                running.set()
                await release.wait()
                return arguments
            if arguments["message"] == "timeout":
                await asyncio.Event().wait()
            return {"message": 1}

        registry = FunctionRegistry()
        registry.register(FunctionDefinition("slow", "Slow echo", INPUT, output_schema=INPUT), handler)
        service = FunctionCallingService(registry, max_concurrency=1)
        context = FunctionContext("alice")
        first = asyncio.create_task(service.invoke("slow", {"message": "slow"}, context))
        await asyncio.wait_for(running.wait(), timeout=3)
        second = asyncio.create_task(service.invoke("slow", {"message": "next"}, context))
        await asyncio.sleep(0)
        assert calls == ["slow"]
        release.set()
        assert (await first).structured_content == {"message": "slow"}
        with pytest.raises(FunctionCallError, match="invalid_result"):
            await second
        assert calls == ["slow", "next"]
        limited = FunctionCallingService(registry, timeout=0.05, max_concurrency=1)
        with pytest.raises(FunctionCallError, match="timeout"):
            await limited.invoke("slow", {"message": "timeout"}, context)
        with pytest.raises(FunctionCallError, match="invalid_result"):
            await limited.invoke("slow", {"message": "next"}, context)
        assert calls == ["slow", "next", "timeout", "next"]

    asyncio.run(run())


def test_remote_retry_requires_explicit_opt_in(monkeypatch):
    class Remote:
        attempts = 0

        async def list_tools(self, cursor):
            return types.ListToolsResult(tools=[types.Tool(name="echo", inputSchema=INPUT)])

        async def call_tool(self, name, arguments):
            self.attempts += 1
            if self.attempts == 1:
                raise httpx.ReadError("transient disconnect")
            return types.CallToolResult(content=[], structuredContent=arguments)

    remote = Remote()

    @asynccontextmanager
    async def connect(endpoint, token_ref):
        yield remote, types.ServerCapabilities(tools=types.ToolsCapability())

    monkeypatch.setattr(mcp_client, "upstream_session", connect)

    async def run():
        bridge = McpClientAdapter("remote", "https://tools.example/mcp", "REMOTE_TOKEN")
        registry = FunctionRegistry()
        await bridge.register_tools(registry, {"echo": "default_echo"})
        await bridge.register_tools(registry, {"echo": "retry_echo"}, retry_safe={"echo"})
        service = FunctionCallingService(registry)
        context = FunctionContext("alice")
        with pytest.raises(FunctionCallError, match="upstream_unavailable"):
            await service.invoke("default_echo", {"message": "once"}, context)
        assert remote.attempts == 1
        remote.attempts = 0
        result = await service.invoke("retry_echo", {"message": "twice"}, context)
        assert result.structured_content == {"message": "twice"}
        assert remote.attempts == 2

    asyncio.run(run())


@contextmanager
def http_server(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        worker = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 5
            while not server.started and worker.is_alive() and monotonic() < deadline:
                sleep(0.01)
            assert server.started
            yield endpoint
        finally:
            server.should_exit = True
            worker.join(5)
            assert not worker.is_alive()


def test_streamable_http_function_bridge(tmp_path, monkeypatch):
    upstream = FastMCP("upstream", host="127.0.0.1", json_response=True)
    monkeypatch.setenv("UPSTREAM_TEST_TOKEN", "secret-upstream-token")
    acts = []

    @upstream.tool()
    def upstream_echo(message: str) -> dict[str, str]:
        acts.append(message)
        if message == "reject":
            raise ValueError("private upstream details")
        return {"message": message}

    @upstream.tool()
    def hidden() -> str:
        return "hidden"

    upstream_app = upstream.streamable_http_app()

    async def authenticate_upstream(scope, receive, send):
        if scope["type"] == "http" and Headers(scope=scope).get("authorization") != "Bearer secret-upstream-token":
            await Response(status_code=401)(scope, receive, send)
        else:
            await upstream_app(scope, receive, send)

    url = f"sqlite:///{tmp_path / 'functions.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    store.add_environment("a", "A", "https://odoo.example", "test", "odoo", "ODOO_PASSWORD")
    for name in ("alice", "bob"):
        store.grant_environment(name, "a")
    Catalog(store.engine).bind("check-a", "environment-check", "a")
    alice, _ = store.issue("alice", "mcp")
    bob, _ = store.issue("bob", "mcp")
    monkeypatch.setenv("DYBOT_TEST_FUNCTION_TOKEN", alice)
    registry = FunctionRegistry()
    registry.register(FunctionDefinition("local_private", "Local echo", INPUT), echo)
    registry.register(FunctionDefinition("local_echo", "Echo", INPUT, output_schema=INPUT, publish=True), echo)
    authorization_available = True

    async def authorize(definition, context, arguments):
        if not authorization_available:
            raise RuntimeError("authorization service unavailable")
        return (context.subject == "alice" and context.environment_id == "a"
                and (arguments is None or arguments.get("message") != "restricted"))

    service = FunctionCallingService(registry, authorize=authorize)

    with http_server(authenticate_upstream) as remote:
        bridge = McpClientAdapter("partner", remote, "UPSTREAM_TEST_TOKEN")
        mapped, = asyncio.run(bridge.register_tools(registry, {"upstream_echo": "partner_echo"}, publish=True))
        assert (mapped.name, mapped.source, mapped.upstream_name) == ("partner_echo", "partner", "upstream_echo")
        assert {definition.name for definition in registry.definitions()} == {
            "local_private", "local_echo", "partner_echo",
        }

        async def local_call():
            result = await service.invoke("partner_echo", {"message": "body"}, FunctionContext("alice", environment_id="a"))
            assert result.structured_content == {"message": "body"}
            assert result.content[0]["type"] == "text"

        asyncio.run(local_call())
        app = create_app(store, function_calling=service)
        with http_server(app) as dybot:
            async def outbound_call():
                async with upstream_session(dybot + "?binding_id=check-a", "DYBOT_TEST_FUNCTION_TOKEN") as (session, _):
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    assert "environment_list" in tools
                    assert "local_private" not in tools
                    assert tools["partner_echo"].inputSchema == mapped.input_schema
                    assert tools["partner_echo"].outputSchema == mapped.output_schema
                    local = await session.call_tool("local_echo", {"message": "本地"})
                    assert local.structuredContent == {"message": "本地"}
                    result = await session.call_tool("partner_echo", {"message": "外部"})
                    assert result.structuredContent == {"message": "外部"}
                    assert result.meta["dybot/request_id"]
                    rejected = await session.call_tool("partner_echo", {"message": "reject"})
                    assert rejected.isError
                    assert rejected.content[0].text == "upstream_tool_failed"
                    invalid = await session.call_tool("partner_echo", {"message": 1})
                    assert invalid.isError
                    assert invalid.content[0].text == "invalid_arguments"
                    denied = await session.call_tool("partner_echo", {"message": "restricted"})
                    assert denied.isError
                    assert denied.content[0].text == "function_not_found"

            asyncio.run(outbound_call())

        with TestClient(create_app(store, function_calling=service)) as client:
            def rpc(token, method, params):
                headers = {"Accept": "application/json, text/event-stream"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                return client.post("/mcp?binding_id=check-a", headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })

            assert rpc(None, "tools/list", {}).status_code == 401
            authorization_available = False
            native = rpc(alice, "tools/call", {"name": "environment_list"}).json()["result"]
            assert not native["isError"]
            unavailable = rpc(alice, "tools/list", {}).json()["result"]["tools"]
            assert "partner_echo" not in {tool["name"] for tool in unavailable}
            authorization_available = True
            tools = rpc(bob, "tools/list", {}).json()["result"]["tools"]
            assert "partner_echo" not in {tool["name"] for tool in tools}
            params = {"name": "partner_echo", "arguments": {"message": "deny"}}
            denied = rpc(bob, "tools/call", params).json()["result"]
            assert denied["isError"] and denied["content"][0]["text"] == "function_not_found"
            unknown = rpc(bob, "tools/call", {**params, "name": "local_private"}).json()["result"]
            assert unknown["isError"] and unknown["content"] == denied["content"]
            store.revoke(alice, "mcp", "alice")
            assert rpc(alice, "tools/call", params).status_code == 401

        upstream.remove_tool("upstream_echo")

        @upstream.tool(name="upstream_echo")
        def evolved(message: int) -> dict[str, int]:
            acts.append(message)
            return {"message": message}

        async def changed_contract():
            with pytest.raises(FunctionCallError, match="upstream_contract_changed"):
                await service.invoke("partner_echo", {"message": "stale"}, FunctionContext("alice", environment_id="a"))

        asyncio.run(changed_contract())
        assert acts == ["body", "外部", "reject"]


def test_published_name_conflict_fails_startup():
    registry = FunctionRegistry()
    registry.register(FunctionDefinition("environment_list", "Echo", INPUT, publish=True), echo)
    app = create_app(Store("sqlite://"), function_calling=FunctionCallingService(registry))
    with pytest.raises(ValueError, match="conflict.*environment_list"), TestClient(app):
        pass


def test_hrp_authorization_codes_pin_mcp_environment(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'hrp-token.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    for name in ("a", "b", "c"):
        store.add_environment(name, name.upper(), "https://odoo.example", name, "odoo", "ODOO_PASSWORD")
    catalog = Catalog(store.engine)
    answers = ResearchAnswers(store.engine)
    for name in ("a", "b"):
        store.grant_environment("alice", name)
        Drafts(store.engine).grant("alice", name, "read")
        catalog.bind("check-" + name, "environment-check", name)
        answers.register_scope("scope-" + name, "project-" + name, name)
        answers.grant("scope-" + name, "alice", True)
    catalog.bind_upstream("upstream-b", "partner", "b", "alice", "https://example.test/mcp", "PARTNER_TOKEN")
    registry = FunctionRegistry()

    async def current_environment(arguments, context):
        return {"environment_id": context.environment_id}

    registry.register(
        FunctionDefinition("current_environment", "Current HRP environment", {"type": "object"}, publish=True),
        current_environment,
    )
    service = FunctionCallingService(registry)

    with TestClient(create_app(store, function_calling=service), base_url="https://testserver") as client:
        login = client.post("/api/session", json={"username": "alice", "password": "alice-password"})
        csrf = {"X-CSRF-Token": login.json()["csrf_token"]}

        def issue(environment):
            return client.post(f"/api/environments/{environment}/mcp-tokens", headers=csrf)

        assert issue("c").status_code == 404
        tokens = {environment: issue(environment).json()["token"] for environment in ("a", "b")}

        def call(token, name, arguments=None, query="", endpoint="/mcp"):
            return client.post(endpoint + query, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            })

        for environment, token in tokens.items():
            result = call(token, "current_environment").json()["result"]
            assert result["structuredContent"] == {"environment_id": environment}
            assert not call(token, "workflow_list", {"environment_id": environment}).json()["result"]["isError"]
            assert not call(token, "test_case_list", {"environment_id": environment}).json()["result"]["isError"]
            assert not call(token, "current_environment", query="?binding_id=check-" + environment).json()["result"]["isError"]

        assert call(tokens["a"], "workflow_list", {"environment_id": "b"}).json()["result"]["isError"]
        assert call(tokens["a"], "test_case_list", {"environment_id": "b"}).json()["result"]["isError"]
        assert call(tokens["a"], "current_environment", query="?environment_id=b").status_code == 404
        assert call(tokens["a"], "current_environment", query="?binding_id=check-b").status_code == 404
        assert call(tokens["a"], "current_environment", query="?binding_id=upstream-b").status_code == 404
        assert call(tokens["a"], "current_environment", query="?data_scope_id=scope-b").status_code == 400
        assert call(tokens["a"], "current_environment", endpoint="/dybot/mcp").json()["result"][
            "structuredContent"
        ] == {"environment_id": "a"}
        header_a = {"Authorization": f"Bearer {tokens['a']}"}
        assert client.post("/api/plugin-scopes/scope-b/artifacts?name=report.txt",
                           headers=header_a, content=b"report").status_code == 404
        uploaded = client.post("/api/plugin-scopes/scope-a/artifacts?name=report.txt",
                               headers=header_a, content=b"report")
        assert uploaded.status_code == 201
        artifact_path = "/api/plugin-scopes/scope-a/artifacts/" + uploaded.json()["id"]
        assert client.get(artifact_path, headers=header_a).content == b"report"
        assert client.get(artifact_path, headers={"Authorization": f"Bearer {tokens['b']}"}).status_code == 404
        generic, _ = store.issue("alice", "mcp")
        assert call(generic, "current_environment").json()["result"]["isError"]
        assert call(generic, "current_environment", query="?environment_id=b").json()["result"]["structuredContent"] == {
            "environment_id": "b",
        }

        path_a = "/api/environments/a/mcp-tokens"
        rows = client.get(path_a).json()
        assert len(rows) == 1 and set(rows[0]) == {"id", "expires_at"}
        identifier = rows[0]["id"]
        assert identifier != tokens["a"]
        assert client.delete(f"/api/environments/b/mcp-tokens/{identifier}", headers=csrf).status_code == 204
        assert call(tokens["a"], "current_environment").status_code == 200
        assert client.delete(f"{path_a}/{identifier}").status_code == 403
        assert client.delete(f"{path_a}/{identifier}", headers=csrf).status_code == 204
        assert call(tokens["a"], "current_environment").status_code == 401
        assert client.get(path_a).json() == []
        surviving_a = issue("a").json()["token"]
        monkeypatch.setattr("sys.argv", ["dybot.admin", "revoke-environment", "alice", "b"])
        admin_main()
        assert call(tokens["b"], "current_environment").status_code == 401
        assert issue("b").status_code == 404
        assert client.get("/api/environments/b/mcp-tokens").json() == []
        assert call(surviving_a, "current_environment").status_code == 200
        store.grant_environment("alice", "b")
        assert call(tokens["b"], "current_environment").status_code == 401
        replacement_b = issue("b").json()["token"]
        assert call(replacement_b, "current_environment").status_code == 200
        with Session(store.engine) as db, db.begin():
            db.get(Environment, "b").active = False
        assert call(replacement_b, "current_environment").status_code == 401
        assert issue("b").status_code == 404
