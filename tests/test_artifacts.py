import base64
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactConflict, ArtifactService, Blob
from dybot.tools.catalog import Catalog
from dybot.runtime.store import Store


def test_run_artifact_is_private_immutable_and_shared_with_mcp(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_ARTIFACT_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'artifacts.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    for name in ("alice", "bob"):
        store.add_user(name, f"{name}-password")
    for env in ("a", "b"):
        store.add_environment(env, env, "https://odoo.example", env, "readonly", "ODOO_PASSWORD")
        store.grant_environment("alice", env)
        Catalog(store.engine).bind(f"check-{env}", "environment-check", env)
    store.grant_environment("bob", "b")

    run_id = store.start_check("alice", "a", "one")["id"]
    payload = b"<html><script>test fixture</script></html>"
    artifacts = ArtifactService(store.engine)
    item = artifacts.publish(run_id, "检查报告.html", payload)
    assert item["sha256"] == hashlib.sha256(payload).hexdigest()
    assert artifacts.publish(run_id, "检查报告.html", payload) == item
    with pytest.raises(ArtifactConflict):
        artifacts.publish(run_id, "检查报告.html", b"changed")
    with pytest.raises(ValueError):
        artifacts.publish(run_id, "../report.html", payload)

    if url.startswith("postgresql"):
        barrier = Barrier(2)

        def publish_concurrently():
            barrier.wait(timeout=5)
            return ArtifactService(store.engine).publish(run_id, "parallel.txt", b"parallel")

        with ThreadPoolExecutor(max_workers=2) as workers:
            submissions = [workers.submit(publish_concurrently) for _ in range(2)]
            first, second = (future.result(timeout=10) for future in submissions)
        assert first == second
    else:
        first = None

    def login(web, user):
        result = web.post("/api/session", json={"username": user, "password": f"{user}-password"})
        assert result.status_code == 200

    token, _ = store.issue("alice", "mcp")
    bearer = {"Authorization": f"Bearer {token}"}
    other_token, _ = store.issue("bob", "mcp")
    with TestClient(create_app(store), base_url="https://testserver") as web:
        path = f"/api/artifacts/{item['id']}"
        listing = f"/api/runs/{run_id}/artifacts"
        assert web.get(path).status_code == 401
        assert web.get(path, headers=bearer).content == payload
        assert web.get(path, headers={"Authorization": f"Bearer {other_token}"}).status_code == 404
        login(web, "bob")
        assert web.get(path).status_code == 404
        assert web.get(listing).status_code == 404
        login(web, "alice")
        expected = [first, item] if first else [item]
        assert web.get(listing).json() == expected
        download = web.get(path)
        assert download.content == payload
        assert download.headers["content-type"] == "application/octet-stream"
        assert download.headers["content-disposition"].startswith("attachment")
        assert download.headers["cache-control"] == "private, no-store"
        assert web.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401

        def mcp_read(binding):
            return web.post(f"/mcp?binding_id=check-{binding}", headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "resources/read",
                "params": {"uri": item["uri"]},
            }).json()

        assert "error" in mcp_read("b")
        blob = mcp_read("a")["result"]["contents"][0]["blob"]
        assert base64.b64decode(blob) == payload

        def mcp_list(binding):
            return web.post(f"/mcp?binding_id=check-{binding}", headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "run_artifact_list", "arguments": {"run_id": run_id}},
            }).json()["result"]

        assert mcp_list("b")["isError"]
        bound_items = mcp_list("a")["structuredContent"]["result"]
        bound_path = next(entry["download_path"] for entry in bound_items if entry["id"] == item["id"])
        assert bound_path == path + "?binding_id=check-a"
        assert web.get(bound_path, headers=bearer).content == payload
        assert web.get(path, params={"binding_id": "check-b"}, headers=bearer).status_code == 404

        large = bytes(range(256)) * (MAX_ARTIFACT_BYTES // 256)
        large_item = artifacts.publish(run_id, "full.log", large)
        tail_path = f"/api/artifacts/{large_item['id']}/tail"
        assert web.get(tail_path, headers={"Authorization": "Bearer invalid"}).status_code == 401
        tail = web.get(tail_path, params={"tail_bytes": 1024}, headers=bearer)
        assert tail.content == large[-1024:]
        assert tail.headers["x-artifact-size"] == str(MAX_ARTIFACT_BYTES)
        assert tail.headers["x-artifact-tail-bytes"] == "1024"
        assert web.get(tail_path, params={"tail_bytes": MAX_ARTIFACT_BYTES + 1}, headers=bearer).status_code == 422
        large_path = next(entry["download_path"] for entry in mcp_list("a")["structuredContent"]["result"]
                          if entry["id"] == large_item["id"])
        with TestClient(create_app(store), base_url="https://testserver", headers=bearer) as client:
            raw = client.get(large_path).raise_for_status()
            assert len(raw.content) == large_item["size"] == MAX_ARTIFACT_BYTES
            assert hashlib.sha256(raw.content).hexdigest() == large_item["sha256"]

        with Session(store.engine) as db, db.begin():
            db.execute(update(Blob).where(Blob.sha256 == item["sha256"]).values(content=b"corrupted"))
        assert web.get(path).status_code == 409
        assert web.get(bound_path, headers=bearer).status_code == 409
        assert "error" in mcp_read("a")
        assert Catalog(store.engine).set_binding_enabled("check-a", False, 1)
        assert web.get(large_path, headers=bearer).status_code == 404
        assert web.get(large_path.split("?", 1)[0], headers=bearer).status_code == 200
        store.revoke(token, "mcp", "alice")
        assert web.get(path, headers=bearer).status_code == 401
