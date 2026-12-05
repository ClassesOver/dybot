"""Regression tests for Round 32 fixes:
1. MCPProxy.relay missing upstream token_ref returns 503 and logs call/trace instead of NameError.
2. MCPTrace.list honors scope_id filter when trace_id is omitted.
3. superpowers.engine.endpoints blocks IPv4-mapped IPv6 link-local/unspecified/multicast targets.
4. qa_drafts.draft_action(action='read'), qa_drafts.migrate_drafts, and qa_recovery._drafts skip
   non-draft and symlinked JSON files.
"""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Base, Environment, EnvironmentGrant, Store, User
from dybot.superpowers.engine import qa_drafts, qa_recovery
from dybot.superpowers.engine.endpoints import _origin, validate_endpoint
from dybot.superpowers.tracing import MCPTrace
from dybot.tools.catalog import Catalog, Category
from dybot.tools.mcp_proxy import MCPProxy


def _make_store(tmp_path):
    env_url = os.environ.get("DYBOT_DATABASE_URL")
    url = env_url or f"sqlite:///{tmp_path / 'round32.db'}"
    store = Store(url)
    if not env_url:
        Base.metadata.create_all(store.engine)
    return store


def _seed_env(engine, username="alice_r32"):
    with Session(engine) as db, db.begin():
        if db.get(User, username) is None:
            db.add(User(username=username, active=True, password_hash="x"))
        if db.get(Environment, "env-r32-a") is None:
            db.add(Environment(
                id="env-r32-a", name="Env A", url="https://odoo-a.example.com",
                database="db_a", login="admin", password_ref="PW_A", active=True,
            ))
        if db.get(Environment, "env-r32-b") is None:
            db.add(Environment(
                id="env-r32-b", name="Env B", url="https://odoo-b.example.com",
                database="db_b", login="admin", password_ref="PW_B", active=True,
            ))
        db.flush()
        if db.get(EnvironmentGrant, (username, "env-r32-a")) is None:
            db.add(EnvironmentGrant(username=username, environment_id="env-r32-a"))
        if db.get(EnvironmentGrant, (username, "env-r32-b")) is None:
            db.add(EnvironmentGrant(username=username, environment_id="env-r32-b"))
        if db.get(Category, "plugins") is None:
            db.add(Category(id="plugins", name="Plugins", position=1))


def test_mcp_proxy_missing_upstream_token_returns_503_and_records_audit(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    engine = store.engine
    try:
        _seed_env(engine)
        catalog = Catalog(engine)
        catalog.bind_upstream(
            "bind-r32", "svc-r32", "env-r32-a", "alice_r32",
            "https://upstream-r32.example.com/mcp", "MISSING_UPSTREAM_TOKEN_R32",
        )
        monkeypatch.delenv("MISSING_UPSTREAM_TOKEN_R32", raising=False)

        binding, upstream = catalog.resolve_upstream("alice_r32", "bind-r32")
        cred = SimpleNamespace(username="alice_r32", digest="d" * 64, environment_id="env-r32-a", expires_at=None)
        recorded_traces = []
        proxy = MCPProxy(
            catalog,
            call_trace=lambda username, env_id, tool_name, trace_id, status_code, duration_ms: recorded_traces.append(
                (username, env_id, tool_name, trace_id, status_code)
            ),
        )

        async def run():
            scope = {
                "type": "http", "method": "POST", "path": "/mcp",
                "headers": [(b"content-type", b"application/json")],
                "query_string": b"binding_id=bind-r32",
            }
            body = json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "demo_tool", "arguments": {"trace_id": "tr-r32-1"}},
            }).encode()
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            messages = []

            async def send(msg):
                messages.append(msg)

            await proxy.relay(scope, receive, send, cred, binding, upstream)
            return messages

        messages = asyncio.run(run())
        start_msg = next(m for m in messages if m["type"] == "http.response.start")
        body_bytes = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        assert start_msg["status"] == 503
        assert json.loads(body_bytes)["detail"] == "Upstream credential unavailable"

        calls = catalog.calls("alice_r32", "bind-r32")
        assert len(calls) == 1
        assert calls[0]["status_code"] == 503
        assert calls[0]["rpc_method"] == "tools/call"
        assert calls[0]["tool_name"] == "demo_tool"
        assert recorded_traces == [("alice_r32", "env-r32-a", "demo_tool", "tr-r32-1", 503)]
    finally:
        engine.dispose()


def test_mcp_trace_list_filters_by_scope_id_without_trace_id(tmp_path):
    store = _make_store(tmp_path)
    engine = store.engine
    try:
        _seed_env(engine)
        answers = ResearchAnswers(engine)
        answers.register_scope("scope-r32-a", "proj-a", "env-r32-a", owner="alice_r32")
        answers.register_scope("scope-r32-b", "proj-b", "env-r32-b", owner="alice_r32")

        trace = MCPTrace(engine)
        tid_a = trace.start("alice_r32", "env-r32-a", "scope-r32-a", "Scope A work")
        tid_b = trace.start("alice_r32", "env-r32-b", "scope-r32-b", "Scope B work")

        rows_a = trace.list("alice_r32", scope_id="scope-r32-a")
        assert [row["trace_id"] for row in rows_a] == [tid_a]
        assert [row["scope_id"] for row in rows_a] == ["scope-r32-a"]

        rows_b = trace.list("alice_r32", scope_id="scope-r32-b")
        assert [row["trace_id"] for row in rows_b] == [tid_b]
        assert [row["scope_id"] for row in rows_b] == ["scope-r32-b"]

        rows_all = trace.list("alice_r32")
        assert {row["trace_id"] for row in rows_all} == {tid_a, tid_b}
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://[::ffff:169.254.169.254]/",
        "http://[::ffff:0.0.0.0]/",
        "http://[::ffff:224.0.0.1]/",
        "https://[::ffff:169.254.169.254]:443/",
    ],
)
def test_endpoints_reject_ipv4_mapped_ipv6_blocked_addresses(blocked_url, monkeypatch):
    with pytest.raises(ValueError):
        _origin(blocked_url)
    monkeypatch.setenv("TEST_ENDPOINT_ALLOWLIST_R32", blocked_url)
    with pytest.raises(ValueError):
        validate_endpoint(blocked_url, "TEST_ENDPOINT_ALLOWLIST_R32")


def test_qa_drafts_and_recovery_skip_non_draft_and_symlink_json(tmp_path):
    draft = qa_drafts.draft_action(tmp_path, "expense", action="start")
    draft_dir = tmp_path / ".dy_superpowers" / "research-drafts" / "expense"

    # Place a non-draft JSON file and a symlinked JSON file with a valid hex stem
    (draft_dir / "notes.json").write_text("{}", encoding="utf-8")
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (draft_dir / ("a" * 32 + ".json")).symlink_to(outside)

    listed = qa_drafts.draft_action(tmp_path, "expense", action="read")
    assert [item["draft_id"] for item in listed["drafts"]] == [draft["draft_id"]]

    recovered_drafts = qa_recovery._drafts(tmp_path, "expense", None)
    assert [item["draft_id"] for item in recovered_drafts] == [draft["draft_id"]]

    report = qa_drafts.migrate_drafts(tmp_path, "expense")
    assert report["module"] == "expense"
