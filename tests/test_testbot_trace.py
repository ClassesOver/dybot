import json
import os
from time import time

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import Artifact
from dybot.tools.catalog import Catalog
from dybot.runtime.runner import run_test_once
from dybot.runtime.store import Environment, Run, Store, decrypt_environment_password, encrypt_environment_password
from dybot.testbot.batches import Batches, Completion, ODOO_CHECK, ODOO_CHECK_REVISION, Target, WriteSlot
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence


def setup(tmp_path, monkeypatch, name):
    url = os.getenv("DYBOT_TRACE_TEST_DATABASE_URL", f"sqlite:///{tmp_path / name}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    for env in ("a", "b"):
        store.add_environment(env, env.upper(), "https://odoo.example", f"db-{env}", "reader", "")
        with Session(store.engine) as db, db.begin():
            db.get(Environment, env).password_ciphertext = encrypt_environment_password("trace-credential")
        store.grant_environment("alice", env)
    return store, Batches(store.engine)


def test_runner_records_sanitized_rpc_spans_with_trace_context(tmp_path, monkeypatch):
    store, batches = setup(tmp_path, monkeypatch, "rpc.db")
    batches.register_odoo_check()
    seen = []

    def respond(request):
        payload = json.loads(request.content)
        seen.append((request.headers.get("traceparent"), payload["params"]["method"]))
        if payload["params"]["method"] == "authenticate":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": 7})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": [{"id": 7}]})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kwargs: client)
    batch = batches.start("alice", [Target(environment_id="a", script_id=ODOO_CHECK,
                                           revision=ODOO_CHECK_REVISION)], "rpc")
    run_id = batch["runs"][0]["id"]
    assert run_test_once(store, runner_id="runner-01")

    events = batches.get_events("alice", run_id)["events"]
    assert [event["kind"] for event in events] == [
        "run_created", "runner_claimed", "odoo_rpc_call", "odoo_rpc_call", "run_finished",
    ]
    claimed, auth, read, finished = events[1], events[2], events[3], events[4]
    assert claimed["details"]["runner"] == "runner-01"
    assert (auth["details"]["service"], auth["details"]["method"]) == ("common", "authenticate")
    assert (read["details"]["model"], read["details"]["operation"]) == ("res.users", "read")
    assert {auth["attempt_id"], read["attempt_id"]} == {claimed["attempt_id"]}
    assert finished["details"]["rpc"]["calls"] == 2 and finished["details"]["rpc"]["errors"] == 0
    assert "trace-credential" not in json.dumps(events)
    # Each Odoo request carries the batch as trace ID and its own recorded span.
    spans = [event["details"]["span_id"] for event in (auth, read)]
    assert [header for header, _ in seen] == [f"00-{batch['id']}-{span}-01" for span in spans]

    trace = batches.get_trace("alice", batch["id"])
    assert trace["trace_id"] == batch["id"] and trace["conclusion"] == "passed"
    attempt = trace["runs"][0]["attempts"][0]
    assert attempt["runner"] == "runner-01" and attempt["outcome"] == "finished"
    assert attempt["rpc"]["calls"] == 2 and attempt["duration_ms"] >= 0
    assert trace["runs"][0]["issues"] == []
    assert trace["summary"]["rpc_calls"] == 2


def test_batch_history_filters_environment_before_applying_limit(tmp_path, monkeypatch):
    store, batches = setup(tmp_path, monkeypatch, "environment-batch-history.db")
    batches.register_odoo_check()
    older = batches.start("alice", [Target(
        environment_id="a", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION,
    )], "older-a")
    with store.engine.begin() as connection:
        connection.execute(update(Run).where(Run.id == older["runs"][0]["id"]).values(created_at=1))

    for index in range(21):
        batch = batches.start("alice", [Target(
            environment_id="b", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION,
        )], f"newer-b-{index}")
        with store.engine.begin() as connection:
            connection.execute(update(Run).where(Run.id == batch["runs"][0]["id"]).values(created_at=20 + index))

    with TestClient(create_app(store), base_url="https://testserver") as web:
        web.post("/api/session", json={"username": "alice", "password": "alice-password"})
        assert web.get("/api/test-batches?limit=20").json()[0]["environments"] == ["b"]
        scoped = web.get("/api/test-batches?limit=20&environment_id=a").json()
        older_page = web.get("/api/test-batches?limit=20&offset=20&environment_id=b").json()

    assert [item["id"] for item in scoped] == [older["id"]]
    assert len(older_page) == 1 and older_page[0]["environments"] == ["b"]


def test_expired_write_lease_is_associated_with_its_execution_attempt(tmp_path, monkeypatch):
    store, batches = setup(tmp_path, monkeypatch, "expired-write-history.db")
    batches.register_database("a", "physical-a")
    batches.register_script("write-check", "r1", "f" * 64, (
        CasePlan(id="write-case", revision=1, assertions=(AssertionPlan(id="done", expected=True),)),
    ))
    batch = batches.start("alice", [Target(environment_id="a", script_id="write-check", revision="r1")], "write-expired")
    run_id = batch["runs"][0]["id"]
    token = batches.claim_write(run_id, "WRITE-42")
    with store.engine.begin() as connection:
        connection.execute(update(WriteSlot).where(WriteSlot.run_id == run_id).values(expires_at=0))

    batches.sweep_expired_leases(now=int(time()) + 1)
    trace = batches.get_trace("alice", batch["id"])
    events = batches.get_events("alice", run_id)["events"]

    assert trace["runs"][0]["status"] == "reconciling"
    assert len(trace["runs"][0]["attempts"]) == 1
    attempt = trace["runs"][0]["attempts"][0]
    assert attempt["attempt_id"] == events[1]["attempt_id"]
    assert attempt["outcome"] == "reconciling" and attempt["duration_ms"] is not None
    assert token not in json.dumps(trace)


def test_runner_records_failed_rpc_stage_without_response_body(tmp_path, monkeypatch):
    store, batches = setup(tmp_path, monkeypatch, "rpc-error.db")
    batches.register_odoo_check()

    def respond(request):
        payload = json.loads(request.content)
        if payload["params"]["method"] == "authenticate":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": 7})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"],
                                         "error": {"data": {"debug": "Traceback secret-detail"}}})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kwargs: client)
    batch = batches.start("alice", [Target(environment_id="a", script_id=ODOO_CHECK,
                                           revision=ODOO_CHECK_REVISION)], "rpc-error")
    assert run_test_once(store, runner_id="runner-02")
    trace = batches.get_trace("alice", batch["id"])
    run = trace["runs"][0]
    assert trace["conclusion"] == "not_passed"
    assert run["rpc"] == {"calls": 2, "errors": 1, "total_ms": run["rpc"]["total_ms"],
                          "max_ms": run["rpc"]["max_ms"]}
    error = run["attempts"][0]["rpc_errors"][0]
    assert (error["model"], error["operation"], error["error_stage"]) == ("res.users", "read", "remote")
    assert {"kind": "run_not_passed", "result": "execution_error", "diagnostic": "odoo_rpc_failed"} in run["issues"]
    assert {"kind": "assertion_unverified", "case_id": "odoo-session", "case_revision": 1,
            "assertion_id": "own-user-record"} in run["issues"]
    assert "secret-detail" not in json.dumps(batches.get_events("alice", run["run_id"]))


def test_batch_trace_locates_attempts_write_claims_and_missing_evidence(tmp_path, monkeypatch):
    store, batches = setup(tmp_path, monkeypatch, "trace.db")
    Catalog(store.engine).bind("check-a", "environment-check", "a")
    batches.register_odoo_check()
    batches.register_script("sale", "r1", "a" * 64, (CasePlan(id="quote", revision=1, assertions=(
        AssertionPlan(id="total", expected=200), AssertionPlan(id="tax", expected=20),
    )),))
    batches.register_database("b", "pg-b")
    batch = batches.start("alice", [
        Target(environment_id="a", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION),
        Target(environment_id="b", script_id="sale", revision="r1"),
    ], "trace")
    check_run, sale_run = (run["id"] for run in batch["runs"])

    first = batches.claim_odoo_check("runner-a")
    with store.engine.begin() as connection:
        connection.execute(update(Run).where(Run.id == check_run).values(lease_until=int(time()) - 1))
    second = batches.claim_odoo_check("runner-b")
    token = batches.claim_write(sale_run, "SO-42")

    with TestClient(create_app(store), base_url="https://testserver") as web:
        web.post("/api/session", json={"username": "alice", "password": "alice-password"})
        trace = web.get(f"/api/test-batches/{batch['id']}/trace")
        assert trace.status_code == 200 and trace.headers["cache-control"] == "private, no-store"
        pending = trace.json()
        assert pending["conclusion"] == "pending" and pending["summary"]["pending"] == 2
        assert pending["summary"]["issue_runs"] == 2
        check, sale = pending["runs"]
        assert [attempt["runner"] for attempt in check["attempts"]] == ["runner-a", "runner-b"]
        assert [attempt["outcome"] for attempt in check["attempts"]] == ["lease_expired", "running"]
        assert check["attempts"][0]["attempt_id"] == first.attempt_id
        assert check["binding"] is None
        assert sale["environment"] == {"id": "b", "name": "B", "database": "db-b", "physical_database": "pg-b"}
        assert sale["write_claim"]["reference"] == "SO-42" and not sale["write_claim"]["expired"]
        assert token not in json.dumps(pending)
        assert sale["issues"] == [{"kind": "result_pending", "status": "awaiting_results"}]

        batches.complete_odoo_check(second, Completion(outcome="completed", cleanup_ok=True, evidence=(
            Evidence(case_id="odoo-session", assertion_id="own-user-record", actual=True,
                     source="verified_rpc", reference="res.users:7"),
        )))
        batches.begin_write_package(sale_run, token)
        batches.complete(sale_run, Completion(outcome="completed", cleanup_ok=False, evidence=(
            Evidence(case_id="quote", assertion_id="total", actual=200, source="verified_rpc", reference="SO-42"),
        )), write_token=token)
        with store.engine.begin() as connection:
            connection.execute(Artifact.__table__.delete().where(
                Artifact.run_id == sale_run, Artifact.name == "report.junit.xml"))

        finished = web.get(f"/api/test-batches/{batch['id']}/trace").json()
        check, sale = finished["runs"]
        assert finished["conclusion"] == "not_passed"
        assert finished["summary"]["issues"] == 4 and finished["summary"]["issue_runs"] == 1
        assert check["issues"] == [] and check["attempts"][1]["outcome"] == "finished"
        assert [attempt["kind"] for attempt in sale["attempts"]] == ["write"]
        kinds = [issue["kind"] for issue in sale["issues"]]
        assert kinds == ["run_not_passed", "assertion_unverified", "cleanup_unconfirmed", "report_missing"]
        assert sale["issues"][1]["assertion_id"] == "tax"
        assert sale["issues"][3]["name"] == "report.junit.xml"
        assert [item["name"] for item in sale["reports"]] == ["report.html"]

        token_a, _ = store.issue("alice", "mcp")

        def mcp_call(path, arguments, name="test_batch_trace_get"):
            return web.post(path, headers={
                "Authorization": f"Bearer {token_a}", "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": name, "arguments": arguments}}).json()["result"]

        assert mcp_call("/mcp", {"batch_id": batch["id"]})["structuredContent"] == finished
        # A connection bound to one environment cannot read a batch spanning another.
        assert mcp_call("/mcp?binding_id=check-a", {"batch_id": batch["id"]})["isError"]
        assert mcp_call("/mcp?binding_id=check-a", {"environment_id": "b"}, "test_case_list")["isError"]
        assert mcp_call("/mcp?binding_id=check-a", {"environment_id": "b"}, "test_script_list")["isError"]
        scripts_a = web.get("/api/environments/a/test-scripts").json()
        assert [item["script_id"] for item in scripts_a] == ["odoo-readonly-check", "sale"]
        assert mcp_call("/mcp?binding_id=check-a", {"environment_id": "a"}, "test_script_list")["structuredContent"]["result"] == scripts_a
        recent = web.get("/api/test-batches?limit=10").json()
        assert [item["id"] for item in recent] == [batch["id"]]
        assert recent[0]["conclusion"] == "not_passed"
        assert recent[0]["counts"] == {
            "runs": 2, "passed": 1, "failed": 1, "unverified": 0, "pending": 0, "reconciling": 0, "cancelled": 0,
        }
        assert mcp_call("/mcp", {"limit": 10}, "test_batch_list")["structuredContent"]["result"] == recent
        # Bound MCP connection excludes multi-environment batches outside its bound environment.
        assert mcp_call("/mcp?binding_id=check-a", {"limit": 10}, "test_batch_list")["structuredContent"]["result"] == []
        assert web.get(f"/api/test-runs/{check_run}").json() == (
            mcp_call("/mcp?binding_id=check-a", {"run_id": check_run}, "test_run_get")["structuredContent"]
        )
        assert web.get(f"/api/test-runs/{check_run}/report").json() == (
            mcp_call("/mcp?binding_id=check-a", {"run_id": check_run}, "test_report_get")["structuredContent"]
        )

    with TestClient(create_app(store), base_url="https://testserver") as bob:
        bob.post("/api/session", json={"username": "bob", "password": "bob-password"})
        assert bob.get("/api/test-batches").json() == []
        assert bob.get("/api/environments/a/test-scripts").status_code == 404
        assert bob.get(f"/api/test-batches/{batch['id']}/trace").status_code == 404
        assert bob.get(f"/api/test-runs/{check_run}").status_code == 404
        assert bob.get(f"/api/test-runs/{check_run}/report").status_code == 404


def test_trace_covers_workflow_cancellation_and_write_reconciliation(tmp_path, monkeypatch):
    from sqlalchemy.orm import Session
    from dybot.runtime.runner import odoo_rpc
    from dybot.runtime.store import EnvironmentGrant
    from dybot.testbot.repositories import Dispatch, Repositories, RepositoryCreate, RepositoryScriptSave, WorkflowCreate

    store, batches = setup(tmp_path, monkeypatch, "lifecycle-trace.db")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("alice", "a")).test_case_edit = True
    store.grant_environment("bob", "a")

    # Workflow pytest in-flight cancellation & cancellable permission parity in get_trace
    repos = Repositories(batches)
    repo = repos.create("alice", RepositoryCreate(environment_id="a", slug="ci", name="CI"))
    script = repos.save_script("alice", repo["id"], RepositoryScriptSave(
        path="tests/test_ci.py", expected_revision=0, content="def test_ci():\n    assert True\n",
    ))
    wf = repos.create_workflow("alice", repo["id"], WorkflowCreate(
        name="CI", request_id="wf-1",
        targets=[Target(environment_id="a", script_id=script["script_id"], revision="r1")],
    ))
    wf_batch = repos.dispatch("alice", wf["id"], Dispatch(request_id="disp-1", ref="refs/heads/main"))
    claim = batches.claim_repository_pytest("pytest-worker-1")
    assert claim.run_id == wf_batch["runs"][0]["id"]
    # Submitter alice can cancel; read-only bob cannot cancel
    assert batches.get_trace("alice", wf_batch["id"])["cancellable"] is True
    assert batches.get_trace("bob", wf_batch["id"])["cancellable"] is False
    repos.cancel("alice", wf["id"], wf_batch["id"])
    cancelling_trace = batches.get_trace("alice", wf_batch["id"])
    assert cancelling_trace["cancelling"] is True and cancelling_trace["cancellable"] is False
    assert cancelling_trace["runs"][0]["attempts"][0]["outcome"] == "cancelling"
    assert cancelling_trace["runs"][0]["attempts"][0]["reason"] == "alice"

    # Generic write reconciliation records sanitized Odoo JSON-RPC spans on write attempt
    batches.register_database("b", "pg-erp")
    batches.register_script("po-rec", "r1", "c" * 64, (CasePlan(id="po-case", revision=1, assertions=(
        AssertionPlan(id="e2e_passed", expected=True),
    )),))
    po_batch = batches.start("alice", [Target(environment_id="b", script_id="po-rec", revision="r1")], "po-rec-1")
    po_run = po_batch["runs"][0]["id"]
    token = batches.claim_write(po_run, "PO-REC-01")
    batches.begin_write_package(po_run, token)
    batches.mark_write_unknown(po_run, token)

    seen_headers = []

    def respond_po(request):
        payload = json.loads(request.content)
        seen_headers.append(request.headers.get("traceparent"))
        if payload["params"]["method"] == "authenticate":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": 9})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": [{
            "id": 42, "partner_ref": "PO-REC-01", "state": "purchase",
        }]})

    client = httpx.Client(transport=httpx.MockTransport(respond_po))
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kwargs: client)
    rpc_calls = []
    env_b, _, ref = batches.reconciliation_context(po_run, token)
    with odoo_rpc(env_b, login=env_b.login,
                  observe=rpc_calls.append, trace=(po_batch["id"], "0" * 16)) as (_, execute):
        rows = execute("purchase.order", "search_read", [[["partner_ref", "=", ref]]], {"fields": ["state"]})
    assert rows[0]["state"] == "purchase"
    batches.complete_reconciliation(
        po_run, token, Completion(outcome="completed", cleanup_ok=True, evidence=(
            Evidence(case_id="po-case", assertion_id="e2e_passed", actual=True,
                     source="verified_rpc", reference="purchase.order:42"),
        )),
        rpc_calls=rpc_calls,
    )
    assert len(rpc_calls) == 2
    assert all(header.startswith(f"00-{po_batch['id']}-") for header in seen_headers)
    po_trace = batches.get_trace("alice", po_batch["id"])
    assert po_trace["conclusion"] == "passed"
    assert po_trace["summary"]["rpc_calls"] == 2
    assert po_trace["runs"][0]["write_claim"] is None
    assert po_trace["runs"][0]["attempts"][0]["rpc"]["calls"] == 2


def test_admin_cli_reconcile_run_and_interrupted_write_preserve_rpc_spans(tmp_path, monkeypatch, capsys):
    import sys
    import pytest
    from dybot.runtime.runner import odoo_rpc
    from dybot.testbot.admin import main as admin_main
    from dybot.testbot.batches import RoleSettings

    store, batches = setup(tmp_path, monkeypatch, "cli-trace.db")
    batches.register_database("a", "pg-cli-a")
    batches.register_role("a", RoleSettings(
        role="buyer", login="buyer-a", password="buyer-secret", company_id=4,
    ))
    batches.register_script("po-cli", "r1", "d" * 64, (
        CasePlan(id="po-01", revision=1, assertions=(
            AssertionPlan(id="e2e_passed", expected=True),
        )),
    ))
    batch = batches.start("alice", [Target(environment_id="a", script_id="po-cli", revision="r1")], "cli-b1")
    run_id = batch["runs"][0]["id"]
    token = batches.claim_write(run_id, "PO-CLI-LOST")
    batches.begin_write_package(run_id, token)

    headers_seen = []

    def interrupted_odoo(request):
        payload = json.loads(request.content)
        headers_seen.append(request.headers.get("traceparent"))
        method = payload["params"]["method"]
        if method == "authenticate":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": 8})
        model, op = payload["params"]["args"][3], payload["params"]["args"][4]
        if (model, op) == ("purchase.order", "search"):
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": []})
        if (model, op) == ("purchase.order", "create"):
            raise httpx.ReadError("network dropped after create sent", request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": True})

    real_client = httpx.Client
    monkeypatch.setattr("dybot.runtime.runner.httpx.Client", lambda **kw: real_client(transport=httpx.MockTransport(interrupted_odoo)))

    env_a, account = batches.browser_target(run_id, "buyer", write_token=token)
    trace_ctx = batches.run_trace_context(run_id, token)
    assert trace_ctx[0] == batch["id"] and len(trace_ctx[1]) == 16
    rpc_calls = []
    with pytest.raises(httpx.ReadError):
        with odoo_rpc(env_a, login=account.login, password=decrypt_environment_password(account.password_ciphertext),
                      retry=False, observe=rpc_calls.append, trace=trace_ctx) as (_, execute):
            execute("purchase.order", "search", [[["partner_ref", "=", "PO-CLI-LOST"]]], {"limit": 1})
            execute("purchase.order", "create", [{"partner_id": 6, "partner_ref": "PO-CLI-LOST"}], {})
    batches.mark_write_unknown(run_id, token, rpc_calls=rpc_calls)

    mid_events = batches.get_events("alice", run_id)["events"]
    assert [e["kind"] for e in mid_events].count("reconciliation_requested") == 1
    mid_trace = batches.get_trace("alice", batch["id"])
    assert mid_trace["summary"]["reconciling"] == 1
    assert mid_trace["summary"]["rpc_calls"] == 3 and mid_trace["summary"]["rpc_errors"] == 1
    err_span = mid_trace["runs"][0]["attempts"][0]["rpc_errors"][0]
    assert (err_span["model"], err_span["operation"], err_span["error_stage"]) == ("purchase.order", "create", "transport")

    outcome_file = tmp_path / "reconciled.json"
    outcome_file.write_text(Completion(
        outcome="completed", cleanup_ok=True, evidence=(
            Evidence(case_id="po-01", assertion_id="e2e_passed", actual=True,
                     source="verified_pytest", reference="purchase.order:77"),
        ),
    ).model_dump_json(), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "dybot.testbot.admin", "reconcile-run", run_id, token, str(outcome_file), "--execution-stopped",
    ])
    admin_main()
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["result"]["result"] == "passed"
    final_trace = batches.get_trace("alice", batch["id"])
    assert final_trace["conclusion"] == "passed"
    assert final_trace["summary"]["rpc_calls"] == 3
    assert all(h and h.startswith(f"00-{batch['id']}-") for h in headers_seen)
    assert "buyer-secret" not in json.dumps(batches.get_events("alice", run_id))
