import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from unittest.mock import patch
from xml.etree import ElementTree

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.tools.catalog import Catalog
from dybot.runtime.runner import main, run_cycle
from dybot.runtime.store import EnvironmentGrant, Run, Store
from dybot.testbot.batches import BatchRun, Batches, Completion, TestWorkflow as SavedWorkflow
from dybot.testbot.case_store import CaseRevision
from dybot.testbot.pytest_runner import pytest_completion
from dybot.testbot.repositories import Repositories


def test_mcp_repository_disable_batch_diff_and_retry_logs(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'mcp-regressions.db').as_posix()}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "Test", "https://odoo.example", "a", "reader", "")
    for username in ("editor", "reader"):
        store.add_user(username, f"{username}-password")
        store.grant_environment(username, "a")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
    tokens = {username: store.issue(username, "mcp")[0] for username in ("editor", "reader")}
    batches = Batches(store.engine)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        def mcp(tool, arguments, *, username="editor", error=False):
            result = web.post("/mcp", headers={
                "Authorization": f"Bearer {tokens[username]}",
                "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": tool, "arguments": arguments}}).raise_for_status().json()["result"]
            assert bool(result.get("isError")) is error, result
            return result.get("structuredContent")

        repo = mcp("test_repository_get", {"environment_id": "a"})
        scope = {"repository_id": repo["id"]}
        targets = []
        for path in ("test_one.py", "test_two.py"):
            script = mcp("test_repository_script_save", {**scope, "data": {
                "path": path, "expected_revision": 0, "content": "def test_same(): pass\n", "cases": [],
            }})
            targets.append({"environment_id": "a", "script_id": script["script_id"], "revision": "r1"})
        workflow = mcp("test_workflow_create", {**scope, "data": {
            "name": "CI", "request_id": "create", "targets": targets, "max_retries": 1,
        }})

        def dispatch(request_id, submitted_at):
            monkeypatch.setattr("dybot.testbot.batches.time_ns", lambda: submitted_at * 1_000_000)
            return mcp("test_workflow_dispatch", {
                "workflow_id": workflow["id"], "data": {"request_id": request_id},
            })

        def finish(claim, *, failed=False):
            junit = '<testsuite><testcase name="test_same">{}</testcase></testsuite>'
            completion, tests = pytest_completion(
                {"outcome": "test_failure" if failed else "passed", "exit_code": int(failed)},
                junit.format("<failure/>" if failed else "").encode(),
            )
            batches.complete_repository_pytest(claim, completion, tests=tests)

        baseline = dispatch("baseline", 100)
        for _ in targets:
            finish(batches.claim_repository_pytest("test-runner"))
        current = dispatch("current", 200)
        claim = batches.claim_repository_pytest("test-runner")
        logs_args = {"run_id": claim.run_id}
        batches.append_run_log(claim.run_id, claim.attempt_id, 1, "first attempt")
        logs = mcp("test_run_logs_get", logs_args)
        batches.complete_repository_pytest(claim, Completion(outcome="execution_error", cleanup_ok=True))
        failed_run = current["runs"][0]["id"]
        for _ in targets:
            next_claim = batches.claim_repository_pytest("test-runner")
            if next_claim.run_id == claim.run_id:
                batches.append_run_log(next_claim.run_id, next_claim.attempt_id, 1, "second attempt")
            finish(next_claim, failed=next_claim.run_id == failed_run)
        after = mcp("test_run_logs_get", {**logs_args, "after_sequence": logs["next_sequence"]})
        assert [(chunk["sequence"], chunk["content"]) for chunk in after["chunks"]] == [(2, "second attempt")]

        future = dispatch("future", 300)
        for _ in targets:
            finish(batches.claim_repository_pytest("test-runner"))
        diff = mcp("test_batch_diff_get", {"batch_id": current["id"]})
        assert diff["baseline_batch_id"] == baseline["id"]
        assert {failure["run_id"] for failure in diff["new_failures"]} == {failed_run}
        assert {failure["kind"] for failure in diff["new_failures"]} == {"assertion", "pytest"}
        analytics = mcp("test_workflow_analytics_get", {"workflow_id": workflow["id"]})
        assert [item["batch_id"] for item in analytics["trend"]] == [baseline["id"], current["id"], future["id"]]
        failed_script = next(run["script_id"] for run in current["runs"] if run["id"] == failed_run)
        unstable = [item for item in analytics["flaky_tests"] if item["kind"] == "pytest"]
        assert [(item["script_id"], item["flips"]) for item in unstable] == [(failed_script, 2)]

        archived = mcp("test_repository_update", {**scope, "data": {
            "expected_revision": repo["revision"], "name": repo["name"], "active": False,
        }})
        mcp("test_repository_get", {"environment_id": "a"}, username="reader", error=True)
        assert mcp("test_repository_get", scope) == archived


def test_dedicated_runner_only_claims_repository_pytest(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["dybot.runtime.runner", "--repository-pytest", "--once"])
    monkeypatch.setenv("DYBOT_DATABASE_URL", "sqlite://")
    monkeypatch.setenv("DYBOT_RUNNER_ID", "ci-host")
    monkeypatch.setenv("DYBOT_REPOSITORY_PYTEST_IMAGE", "pytest@sha256:" + "b" * 64)
    calls = []
    monkeypatch.setattr("dybot.runtime.runner.run_repository_pytest_once",
                        lambda store, image, *, runner_id: calls.append((image, runner_id)))
    monkeypatch.setattr("dybot.runtime.runner.run_cycle", lambda *_args, **_kwargs: pytest.fail("Claimed general jobs"))
    main()
    assert calls == [("pytest@sha256:" + "b" * 64, "ci-host")]


def test_runner_scans_cancellations_once_and_respects_scheduler_owner(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'runner.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("DYBOT_REPOSITORY_PYTEST_IMAGE", "pytest@sha256:" + "b" * 64)
    command.upgrade(Config("alembic.ini"), "head")
    for mode, interval, dispatches in [
        ([], "0", 1), ([], "30", 0), ([], None, 0), ([], "", 0),
        (["--repository-pytest"], "0", 0), (["--e2e-pytest"], "0", 0),
    ]:
        monkeypatch.setattr(sys, "argv", ["dybot.runtime.runner", "--once", *mode])
        if interval is None:
            monkeypatch.delenv("DYBOT_TESTBOT_SCHEDULER_INTERVAL", raising=False)
        else:
            monkeypatch.setenv("DYBOT_TESTBOT_SCHEDULER_INTERVAL", interval)
        with patch.object(Batches, "expire_pytest_cancellations", return_value=False) as sweep, \
                patch.object(Repositories, "dispatch_due_schedules", return_value=False) as dispatch:
            main()
        sweep.assert_called_once()
        assert dispatch.call_count == dispatches


def test_native_ci_trigger_tokens_schedules_sync_targets_and_local_queue(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_NATIVE_CI_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'native-ci.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    command.check(cfg)
    store = Store(url)
    for username in ("ci", "reader", "outsider"):
        store.add_user(username, f"{username}-pass")
    store.add_environment("a", "A", "https://odoo.example", "a", "read", "ODOO_PASSWORD")
    store.add_environment("b", "B", "https://odoo-b.example", "b", "read", "ODOO_PASSWORD")
    store.grant_environment("ci", "a")
    store.grant_environment("ci", "b")
    store.grant_environment("reader", "a")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("ci", "a")).test_case_edit = True
        db.add(CaseRevision(environment_id="a", case_id="manual-case", revision=1, username="ci",
                            content={"assertions": [{"id": "ok", "expected": True}]}))
    batches = Batches(store.engine)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "ci", "password": "ci-pass"}).raise_for_status()
        csrf = {"X-CSRF-Token": login.json()["csrf_token"]}
        mcp_token = store.issue("ci", "mcp")[0]

        def mcp(name, arguments, *, error=False):
            res = web.post("/mcp", headers={
                "Authorization": f"Bearer {mcp_token}", "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                     "params": {"name": name, "arguments": arguments}})
            assert res.status_code == 200
            payload = res.json()["result"]
            assert bool(payload.get("isError")) == error, payload
            return payload.get("structuredContent")

        repo = web.post("/api/test-repositories", headers=csrf, json={
            "environment_id": "a", "name": "ERP CI", "slug": "erp-ci",
        }).raise_for_status().json()
        base = f"/api/test-repositories/{repo['id']}"
        source = {"path": "tests/test_sales.py", "expected_revision": 0, "content": "def test_sales():\n    assert True\n"}
        script = web.put(f"{base}/script", headers=csrf, json=source).raise_for_status().json()

        # Manual (.json) scripts cannot be scheduled for unattended CI or issued trigger tokens
        manual_script = web.put(f"{base}/script", headers=csrf, json={
            "path": "tests/manual_quote.json", "expected_revision": 0, "content": '{"manual": true}\n',
            "cases": [{"case_id": "manual-case", "revision": 1}],
        }).raise_for_status().json()
        assert manual_script["executor"] == "manual"
        assert web.post(f"{base}/workflows", headers=csrf, json={
            "name": "Bad Manual Schedule", "request_id": "bad-sched", "schedule_interval_seconds": 900,
            "targets": [{"script_id": manual_script["script_id"], "revision": "r1", "environment_id": "a"}],
        }).status_code == 409

        # Case-bound .py scripts use odoo-e2e-pytest and ARE eligible for unattended CI workflows
        e2e_script = web.put(f"{base}/script", headers=csrf, json={
            "path": "tests/test_e2e_flow.py", "expected_revision": 0, "content": "def test_flow():\n    assert True\n",
            "cases": [{"case_id": "manual-case", "revision": 1}],
        }).raise_for_status().json()
        assert e2e_script["executor"] == "odoo-e2e-pytest"

        workflow = web.post(f"{base}/workflows", headers=csrf, json={
            "name": "Nightly & Gate CI", "request_id": "create-ci", "schedule_interval_seconds": 900,
            "targets": [{"script_id": script["script_id"], "revision": "r1", "environment_id": "a",
                         "odoo_user_uid": 42, "odoo_user_login": "buyer"}],
        }).raise_for_status().json()
        workflow_id = workflow["id"]
        workflow_url = f"/api/test-workflows/{workflow_id}"
        assert workflow["schedule_interval_seconds"] == 900
        assert workflow["next_run_at"] is not None
        assert workflow["trigger_enabled"] is False

        # Issue revocable CI trigger token and verify no secret leaks in list endpoints
        issued = web.post(f"{workflow_url}/trigger-token", headers=csrf)
        assert issued.status_code == 201
        assert issued.headers["cache-control"] == "private, no-store"
        ci_token = issued.json()["token"]
        assert ci_token.startswith("dyci_")
        assert ci_token not in json.dumps(web.get(f"{base}/workflows").json())
        assert web.get(f"{base}/workflows").json()[0]["trigger_enabled"] is True

        # Save r2 (failing) while workflow still pins r1
        changed = web.put(f"{base}/script", headers=csrf, json={
            **source, "expected_revision": 1, "content": source["content"].replace("True", "False"),
        }).raise_for_status().json()

        def trigger(token=ci_token, req_id="hook-1", ref="refs/heads/main", sha="b" * 40, reason="post-receive"):
            return web.post(f"{workflow_url}/trigger", headers={"Authorization": f"Bearer {token}"}, json={
                "request_id": req_id, "ref": ref, "commit_sha": sha, "reason": reason,
            })

        assert web.post(f"{workflow_url}/trigger", json={"request_id": "no-auth"}).status_code == 401
        assert trigger(token="dyci_" + "x" * 48).status_code == 401

        with ThreadPoolExecutor(max_workers=2) as pool:
            deliveries = list(pool.map(lambda _: trigger(), range(2)))
        assert all(r.status_code == 202 for r in deliveries)
        batch_id = deliveries[0].json()["id"]
        assert deliveries[1].json()["id"] == batch_id
        assert trigger(reason="different-metadata").status_code == 409

        queue_a = web.get("/api/environments/a/test-runners").raise_for_status().json()
        assert queue_a == mcp("test_runner_list", {"environment_id": "a"})
        assert queue_a["queue"]["queued_pytest"] == 1

        # Scheduled CI overlap guard: while batch_id is queued/in-flight, due schedule advances next_run_at without piling up
        with Session(store.engine) as db, db.begin():
            wf_row = db.get(SavedWorkflow, workflow_id)
            wf_row.next_run_at = 1000
        repos = Repositories(batches)
        assert repos.dispatch_due_schedules(now=2000) is False
        assert len(web.get(f"{workflow_url}/runs").json()) == 1
        with Session(store.engine) as db:
            assert db.get(SavedWorkflow, workflow_id).next_run_at == 2800

        # Execute the queued batch and verify wait-batch CLI gate exits 0 on passed batch
        image = os.getenv("DYBOT_DOCKER_PYTEST_IMAGE")
        if not image:
            image = "pytest@sha256:" + "a" * 64

            def fake_exec(package, digest, img, *, log, junit, **_kw):
                suite = ElementTree.Element("testsuite")
                case = ElementTree.SubElement(suite, "testcase", name="test_sales")
                if b"False" in package:
                    ElementTree.SubElement(case, "failure", message="failed")
                    junit.extend(ElementTree.tostring(suite))
                    log.extend(b"1 failed")
                    return "container", {"outcome": "test_failure", "exit_code": 1}
                junit.extend(ElementTree.tostring(suite))
                log.extend(b"1 passed")
                return "container", {"outcome": "passed", "exit_code": 0, "image": img, "sha256": digest}

            monkeypatch.setattr("dybot.runtime.runner.execute_offline_pytest", fake_exec)

        assert run_cycle(store, once=True, runner_id="ci-worker", pytest_image=image)
        history = web.get(f"{workflow_url}/runs").json()
        assert history[0]["id"] == batch_id
        assert history[0]["conclusion"] == "passed"
        assert history[0]["duration_ms"] is not None and history[0]["duration_ms"] >= 0
        assert history[0]["source"] == {
            "trigger": "token", "ref": "refs/heads/main", "commit_sha": "b" * 40, "reason": "post-receive",
        }
        gate_ok = subprocess.run(
            [sys.executable, "-m", "dybot.testbot.admin", "wait-batch", "ci", batch_id, "--timeout", "5"],
            env={**os.environ, "DYBOT_DATABASE_URL": url}, capture_output=True, text=True, check=False,
        )
        assert gate_ok.returncode == 0, gate_ok.stderr

        # One-click sync_targets upgrades r1 -> r2 with optimistic locking
        assert web.post(f"{workflow_url}/sync-targets", headers=csrf, json={"expected_revision": 99}).status_code == 409
        synced = mcp("test_workflow_sync_targets", {"workflow_id": workflow_id, "data": {"expected_revision": 1}})
        assert synced["revision"] == 2
        assert synced["targets"][0]["odoo_user_uid"] == 42
        assert synced["upgraded"] == [{
            "script_id": script["script_id"], "path": "tests/test_sales.py", "from_revision": "r1", "to_revision": "r2",
        }]
        noop_sync = web.post(f"{workflow_url}/sync-targets", headers=csrf, json={"expected_revision": 2}).raise_for_status().json()
        assert noop_sync["revision"] == 2 and noop_sync["upgraded"] == []

        # Scheduled CI now dispatches r2 when due, runs, fails, and wait-batch CLI exits 2!
        with Session(store.engine) as db, db.begin():
            db.get(SavedWorkflow, workflow_id).next_run_at = 3000
        assert run_cycle(store, once=True, runner_id="ci-worker", pytest_image=image)
        runs_after_sched = web.get(f"{workflow_url}/runs").json()
        sched_batch = next(item for item in runs_after_sched if item["id"] != batch_id)
        assert sched_batch["source"]["trigger"] == "schedule"
        assert sched_batch["workflow_revision"] == 2
        # Complete the scheduled run if run_cycle only dispatched or already ran it
        if sched_batch["conclusion"] == "pending":
            assert run_cycle(store, once=True, runner_id="ci-worker", pytest_image=image)
        sched_detail = web.get(f"/api/test-batches/{sched_batch['id']}").raise_for_status().json()
        assert sched_detail["runs"][0]["script_digest"] == changed["sha256"]
        assert sched_detail["all_passed"] is False
        gate_fail = subprocess.run(
            [sys.executable, "-m", "dybot.testbot.admin", "wait-batch", "ci", sched_batch["id"], "--timeout", "5"],
            env={**os.environ, "DYBOT_DATABASE_URL": url}, capture_output=True, text=True, check=False,
        )
        assert gate_fail.returncode == 2
        retry = web.post(f"{workflow_url}/runs/{batch_id}/rerun", headers=csrf,
                         json={"request_id": "repeat-original"}).raise_for_status().json()
        with Session(store.engine) as db:
            link = db.get(BatchRun, retry["runs"][0]["id"])
            assert (link.odoo_user_uid, link.odoo_user_login) == (42, "buyer")

        # Revoking editor permission or revoking trigger token immediately blocks trigger endpoint
        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("ci", "a")).test_case_edit = False
        assert trigger(req_id="hook-denied").status_code == 401
        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("ci", "a")).test_case_edit = True
        revoked = mcp("test_workflow_trigger_token_revoke", {"workflow_id": workflow_id})
        assert revoked["trigger_enabled"] is False
        assert trigger(req_id="hook-after-revoke").status_code == 401


def test_repository_mcp_crud_and_workflow_run(tmp_path, monkeypatch):
    url = os.getenv("DYBOT_REPOSITORY_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'repositories.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    for user in ("editor", "reader", "outsider"):
        store.add_user(user, user + "-pass")
    for environment in ("a", "b"):
        store.add_environment(environment, environment, "https://odoo.example", environment, "read", "ODOO_PASSWORD")
    store.grant_environment("editor", "a")
    store.grant_environment("editor", "b")
    store.grant_environment("reader", "a")
    store.grant_environment("outsider", "b")
    Catalog(store.engine).bind("check-b", "environment-check", "b")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
        for revision, amount in [(1, 200), (2, 201)]:
            db.add(CaseRevision(environment_id="a", case_id="quote", revision=revision, username="editor",
                                content={"assertions": [{"id": "subtotal", "expected": amount}]}))
    tokens = {user: store.issue(user, "mcp")[0] for user in ("editor", "reader", "outsider")}

    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "editor", "password": "editor-pass"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}

        def mcp(name, arguments, *, user="editor", path="/mcp", error=False):
            response = web.post(path, headers={
                "Authorization": "Bearer " + tokens[user], "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "method": "tools/call", "id": 1,
                     "params": {"name": name, "arguments": arguments}})
            assert response.status_code == 200
            result = response.json()["result"]
            assert bool(result.get("isError")) == error, result
            return result.get("structuredContent")

        repo = mcp("test_repository_create", {"data": {
            "environment_id": "a", "slug": "sale", "name": "Sale tests",
        }})
        repository_id = repo["id"]
        assert web.get("/api/test-repositories").json() == [repo]
        assert web.get("/api/test-repositories?include_permissions=true").json() == [{**repo, "can_edit": True}]
        assert mcp("test_repository_list", {}, user="outsider") == {"result": []}
        scope = {"repository_id": repository_id}
        mcp("test_repository_get", scope, path="/mcp?binding_id=check-b", error=True)
        script_path = "tests/test_sale.py"
        source = "def test_sale():\n    assert 2 * 100 == 200\n"
        upload = {"path": script_path, "expected_revision": 0, "content": source}
        mcp("test_repository_script_save", {**scope, "data": upload}, user="reader", error=True)
        bad_path = web.put(f"/api/test-repositories/{repository_id}/script", headers=headers,
                           json={**upload, "path": "../test_sale.py"})
        assert bad_path.status_code == 422
        first = mcp("test_repository_script_save", {**scope, "data": upload})
        assert first["sha256"] == sha256(source.encode()).hexdigest()
        assert first["executor"] == "repository-pytest"
        workflow = mcp("test_workflow_create", {**scope, "data": {
            "name": "Sale CI", "request_id": "create-1",
            "targets": [{"environment_id": "a", "script_id": first["script_id"], "revision": "r1"}],
        }})
        assert web.get(f"/api/test-repositories/{repository_id}/workflows").json() == [workflow]
        second = mcp("test_repository_script_save", {**scope, "data": {
            **upload, "expected_revision": 1, "content": source.replace("== 200", "== 201"),
        }})
        assert second["revision"] == 2 and second["sha256"] != first["sha256"]
        mcp("test_repository_script_save", {**scope, "data": upload}, error=True)
        history = mcp("test_repository_script_get", {**scope, "path": script_path, "revision": 1})
        assert history["content"] == source and history["script_revision"] == "r1"
        assert (history["revision"], history["current_revision"]) == (1, 2)

        workflow_id = workflow["id"]
        parameters = {"request_id": "dispatch-1", "ref": "refs/heads/main", "commit_sha": "a" * 40}
        batch = mcp("test_workflow_dispatch", {"workflow_id": workflow_id, "data": parameters})
        path = f"/api/test-workflows/{workflow_id}/runs"
        assert web.post(path, json=parameters, headers=headers).json() == batch
        run = batch["runs"][0]
        assert (run["status"], run["revision"], run["script_digest"]) == ("test_queued", "r1", first["sha256"])
        assert web.post(f"{path}/{batch['id']}/rerun", json={"request_id": "retry-1"}, headers=headers).status_code == 409
        image = os.getenv("DYBOT_DOCKER_PYTEST_IMAGE")
        if not image:
            image = "pytest@sha256:" + "a" * 64

            def execute(package, digest, image, *, log, junit, **_kwargs):
                assert sha256(package).hexdigest() == digest
                suite = ElementTree.Element("testsuite")
                case = ElementTree.SubElement(suite, "testcase", name="test_sale")
                if b"skip" in package:
                    ElementTree.SubElement(case, "skipped", message="fixture is unavailable")
                elif package != source.encode():
                    ElementTree.SubElement(case, "failure", message="amount differs")
                junit.extend(ElementTree.tostring(suite))
                if package == source.encode():
                    log.extend(b"1 passed")
                    return "container", {"outcome": "passed", "exit_code": 0, "image": image, "sha256": digest}
                if b"skip" in package:
                    return "container", {"outcome": "passed", "exit_code": 0}
                log.extend(b"1 failed")
                return "container", {"outcome": "test_failure", "exit_code": 1}

            monkeypatch.setattr("dybot.runtime.runner.execute_offline_pytest", execute)
        assert run_cycle(store, once=True, runner_id="pytest-runner", pytest_image=image)
        trace = web.get(f"/api/test-batches/{batch['id']}/trace").json()
        assert trace["conclusion"] == "passed"
        assert trace["runs"][0]["attempts"][0]["runner"] == "pytest-runner"
        artifacts = web.get(f"/api/runs/{run['id']}/artifacts").json()
        assert {item["name"] for item in artifacts} == {
            "pytest.log", "pytest.junit.xml", "pytest.receipt.json", "report.html", "report.junit.xml",
        }
        receipt_id = next(item["id"] for item in artifacts if item["name"] == "pytest.receipt.json")
        assert web.get(f"/api/artifacts/{receipt_id}").json() == {
            "outcome": "passed", "exit_code": 0, "image": image, "sha256": first["sha256"],
        }
        log_id = next(item["id"] for item in artifacts if item["name"] == "pytest.log")
        assert b"1 passed" in web.get(f"/api/artifacts/{log_id}").content
        assert mcp("test_workflow_runs", {"workflow_id": workflow_id})["result"] == web.get(path).json()
        analytics = web.get(f"/api/test-workflows/{workflow_id}/analytics").raise_for_status().json()
        assert analytics["workflow_id"] == workflow_id
        assert analytics["batch_count"] == 1 and analytics["completed_count"] == 1
        assert analytics["pass_rate"] == 1 and analytics["p95_duration_ms"] is not None
        assert mcp("test_workflow_analytics_get", {"workflow_id": workflow_id}) == analytics
        definition = {"name": "Sale CI updated", "expected_revision": 1,
                      "targets": [{**workflow["targets"][0], "revision": "r2"}]}
        update = {"workflow_id": workflow_id, "data": definition}
        mcp("test_workflow_update", update, user="reader", error=True)
        mcp("test_workflow_update", update, path="/mcp?binding_id=check-b", error=True)
        updated_workflow = mcp("test_workflow_update", update)
        assert updated_workflow["id"] == workflow_id and updated_workflow["revision"] == 2
        assert web.post(path, json=parameters, headers=headers).json()["workflow_revision"] == 1
        replayed_create = mcp("test_workflow_create", {**scope, "data": {
            "name": "Sale CI", "request_id": "create-1", "targets": workflow["targets"],
        }})
        assert replayed_create == updated_workflow

        queued = mcp("test_workflow_dispatch", {"workflow_id": workflow_id, "data": {"request_id": "cancel-queued"}})
        cancel_args = {"workflow_id": workflow_id, "batch_id": queued["id"]}
        mcp("test_workflow_cancel", cancel_args, user="reader", error=True)
        mcp("test_workflow_cancel", cancel_args, path="/mcp?binding_id=check-b", error=True)
        cancelled = mcp("test_workflow_cancel", cancel_args)
        assert cancelled == web.post(f"{path}/{queued['id']}/cancel", headers=headers).json()
        assert cancelled["runs"][0]["result"]["diagnostic"] == "cancelled_before_start"
        assert any(item["conclusion"] == "cancelled" for item in web.get(path).json() if item["id"] == queued["id"])
        assert mcp("test_batch_trace_get", {"batch_id": queued["id"]})["conclusion"] == "cancelled"

        cancelling = mcp("test_workflow_dispatch", {"workflow_id": workflow_id, "data": {"request_id": "cancel-running"}})
        runs = Batches(store.engine)
        claim = runs.claim_repository_pytest("central")
        assert claim.run_id == cancelling["runs"][0]["id"] and not runs.pytest_should_stop(claim)
        stopped = web.post(f"{path}/{cancelling['id']}/cancel", headers=headers).raise_for_status().json()
        assert stopped["runs"][0]["status"] == "test_cancelling" and runs.pytest_should_stop(claim)
        assert runs.claim_repository_pytest("central") is None
        with Session(store.engine) as db, db.begin():
            db.get(Run, claim.run_id).lease_until = 0
        assert runs.expire_pytest_cancellations()
        assert not runs.expire_pytest_cancellations()
        report = mcp("test_report_get", {"run_id": claim.run_id})
        assert report["result"]["diagnostic"] == "pytest_cancellation_unconfirmed"
        failed_workflow = mcp("test_workflow_create", {**scope, "data": {
            "name": "Mixed CI", "request_id": "create-2",
            "targets": [{"environment_id": "a", "script_id": second["script_id"], "revision": revision}
                        for revision in ("r1", "r2")],
        }})
        failing_batch = mcp("test_workflow_dispatch", {
            "workflow_id": failed_workflow["id"], "data": {"request_id": "dispatch-2"},
        })
        for _ in range(2):
            assert run_cycle(store, once=True, runner_id="pytest-runner", pytest_image=image)
        original = web.get(f"/api/test-batches/{failing_batch['id']}").raise_for_status().json()
        passed, failed = original["runs"]
        assert passed["result"]["result"] == "passed"
        report = web.get(f"/api/test-runs/{failed['id']}/report").json()
        assert report["result"]["result"] == "business_failure"
        assert report["result"]["cases"][0]["assertions"][0]["actual"] is False
        assert report["result"]["pytest_tests"][0]["name"].endswith("test_sale")
        assert report["result"]["pytest_tests"][0]["status"] == "failed"
        assert report == mcp("test_report_get", {"run_id": failed["id"]})
        selection = {"request_id": "retry-mixed", "scope": "unsuccessful"}
        retry_path = f"/api/test-workflows/{failed_workflow['id']}/runs/{original['id']}/rerun"
        args = {"workflow_id": failed_workflow["id"], "batch_id": original["id"], "data": selection}
        mcp("test_workflow_rerun", args, path="/mcp?binding_id=check-b", error=True)
        subset = mcp("test_workflow_rerun", args)
        assert subset == web.post(retry_path, json=selection, headers=headers).raise_for_status().json()
        assert web.post(retry_path, json={**selection, "scope": "all"}, headers=headers).status_code == 409
        assert (subset["rerun_of"], subset["rerun_scope"], subset["workflow_revision"]) == (original["id"], "unsuccessful", 1)
        assert len(subset["runs"]) == 1 and subset["runs"][0]["script_digest"] == failed["script_digest"]
        assert run_cycle(store, once=True, runner_id="pytest-runner", pytest_image=image)
        assert web.get(f"/api/test-batches/{original['id']}").json() == original
        assert mcp("test_batch_trace_get", {"batch_id": subset["id"]})["rerun_scope"] == "unsuccessful"
        assert web.post(f"{path}/{batch['id']}/rerun", json=selection, headers=headers).status_code == 409
        skipped = mcp("test_repository_script_save", {**scope, "data": {
            **upload, "expected_revision": 2,
            "content": "import pytest\n\ndef test_sale():\n    pytest.skip('fixture is unavailable')\n",
        }})
        skip_workflow = mcp("test_workflow_create", {**scope, "data": {
            "name": "Skipping CI", "request_id": "create-3",
            "targets": [{"environment_id": "a", "script_id": skipped["script_id"], "revision": "r3"}],
        }})
        skip_batch = mcp("test_workflow_dispatch", {
            "workflow_id": skip_workflow["id"], "data": {"request_id": "dispatch-3"},
        })
        assert run_cycle(store, once=True, runner_id="pytest-runner", pytest_image=image)
        skip_report = mcp("test_report_get", {"run_id": skip_batch["runs"][0]["id"]})
        assert skip_report["result"]["result"] == "unverified"
        assert skip_report["result"]["diagnostic"] == "pytest_skipped"
        assert skip_report["result"]["pytest_tests"][0]["status"] == "skipped"
        assert not web.get(f"/api/test-batches/{skip_batch['id']}").json()["all_passed"]
        retry = mcp("test_workflow_rerun", {
            "workflow_id": workflow_id, "batch_id": batch["id"], "data": {"request_id": "retry-1"},
        })
        assert retry["id"] != batch["id"] and retry["rerun_of"] == batch["id"]
        assert retry["rerun_scope"] == "all"
        assert retry["source"] == batch["source"]
        assert retry["workflow_revision"] == batch["workflow_revision"] == 1
        assert retry["runs"][0]["script_digest"] == first["sha256"]

        assert not mcp("test_repository_script_archive", {
            **scope, "path": script_path, "data": {"expected_revision": 3},
        })["active"]
        assert web.get(f"/api/test-repositories/{repository_id}/scripts").json() == []
        assert web.post(path, json={**parameters, "request_id": "blocked"}, headers=headers).status_code == 409
        assert mcp("test_repository_script_get", {**scope, "path": script_path, "revision": 1})["content"] == source
        script_url = f"/api/test-repositories/{repository_id}/script"
        archived_history = mcp("test_repository_script_history", {**scope, "path": script_path, "limit": 2})
        assert archived_history == web.get(f"{script_url}/history", params={"path": script_path, "limit": 2}).json()
        assert (archived_history["active"], archived_history["can_restore"], archived_history["next_before"]) == (False, True, 2)
        assert [item["revision"] for item in archived_history["revisions"]] == [3, 2]
        older = mcp("test_repository_script_history", {**scope, "path": script_path, "before": archived_history["next_before"]})
        assert older["revisions"] == [{"revision": 1, "sha256": first["sha256"], "executor": "repository-pytest"}]
        assert older["next_before"] is None
        assert not mcp("test_repository_script_history", {**scope, "path": script_path}, user="reader")["can_restore"]
        mcp("test_repository_script_history", {**scope, "path": script_path}, path="/mcp?binding_id=check-b", error=True)

        restore = {"revision": 1, "expected_revision": 3}
        restore_args = {**scope, "path": script_path, "data": restore}
        mcp("test_repository_script_restore", restore_args, user="reader", error=True)
        mcp("test_repository_script_restore", restore_args, path="/mcp?binding_id=check-b", error=True)
        restored = mcp("test_repository_script_restore", restore_args)
        assert (restored["active"], restored["revision"], restored["sha256"]) == (True, 4, first["sha256"])
        assert restored["cases"][0]["revision"] == 4
        assert web.post(f"{script_url}/restore", params={"path": script_path}, json=restore, headers=headers).status_code == 409
        assert web.get(script_url, params={"path": script_path}).json()["content"] == source
        assert web.get(script_url, params={"path": script_path, "revision": 2}).json()["sha256"] == second["sha256"]

        business_path = "tests/quote.py"
        business_script = {"path": business_path, "content": source, "expected_revision": 0}
        business_first = mcp("test_repository_script_save", {**scope, "data": {
            **business_script, "cases": [{"case_id": "quote", "revision": 1}],
        }})
        changed_source = source.replace("== 200", "== 201")
        business_update = {**business_script, "content": changed_source, "expected_revision": 1}
        business_second = mcp("test_repository_script_save", {**scope, "data": business_update})
        assert business_second["executor"] == business_first["executor"] == "odoo-e2e-pytest"
        assert business_second["cases"] == business_first["cases"] == [{
            "id": "quote", "revision": 1, "assertions": [{"id": "subtotal", "expected": 200}],
        }]
        latest = mcp("test_repository_script_get", {**scope, "path": business_path})
        assert (latest["content"], latest["revision"]) == (changed_source, 2)
        assert web.get(script_url, params={"path": business_path}).json() == latest
        business_third = web.put(script_url, json={**business_update, "expected_revision": 2, "cases": []}, headers=headers)
        assert business_third.status_code == 200
        assert business_third.json()["executor"] == "repository-pytest"
        assert mcp("test_repository_script_get", {**scope, "path": business_path, "revision": 2}) == {
            **latest, "current_revision": 3,
        }
        restored_business = web.post(f"{script_url}/restore", params={"path": business_path}, headers=headers,
                                     json={"revision": 1, "expected_revision": 3})
        assert restored_business.status_code == 201
        restored_business = restored_business.json()
        assert (restored_business["revision"], restored_business["sha256"], restored_business["executor"]) == (
            4, business_first["sha256"], "odoo-e2e-pytest",
        )
        assert restored_business["cases"] == business_first["cases"]

        mcp("test_repository_update", {**scope, "data": {
            "name": "Sale tests", "expected_revision": 1, "active": False,
        }})
        assert web.get("/api/test-repositories").json() == []
        assert web.post(f"{script_url}/restore", params={"path": script_path}, headers=headers,
                        json={"revision": 1, "expected_revision": 4}).status_code == 409
        assert web.get(path).json()
        assert web.post(path, json=parameters, headers=headers).json()["id"] == batch["id"]
        reader = web.post("/api/session", json={"username": "reader", "password": "reader-pass"}).raise_for_status().json()
        visible = web.get("/api/test-repositories?include_archived=true&include_permissions=true").json()
        assert len(visible) == 1 and not visible[0]["can_edit"]
        denied = web.put(script_url, json=upload, headers={"X-CSRF-Token": reader["csrf_token"]})
        assert denied.status_code == 403
