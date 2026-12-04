import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import OperationalError
from starlette.testclient import TestClient

from dybot.api import create_app
from dybot.runtime.runner import CheckError, odoo_base_url, odoo_rpc, run_once
from dybot.runtime.store import Store


def test_odoo_endpoint_allows_private_http_and_rejects_public_http():
    assert odoo_base_url("http://10.233.32.49:31002") == "http://10.233.32.49:31002"
    with pytest.raises(CheckError, match="invalid_endpoint"):
        odoo_base_url("http://odoo.example")


def test_health_probe_checks_database_readiness_without_leaking_dsn(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'health.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    with TestClient(create_app(store), base_url="https://testserver") as web:
        ok = web.get("/api/health")
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        assert ok.json() == {"status": "ok"}

        def broken_connect():
            raise OperationalError("SELECT 1", {}, OSError("postgresql://dybot:supersecret@db:5432/dybot"))

        monkeypatch.setattr(store.engine, "connect", broken_connect)
        unhealthy = web.get("/api/health")
        assert unhealthy.status_code == 503
        assert unhealthy.json() == {"detail": "Database unavailable"}
        assert "supersecret" not in unhealthy.text


@pytest.mark.parametrize("retry", [True, False])
def test_odoo_jsonrpc_retries_only_when_enabled(monkeypatch, retry):
    requests = []
    method = "read" if retry else "create"
    args = [[7]] if retry else [{"name": "Fixture"}]

    def respond(request):
        assert request.url == "https://odoo.example/erp/jsonrpc"
        payload = json.loads(request.content)
        assert (payload["jsonrpc"], payload["method"]) == ("2.0", "call")
        requests.append(payload)
        if len(requests) == 1:
            assert payload["params"] == {
                "service": "common", "method": "authenticate", "args": ["sandbox", "reader", "fixture", {}],
            }
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": 7})
        assert payload["params"] == {
            "service": "object", "method": "execute_kw",
            "args": ["sandbox", 7, "fixture", "res.users", method, args, {}],
        }
        if len(requests) == 2:
            raise httpx.RemoteProtocolError("Response lost", request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": [{"id": 7}]})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kwargs: client)
    env = SimpleNamespace(url="https://odoo.example/erp", database="sandbox", password="fixture")
    with odoo_rpc(env, login="reader", password="fixture", retry=retry) as (uid, execute):
        assert uid == 7
        if retry:
            assert execute("res.users", method, args, {}) == [{"id": 7}]
            assert requests[1] == requests[2]
            assert requests[0]["id"] != requests[1]["id"]
        else:
            with pytest.raises(httpx.RemoteProtocolError):
                execute("res.users", method, args, {})
            assert len(requests) == 2


@pytest.mark.parametrize(("response", "error", "message"), [
    ({"result": False}, CheckError, "authentication_failed"),
    ({"error": {"code": 200, "data": "internal detail"}}, ValueError, "Odoo JSON-RPC response"),
    ({"id": 2, "result": 7}, ValueError, "Odoo JSON-RPC response"),
])
def test_odoo_jsonrpc_rejects_unsuccessful_authentication(monkeypatch, response, error, message):
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, **response}),
    ))
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kwargs: client)
    env = SimpleNamespace(url="https://odoo.example", database="sandbox", password="fixture")
    with pytest.raises(error, match=message):
        with odoo_rpc(env, login="reader", password="fixture"):
            pytest.fail("Invalid authentication must not yield an RPC session")


def test_odoo_rpc_does_not_read_password_from_environment(monkeypatch):
    monkeypatch.setenv("TEST_ODOO_PASSWORD", "fixture")
    env = SimpleNamespace(url="https://odoo.example", database="sandbox", login="reader",
                          password_ref="TEST_ODOO_PASSWORD")

    with pytest.raises(CheckError, match="missing_credentials"):
        with odoo_rpc(env, login="reader"):
            pytest.fail("Environment-variable password references are not supported")


@pytest.mark.parametrize(("login", "password"), [("publisher", None), ("reader", "")])
def test_odoo_rpc_preserves_explicit_credentials(login, password):
    env = SimpleNamespace(url="https://odoo.example", database="sandbox", login="reader",
                          password="reader-secret")
    with pytest.raises(CheckError, match="missing_credentials"):
        with odoo_rpc(env, login=login, password=password):
            pytest.fail("Missing credentials must fail before authentication")


def test_store_can_start_run_without_catalog_preloaded(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'store-only.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_environment("a", "验收 A", "https://odoo.example", "acceptance", "alice", "ODOO_A_PASSWORD")
    store.grant_environment("alice", "a")

    result = subprocess.run(
        [sys.executable, "-c", """
import os
from dybot.runtime.store import Store
run = Store(os.environ['DYBOT_DATABASE_URL']).start_check('alice', 'a', 'store-only')
assert run and run['status'] == 'queued'
"""],
        check=False, capture_output=True, text=True,
        env={**os.environ, "DYBOT_DATABASE_URL": url},
    )
    assert result.returncode == 0, result.stderr

    result = subprocess.run(
        [sys.executable, "-c", """
import os
from dybot.runtime.store import Store
claim = Store(os.environ['DYBOT_DATABASE_URL']).claim_check()
assert claim and claim[2] is not None
"""],
        check=False, capture_output=True, text=True,
        env={**os.environ, "DYBOT_DATABASE_URL": url},
    )
    assert result.returncode == 0, result.stderr

    result = subprocess.run(
        [sys.executable, "-c", """
import os
from dybot.runtime.store import Store
from dybot.testbot.batches import Batches, ODOO_CHECK, ODOO_CHECK_REVISION, Target
batches = Batches(Store(os.environ['DYBOT_DATABASE_URL']).engine)
batches.register_odoo_check()
batch = batches.start('alice', [Target(environment_id='a', script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION)], 'batches-only')
assert batch and batch['runs'][0]['status'] == 'test_queued'
"""],
        check=False, capture_output=True, text=True,
        env={**os.environ, "DYBOT_DATABASE_URL": url},
    )
    assert result.returncode == 0, result.stderr


def test_web_and_mcp_share_a_durable_authorized_run(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'dybot.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    store.add_environment("a", "验收 A", "https://odoo.example", "acceptance", "alice", "ODOO_A_PASSWORD")
    store.grant_environment("alice", "a")
    with TestClient(create_app(store), base_url="https://testserver") as web:
        response = web.post("/api/session", json={"username": "alice", "password": "alice-password"})
        csrf = {"X-CSRF-Token": response.json()["csrf_token"]}
        assert web.post("/api/environments/a/check", json={"request_id": "one"}).status_code == 403
        token = web.post("/api/environments/a/mcp-tokens", headers=csrf).json()["token"]
        started = web.post("/api/environments/a/check", json={"request_id": "one"}, headers=csrf)
        assert started.status_code == 202
        run_id = started.json()["id"]
        assert web.post("/api/environments/a/check", json={"request_id": "one"}, headers=csrf).json()["id"] == run_id
        assert run_once(Store(url), probe=lambda environment: {"uid": 7})
        assert not run_once(Store(url), probe=lambda environment: {"uid": 8})

        def call(headers):
            return web.post("/mcp", headers={
                "Accept": "application/json, text/event-stream", **headers,
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "run_get", "arguments": {"run_id": run_id}},
            })

        assert call({}).status_code == 401
        initialized = web.post("/mcp", headers={
            "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}",
        }, json={
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "dybot-test", "version": "1"},
            },
        })
        assert initialized.json()["result"]["serverInfo"]["name"] == "dybot"
        payload = call({"Authorization": f"Bearer {token}"}).json()["result"]
        assert "structuredContent" in payload, payload
        result = payload["structuredContent"]
        assert result == web.get(f"/api/runs/{run_id}").json()
        assert result["status"] == "succeeded"
        assert result["result"] == {"uid": 7}

        assert web.post("/api/tokens/revoke", headers=csrf, json={"token": token}).status_code == 204
        assert call({"Authorization": f"Bearer {token}"}).status_code == 401

        failed_run = web.post("/api/environments/a/check", json={"request_id": "two"}, headers=csrf).json()
        monkeypatch.delenv("ODOO_A_PASSWORD", raising=False)
        assert run_once(store)
        assert web.get(f"/api/runs/{failed_run['id']}").json()["result"] == {
            "code": "missing_credentials",
        }

        web.post("/api/session", json={"username": "bob", "password": "bob-password"})
        assert web.get(f"/api/runs/{run_id}").status_code == 404
        assert web.post("/api/environments/a/check", json={"request_id": "one"}, headers={
            "X-CSRF-Token": web.get("/api/session").json()["csrf_token"],
        }).status_code == 404

        store.grant_environment("bob", "a")
        bob_headers = {"X-CSRF-Token": web.get("/api/session").json()["csrf_token"]}
        bob_run = web.post("/api/environments/a/check", json={"request_id": "one"},
                           headers=bob_headers)
        assert bob_run.status_code == 202
        assert bob_run.json()["id"] != run_id
        assert web.post("/api/environments/a/check", json={"request_id": "one"},
                        headers=bob_headers).json()["id"] == bob_run.json()["id"]
        assert run_once(store, probe=lambda environment: {"uid": 8})
        web.post("/api/session", json={"username": "alice", "password": "alice-password"})
        alice_headers = {"X-CSRF-Token": web.get("/api/session").json()["csrf_token"]}
        assert web.post("/api/environments/a/check", json={"request_id": "one"},
                        headers=alice_headers).json()["id"] == run_id

        web.post("/api/session", json={"username": "bob", "password": "bob-password"})
        store.disable_user("bob")
        assert web.get("/api/session").status_code == 401
        assert web.post("/api/session", json={
            "username": "bob", "password": "bob-password",
        }).status_code == 401

    if url.startswith("postgresql"):
        run = store.start_check("alice", "a", "parallel-claim")
        barrier = Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            return Store(url).claim_check()

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [pool.submit(claim), pool.submit(claim)]
            successful_claims = [result for future in claims if (result := future.result(timeout=10))]
        assert len(successful_claims) == 1
        assert successful_claims[0][0] == run["id"]
