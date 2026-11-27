import os

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.artifacts import ArtifactService
from dybot.catalog import Catalog
from dybot.store import Store
from dybot.testbot.batches import Batches, BatchConflict, Completion, Target
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence


def test_batch_freezes_targets_and_archives_trusted_results(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_BATCH_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'batches.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    for env in ("a", "b"):
        store.add_environment(env, env, "https://odoo.example", env, "readonly", "ODOO_PASSWORD")
    Catalog(store.engine).bind("check-a", "environment-check", "a")
    store.grant_environment("alice", "a")
    batches.register_script("sale", "r1", "a" * 64, (
        CasePlan(id="quote", revision=1, assertions=(AssertionPlan(id="total", expected=200),)),
    ))
    targets = [Target(environment_id=env, script_id="sale", revision="r1") for env in ("a", "b")]

    with TestClient(create_app(store), base_url="https://testserver") as web:
        session = web.post("/api/session", json={"username": "alice", "password": "alice-password"})
        auth = {"X-CSRF-Token": session.json()["csrf_token"]}
        payload = {"targets": [target.model_dump() for target in targets], "request_id": "one"}
        assert web.post("/api/test-batches", json=payload, headers=auth).status_code == 404
        store.grant_environment("alice", "b")
        started = web.post("/api/test-batches", json=payload, headers=auth)
        assert started.status_code == 202
        batch = started.json()
        assert [run["environment_id"] for run in batch["runs"]] == ["a", "b"]
        assert web.post("/api/test-batches", json=payload, headers=auth).json() == batch
        assert batches.start("alice", list(reversed(targets)), "one") == batch
        with pytest.raises(BatchConflict):
            batches.start("alice", targets[:1], "one")
        assert store.claim_check() is None

        token, _ = store.issue("alice", "mcp")
        def mcp_call(name, arguments, path="/mcp"):
            return web.post(path, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }).json()["result"]

        assert mcp_call("test_batch_get", {"batch_id": batch["id"]}, "/mcp?binding_id=check-a")["isError"]
        assert mcp_call("test_batch_start", payload, "/mcp?binding_id=check-a")["isError"]
        assert not mcp_call("test_batch_get", {"batch_id": batch["id"]})["isError"]

        run_id = batch["runs"][0]["id"]
        evidence = Evidence(case_id="quote", assertion_id="total", actual=200,
                            source="verified_rpc", reference="order-1")
        result = Completion(outcome="completed", cleanup_ok=True, evidence=(evidence,))
        def fail_junit(_):
            raise RuntimeError("Archive interrupted")

        with monkeypatch.context() as fault:
            fault.setattr("dybot.testbot.batches.render_junit", fail_junit)
            with pytest.raises(RuntimeError, match="Archive interrupted"):
                batches.complete(run_id, result)
        assert ArtifactService(store.engine).list("alice", run_id) == []
        assert store.get_run("alice", run_id)["status"] == "awaiting_results"
        assert batches.complete(run_id, result)["result"]["result"] == "passed"
        assert batches.complete(run_id, result)["result"]["result"] == "passed"
        with pytest.raises(BatchConflict):
            batches.complete(run_id, Completion(outcome="execution_error"))
        items = ArtifactService(store.engine).list("alice", run_id)
        assert {item["name"] for item in items} == {"report.html", "report.junit.xml"}
        other = batch["runs"][1]["id"]
        batches.complete(other, Completion(outcome="execution_error", diagnostic="login failed"))
        current = web.get("/api/test-batches/" + batch["id"]).json()
        assert not current["all_passed"]
        assert [run["result"]["result"] for run in current["runs"]] == ["passed", "execution_error"]
