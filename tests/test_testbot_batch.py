import os
from contextlib import contextmanager
from time import time

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import ArtifactService
from dybot.tools.catalog import Catalog
from dybot.runtime.store import Run, Store
from dybot.testbot.batches import BatchRun, Batches, BatchConflict, CHECK_ASSERTION, CHECK_CASE, Completion, Target
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence


def test_selected_odoo_user_is_frozen_on_each_batch_run(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'selected-user.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    store.add_environment("a", "A", "https://odoo.example", "db", "admin", "PASSWORD")
    store.grant_environment("alice", "a")
    batches.register_script("sale", "r1", "a" * 64, (
        CasePlan(id="quote", revision=1, assertions=(AssertionPlan(id="total", expected=200),)),
    ))

    target = Target(
        environment_id="a", script_id="sale", revision="r1",
        odoo_user_uid=42, odoo_user_login="buyer@example.com",
    )
    first = batches.start("alice", [target], "selected-user-run")
    run_id = first["runs"][0]["id"]
    with Session(store.engine) as db:
        snapshot = db.get(BatchRun, run_id)
        assert (snapshot.odoo_user_uid, snapshot.odoo_user_login) == (42, "buyer@example.com")

    assert batches.start("alice", [target], "selected-user-run") == first
    changed_user = target.model_copy(update={"odoo_user_uid": 43, "odoo_user_login": "manager@example.com"})
    with pytest.raises(BatchConflict):
        batches.start("alice", [changed_user], "selected-user-run")

    monkeypatch.setattr(
        Batches, "resolve_odoo_user",
        lambda username, environment_id, selector, bound_environment=None, *args: {
            "id": 42, "login": "buyer@example.com",
        },
    )
    token, _ = store.issue("alice", "mcp")
    with TestClient(create_app(store), base_url="https://testserver") as web:
        response = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "test_batch_start", "arguments": {
                "targets": [{
                    "environment_id": "a", "script_id": "sale", "revision": "r1",
                    "odoo_user": "buyer@example.com",
                }],
                "request_id": "mcp-selected-user",
            }},
        }).json()["result"]
    assert not response.get("isError"), response
    selected_run_id = response["structuredContent"]["runs"][0]["id"]
    with Session(store.engine) as db:
        selected_snapshot = db.get(BatchRun, selected_run_id)
        assert (selected_snapshot.odoo_user_uid, selected_snapshot.odoo_user_login) == (
            42, "buyer@example.com",
        )

    monkeypatch.setattr(
        Batches, "resolve_odoo_user",
        lambda username, environment_id, selector, bound_environment=None, *args: {
            "id": 43, "login": "manager@example.com",
        },
    )
    with TestClient(create_app(store), base_url="https://testserver") as web:
        token, _ = store.issue("alice", "mcp")
        response = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "test_run_start", "arguments": {
                "environment_id": "a", "script_id": "sale", "script_revision": "r1",
                "request_id": "mcp-single-selected-user", "odoo_user": "manager@example.com",
            }},
        }).json()["result"]
    assert not response.get("isError"), response
    single_run_id = response["structuredContent"]["run_id"]
    with Session(store.engine) as db:
        single_snapshot = db.get(BatchRun, single_run_id)
        assert (single_snapshot.odoo_user_uid, single_snapshot.odoo_user_login) == (
            43, "manager@example.com",
        )


def test_odoo_user_directory_requires_environment_access_and_resolves_login(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'odoo-users.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    store.add_user("outsider", "outside-password")
    store.add_environment("a", "A", "https://odoo.example", "db", "admin", "PASSWORD")
    store.grant_environment("alice", "a")
    rows = [
        {"id": 42, "login": "buyer@example.com", "name": "Buyer"},
        {"id": 43, "login": "buyer2@example.com", "name": "Buyer"},
    ]

    @contextmanager
    def fake_odoo_rpc(environment, *, login):
        assert (environment.id, login) == ("a", "admin")

        def execute(model, method, args, kwargs):
            assert (model, method, args) == ("res.users", "search_read", [[("active", "=", True)]])
            assert kwargs["fields"] == ["id", "login", "name"]
            return rows

        yield 1, execute

    monkeypatch.setattr("dybot.runtime.runner.odoo_rpc", fake_odoo_rpc)
    assert batches.list_odoo_users("outsider", "a") is None
    assert batches.resolve_odoo_user("alice", "a", "buyer@example.com") == rows[0]
    with pytest.raises(ValueError, match="ambiguous"):
        batches.resolve_odoo_user("alice", "a", "Buyer")


def test_batch_freezes_targets_and_archives_trusted_results(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_BATCH_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'batches.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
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
        one = {"environment_id": "a", "script_id": "sale", "script_revision": "r1", "request_id": "single"}
        bound = "/mcp?binding_id=check-a"
        single = mcp_call("test_run_start", one, bound)["structuredContent"]
        assert mcp_call("test_run_start", one)["structuredContent"] == single
        assert mcp_call("test_run_start", {**one, "environment_id": "b"}, bound)["isError"]
        repeated = web.post("/api/test-batches", headers=auth, json={
            "request_id": "single", "targets": [targets[0].model_dump()],
        }).json()
        assert (repeated["id"], repeated["runs"][0]["id"]) == (single["batch_id"], single["run_id"])

        run_id = batch["runs"][0]["id"]
        args = {"run_id": run_id}
        events_path = f"/api/test-runs/{run_id}/events"
        initial_events = web.get(events_path).json()
        assert [item["kind"] for item in initial_events["events"]] == ["run_created"]
        assert initial_events["events"][0]["details"] == {
            "status": "awaiting_results",
            "script_id": "sale",
            "script_revision": "r1",
            "script_digest": "a" * 64,
        }
        assert mcp_call("test_run_events_get", args, bound)["structuredContent"] == initial_events
        run = mcp_call("test_run_get", args, bound)["structuredContent"]
        assert run == {**batch["runs"][0], "batch_id": batch["id"]}
        pending = mcp_call("test_report_get", args, bound)["structuredContent"]
        assert pending == {"run_id": run_id, "status": "awaiting_results", "result": None, "reports": []}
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
        report = mcp_call("test_report_get", args, bound)["structuredContent"]
        assert report["result"]["result"] == "passed"
        assert report["reports"] == items
        archived_events = web.get(events_path).json()["events"]
        assert [item["sequence"] for item in archived_events] == [1, 2]
        assert [item["kind"] for item in archived_events] == ["run_created", "run_finished"]
        assert archived_events[-1]["details"]["result"] == "passed"
        assert archived_events[-1]["details"]["evidence_count"] == 1
        assert {report["sha256"] for report in archived_events[-1]["details"]["reports"]} == {
            item["sha256"] for item in items
        }
        assert mcp_call("test_run_events_get", args, bound)["structuredContent"]["events"] == archived_events
        other = batch["runs"][1]["id"]
        assert mcp_call("test_run_get", {"run_id": other}, bound)["isError"]
        assert mcp_call("test_report_get", {"run_id": other}, bound)["isError"]
        assert mcp_call("test_run_events_get", {"run_id": other}, bound)["isError"]
        assert web.get(f"/api/test-runs/{other}/events").status_code == 200
        with TestClient(create_app(store), base_url="https://testserver") as bob_web:
            bob_session = bob_web.post("/api/session", json={
                "username": "bob", "password": "bob-password",
            })
            assert bob_session.status_code == 200
            assert bob_web.get(f"/api/test-runs/{other}/events").status_code == 404
        batches.complete(other, Completion(outcome="execution_error", diagnostic="login failed"))
        current = web.get("/api/test-batches/" + batch["id"]).json()
        assert not current["all_passed"]
        assert [run["result"]["result"] for run in current["runs"]] == ["passed", "execution_error"]


def test_batch_diff_compares_assertions_and_enforces_batch_scope(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'batch-diff.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    store.add_environment("a", "A", "https://odoo.example", "db-a", "reader", "ODOO_PASSWORD")
    store.grant_environment("alice", "a")
    batches.register_script("diff", "r1", "d" * 64, (
        CasePlan(id="quote", revision=1, assertions=tuple(
            AssertionPlan(id=name, expected=True) for name in ("fixed", "new", "unknown")
        )),
    ))

    def run(request_id, passing, failing):
        batch = batches.start("alice", [Target(environment_id="a", script_id="diff", revision="r1")], request_id)
        evidence = tuple(
            Evidence(case_id="quote", assertion_id=name, actual=value,
                     source="verified_rpc", reference=f"{request_id}-{name}")
            for name, value in [(name, True) for name in passing] + [(name, False) for name in failing]
        )
        batches.complete(batch["runs"][0]["id"], Completion(
            outcome="completed", cleanup_ok=True, evidence=evidence,
        ))
        return batch["id"]

    baseline_id = run("baseline", passing=("new",), failing=("fixed",))
    current_id = run("current", passing=("fixed", "unknown"), failing=("new",))
    result = batches.compare("alice", current_id, baseline_id)
    assert result["baseline_batch_id"] == baseline_id
    assert [item["assertion_id"] for item in result["fixed"]] == ["fixed"]
    assert [item["assertion_id"] for item in result["new_failures"]] == ["new"]
    assert [item["assertion_id"] for item in result["unverified"]] == ["unknown"]
    assert result["still_failing"] == []
    assert batches.compare("bob", current_id, baseline_id) is None
    with TestClient(create_app(store), base_url="https://testserver") as web:
        assert web.post("/api/session", json={
            "username": "alice", "password": "alice-password",
        }).status_code == 200
        api_diff = web.get(f"/api/test-batches/{current_id}/diff?baseline_batch_id={baseline_id}")
        assert api_diff.status_code == 200
        assert api_diff.json() == result
        token, _ = store.issue("alice", "mcp")
        mcp_diff = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "test_batch_diff_get", "arguments": {
                "batch_id": current_id, "baseline_batch_id": baseline_id,
            }},
        }).json()["result"]
        assert not mcp_diff["isError"]
        assert mcp_diff["structuredContent"] == result


def test_test_run_events_correlate_runner_lease_recovery_and_final_reports(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'events.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    batches = Batches(store.engine)
    store.add_user("alice", "alice-password")
    store.add_environment("a", "A", "https://odoo.example", "db-a", "reader", "ODOO_PASSWORD")
    store.grant_environment("alice", "a")
    batches.register_odoo_check()

    batch = batches.start("alice", [Target(
        environment_id="a", script_id="odoo-readonly-check", revision="r1",
    )], "lease-recovery")
    run_id = batch["runs"][0]["id"]
    first_claim = batches.claim_odoo_check()
    assert first_claim is not None and first_claim.run_id == run_id

    with store.engine.begin() as connection:
        connection.execute(update(Run).where(Run.id == run_id).values(lease_until=int(time()) - 1))

    second_claim = batches.claim_odoo_check()
    assert second_claim is not None and second_claim.attempt_id != first_claim.attempt_id
    completion = Completion(outcome="completed", cleanup_ok=True, evidence=(Evidence(
        case_id=CHECK_CASE,
        assertion_id=CHECK_ASSERTION,
        actual=True,
        source="verified_rpc",
        reference="res.users:7",
    ),))
    result = batches.complete_odoo_check(second_claim, completion)
    assert result["result"]["result"] == "passed"

    events = batches.get_events("alice", run_id)["events"]
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    assert [event["kind"] for event in events] == [
        "run_created",
        "runner_claimed",
        "runner_lease_expired",
        "runner_claimed",
        "run_finished",
    ]
    assert events[1]["attempt_id"] == first_claim.attempt_id
    assert events[1]["details"]["queue_ms"] >= 0
    assert events[2]["attempt_id"] == first_claim.attempt_id
    assert events[2]["details"]["reclaimed_by"] == second_claim.attempt_id
    assert events[2]["details"]["attempt_duration_ms"] >= 0
    assert events[3]["attempt_id"] == second_claim.attempt_id
    assert events[4]["attempt_id"] == second_claim.attempt_id
    assert events[4]["details"]["result"] == "passed"
    assert events[4]["details"]["attempt_duration_ms"] >= 0
    assert len(events[4]["details"]["reports"]) == 2
