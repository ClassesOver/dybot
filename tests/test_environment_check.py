import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.runner import run_once
from dybot.store import Store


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
        token = web.post("/api/tokens", headers=csrf).json()["token"]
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
