"""End-to-end verification of Testbot P1 (admin APIs, webhooks, MCP parity), and P2 (live logs, scheduler)."""

from hashlib import sha256
from time import time

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.artifacts import ArtifactService
from dybot.runtime.store import EnvironmentGrant, Run, Store, User, encrypt_environment_password
from dybot.testbot.batches import (
    Batch, BatchRun, Batches, ODOO_E2E_PYTEST, TestRepository as RepositoryRecord,
    TestRunEvent as RunEvent, TestRunLogChunk, TestWebhookDelivery, TestWorkflow as WorkflowRecord, WriteSlot,
)
from dybot.testbot.notifications import notify_workflow_batch_if_needed, send_test_webhook
from dybot.testbot.retention import prune_history
from dybot.testbot.scheduler import TestbotScheduler


def _setup_store(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'p012.db').as_posix()}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key-p012")
    monkeypatch.setenv("DYBOT_SYNC_WEBHOOKS", "1")
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")
    store = Store(url)
    store.add_user("admin", "admin-password")
    store.add_user("dev", "dev-password")
    with Session(store.engine) as db, db.begin():
        db.get(User, "admin").environment_admin = True
    store.add_environment("env-a", "Env A", "https://odoo-a.example", "db_a", "reader", "ODOO_A_PW")
    store.add_environment("env-b", "Env B", "https://odoo-b.example", "db_b", "reader", "ODOO_B_PW")
    store.grant_environment("admin", "env-a")
    store.grant_environment("dev", "env-a")
    store.grant_environment("dev", "env-b")
    return store, cfg


def test_local_e2e_admin_mcp_parity_and_live_logs(tmp_path, monkeypatch):
    store, _ = _setup_store(tmp_path, monkeypatch)
    batches = Batches(store.engine)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        # Non-admin blocked from admin Testbot config endpoints
        dev_login = web.post("/api/session", json={"username": "dev", "password": "dev-password"})
        dev_csrf = {"X-CSRF-Token": dev_login.json()["csrf_token"]}
        assert web.get("/api/admin/environments/env-a/testbot-config").status_code == 403

        # Admin configures write database, roles and member edit permission via HTTP APIs
        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}

        db_resp = web.put("/api/admin/environments/env-a/testbot-database", headers=admin_csrf,
                          json={"physical_database": "pg-odoo-a"})
        assert db_resp.status_code == 200 and db_resp.json()["physical_database"] == "pg-odoo-a"

        role_resp = web.put("/api/admin/environments/env-a/testbot-roles/salesperson", headers=admin_csrf,
                            json={"login": "sales@example.com", "password_ref": "SALES_PW", "company_id": 7})
        assert role_resp.status_code == 200 and role_resp.json()["company_id"] == 7

        temp_role = web.put("/api/admin/environments/env-a/testbot-roles/temp-role", headers=admin_csrf,
                            json={"login": "tmp@example.com", "password_ref": "TMP_PW", "company_id": 1})
        assert temp_role.status_code == 200
        assert web.delete("/api/admin/environments/env-a/testbot-roles/temp-role", headers=admin_csrf).status_code == 204

        grant_resp = web.put("/api/admin/environments/env-a/testbot-grants/dev", headers=admin_csrf,
                             json={"test_case_edit": True})
        assert grant_resp.status_code == 200 and grant_resp.json()["test_case_edit"] is True

        cfg_resp = web.get("/api/admin/environments/env-a/testbot-config")
        assert cfg_resp.status_code == 200
        cfg = cfg_resp.json()
        assert cfg["write_database"] == "pg-odoo-a"
        assert [r["role"] for r in cfg["roles"]] == ["salesperson"]
        assert any(m["username"] == "dev" and m["test_case_edit"] is True for m in cfg["members"])

        # Switch to dev user and issue an environment-bound MCP token for env-a
        dev_login = web.post("/api/session", json={"username": "dev", "password": "dev-password"})
        dev_csrf = {"X-CSRF-Token": dev_login.json()["csrf_token"]}
        mcp_token = web.post("/api/environments/env-a/mcp-tokens", headers=dev_csrf).json()["token"]

        def mcp_call(name, arguments=None):
            return web.post("/mcp", headers={
                "Authorization": f"Bearer {mcp_token}",
                "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }).json()["result"]

        # MCP discovers environment roles without secrets and creates case + repo WITHOUT passing environment_id
        roles = mcp_call("test_environment_roles_list", {})["structuredContent"]["result"]
        assert roles == [{"role": "salesperson", "company_id": 7}]

        case = mcp_call("test_case_create", {
            "id": "E2E-001", "module": "sale", "role": "salesperson",
            "steps": "Confirm sale order in browser",
            "expected": "Order state becomes sale",
        })["structuredContent"]
        assert case["revision"] == 1

        repo = mcp_call("test_repository_create", {
            "data": {"slug": "e2e-suite", "name": "E2E Suite"},
        })["structuredContent"]
        assert repo["environment_id"] == "env-a"

        script_source = (
            "import pytest\n\n"
            "@pytest.mark.case('E2E-001')\n"
            "def test_e2e_sale_order(e2e_case):\n"
            "    assert e2e_case.id == 'E2E-001'\n"
        )
        saved_script = mcp_call("test_repository_script_save", {
            "repository_id": repo["id"],
            "data": {
                "path": "tests/test_sale_e2e.py",
                "expected_revision": 0,
                "content": script_source,
                "cases": [{"case_id": "E2E-001", "revision": 1}],
            },
        })["structuredContent"]
        assert saved_script["executor"] == ODOO_E2E_PYTEST

        wf = mcp_call("test_workflow_create", {
            "repository_id": repo["id"],
            "data": {
                "name": "Sale E2E CI",
                "request_id": "wf-create-1",
                "targets": [{
                    "environment_id": "env-a",
                    "script_id": saved_script["script_id"],
                    "revision": saved_script["script_revision"],
                }],
                "webhook": {"url": "https://hooks.example.test/ci", "kind": "webhook"},
            },
        })["structuredContent"]

        # Case references shows active script & workflow; after updating case to r2 it flags stale=True
        refs_fresh = mcp_call("test_case_references_get", {"case_id": "E2E-001"})["structuredContent"]
        assert len(refs_fresh["scripts"]) == 1 and refs_fresh["scripts"][0]["stale"] is False
        assert len(refs_fresh["workflows"]) == 1 and refs_fresh["workflows"][0]["workflow_id"] == wf["id"]

        mcp_call("test_case_update", {
            "case_id": "E2E-001", "expected_revision": 1, "expected": "Order confirmed and invoiced",
        })
        refs_stale = web.get("/api/environments/env-a/test-cases/E2E-001/references").json()
        assert refs_stale["latest_revision"] == 2
        assert refs_stale["scripts"][0]["stale"] is True

        # Start batch via MCP omitting environment_id in target!
        batch_res = mcp_call("test_batch_start", {
            "targets": [{"script_id": saved_script["script_id"], "revision": saved_script["script_revision"]}],
            "request_id": "e2e-batch-1",
        })
        assert not batch_res.get("isError"), batch_res
        batch = batch_res["structuredContent"]
        run_id = batch["runs"][0]["id"]
        assert batch["runs"][0]["status"] == "test_queued"

        claim = batches.claim_odoo_e2e_pytest("local")
        assert claim.run_id == run_id
        with Session(store.engine) as db:
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
            assert slot is not None and slot.physical_database == "pg-odoo-a"
        for sequence in (1, 1, 2):
            batches.append_run_log(run_id, claim.attempt_id, sequence, f"step {sequence}")

        logs_http = web.get(f"/api/test-runs/{run_id}/logs").json()
        assert [c["sequence"] for c in logs_http["chunks"]] == [1, 2]
        assert logs_http["next_sequence"] == 2
        logs_mcp = mcp_call("test_run_logs_get", {"run_id": run_id, "after_sequence": 1})["structuredContent"]
        assert [c["sequence"] for c in logs_mcp["chunks"]] == [2]


def test_p1_webhook_retry_audit_and_p2_scheduler_and_retention(tmp_path, monkeypatch):
    store, cfg = _setup_store(tmp_path, monkeypatch)
    batches = Batches(store.engine)
    batches.register_odoo_check()

    with TestClient(create_app(store), base_url="https://testserver") as web:
        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        web.put("/api/admin/environments/env-a/testbot-grants/dev", headers=admin_csrf,
                json={"test_case_edit": True})

        dev_login = web.post("/api/session", json={"username": "dev", "password": "dev-password"})
        dev_csrf = {"X-CSRF-Token": dev_login.json()["csrf_token"]}
        repo = web.post("/api/test-repositories", headers=dev_csrf, json={
            "environment_id": "env-a", "slug": "sched-repo", "name": "Scheduled Repo",
        }).json()
        wf = web.post(f"/api/test-repositories/{repo['id']}/workflows", headers=dev_csrf, json={
            "name": "Nightly Check",
            "request_id": "wf-sched-1",
            "schedule_interval_seconds": 300,
            "targets": [{"environment_id": "env-a", "script_id": "odoo-readonly-check", "revision": "r1"}],
            "webhook": {"url": "https://hooks.example.test/nightly", "kind": "wecom"},
        }).json()

        # P1: Test webhook ping + retry audit
        attempts = {"count": 0}

        def flaky_sender(url, body, headers):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("transient timeout")
            return 200

        delivery = send_test_webhook(store.engine, "dev", wf["id"], sender=flaky_sender)
        assert delivery["status"] == "delivered" and delivery["attempts"] == 2 and delivery["http_status"] == 200

        deliveries = web.get(f"/api/test-workflows/{wf['id']}/webhook/deliveries").json()
        assert len(deliveries) == 1 and deliveries[0]["event"] == "workflow_test"

        # P2: Background scheduler triggers due workflow
        scheduler = TestbotScheduler(batches, poll_interval_seconds=10, retention_keep_days=1, retention_keep_min_batches=1)
        future_now = int(time()) + 600
        tick = scheduler.run_once(now=future_now)
        assert tick["dispatched"] is True
        runs = web.get(f"/api/test-workflows/{wf['id']}/runs").json()
        assert len(runs) == 1
        batch_id = runs[0]["id"]

        # Fail the scheduled batch and verify automatic webhook delivery audit records batch failure
        monkeypatch.setattr("dybot.testbot.notifications.default_webhook_sender", lambda u, b, h: 204)
        claim = batches.claim_odoo_check("sched-worker")
        assert claim is not None
        from dybot.testbot.batches import Completion
        batches.complete_odoo_check(claim, Completion(outcome="execution_error", diagnostic="odoo_rpc_failed"))
        with Session(store.engine) as db:
            rows = db.scalars(select(TestWebhookDelivery).where(TestWebhookDelivery.batch_id == batch_id)).all()
            assert len(rows) == 1 and rows[0].http_status == 204 and rows[0].event == "workflow_failed"

        # Add a live log chunk to the old run and backdate it so keep_min_batches=1 lets it be pruned
        with Session(store.engine) as db, db.begin():
            from dybot.runtime.store import Run
            db.get(Run, claim.run_id).created_at = int(time()) - 5 * 86400
            batches._append_run_log_in(db, claim.run_id, claim.attempt_id, 1, "old log line\n")
        # Trigger a second newer batch so keep_min_batches=1 keeps the newer batch and prunes the older one
        web.post(f"/api/test-workflows/{wf['id']}/runs", headers=dev_csrf, json={"request_id": "newer-batch"})
        pruned = prune_history(store.engine, keep_days=1, keep_min_batches=1, dry_run=False, now=int(time()))
        assert batch_id in pruned["deleted_batches"]
        with Session(store.engine) as db:
            assert db.scalar(select(TestRunLogChunk).where(TestRunLogChunk.run_id == claim.run_id)) is None
            assert db.scalar(select(TestWebhookDelivery).where(TestWebhookDelivery.batch_id == batch_id)) is None

    # Verify Alembic check & downgrade/upgrade round-trip
    command.check(cfg)
    command.downgrade(cfg, "0057_mcp_token_environment")
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_webhook_recovery_uses_latest_finished_batch_in_submission_order(tmp_path, monkeypatch):
    store, _ = _setup_store(tmp_path, monkeypatch)
    with Session(store.engine) as db, db.begin():
        db.add(RepositoryRecord(
            id="repo", environment_id="env-a", slug="nightly", name="Nightly", revision=1, active=True,
        ))
        db.add(WorkflowRecord(
            id="workflow", username="dev", repository_id="repo", request_id="workflow",
            name="Nightly", targets=[], created_at=100, webhook_url="https://hooks.example.test/nightly",
        ))
        for batch_id, submitted_at, result in (
            ("z-earlier-failure", 100_000, "failed"),
            ("a-delayed-pass", 100_100, "passed"),
            ("m-latest-failure", 100_200, "failed"),
            ("b-recovery", 100_300, None),
        ):
            db.add(Batch(
                id=batch_id, username="dev", request_id=batch_id, request_digest="digest", workflow_id="workflow",
            ))
            db.add(Run(
                id=batch_id, username="dev", environment_id="env-a", request_id=batch_id, created_at=100,
                status="finished" if result else "running", result={"result": result} if result else None,
            ))
            db.add(BatchRun(run_id=batch_id, batch_id=batch_id, script_id="script", revision="r1"))
            db.add(RunEvent(
                id=batch_id, run_id=batch_id, sequence=1, occurred_at_ms=submitted_at, kind="run_created", details={},
            ))

    deliveries = []

    def send(_url, body, _headers):
        deliveries.append(body)
        return 204

    assert notify_workflow_batch_if_needed(store.engine, "a-delayed-pass", sender=send) is None
    assert deliveries == []
    with Session(store.engine) as db, db.begin():
        run = db.get(Run, "b-recovery")
        run.status = "finished"
        run.result = {"result": "passed"}
    assert notify_workflow_batch_if_needed(store.engine, "b-recovery", sender=send)["event"] == "workflow_recovered"
    assert notify_workflow_batch_if_needed(store.engine, "b-recovery", sender=send) is None
    assert len(deliveries) == 1


def test_e2e_artifact_capture_sweeper_reconcile_ssrf_ratelimit_and_mcp_wf(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    from dybot.testbot.e2e_runner import execute_odoo_e2e_pytest
    from dybot.testbot.notifications import assert_safe_webhook_destination

    # 1. E2E capture_artifact + secret redaction on text artifacts
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")
    script = (
        b"import os, pytest\n"
        b"@pytest.mark.case('CASE-1')\n"
        b"def test_attach(capture_artifact):\n"
        b"    capture_artifact('diag.txt', 'token=' + os.environ['DYBOT_E2E_ENV_PASSWORD'])\n"
        b"    capture_artifact('snap.png', b'\\x89PNGfake')\n"
    )
    extra: dict[str, bytes] = {}
    env_obj = SimpleNamespace(
        id="env-a", url="https://odoo.example", database="db_a", login="reader",
        password_ciphertext=encrypt_environment_password("super-secret-value-999"),
    )
    receipt = execute_odoo_e2e_pytest(
        script, sha256(script).hexdigest(), env_obj, reference="E2E-REF", extra_artifacts=extra,
    )
    assert receipt["outcome"] == "passed"
    assert set(extra) == {"diag.txt", "snap.png"}
    assert b"super-secret-value-999" not in extra["diag.txt"]
    assert extra["diag.txt"] == b"token=" + b"*" * len("super-secret-value-999")
    assert extra["snap.png"] == b"\x89PNGfake"

    # 2. Webhook SSRF protection
    for blocked in (
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data",
        "https://localhost/hook",
        "https://10.1.2.3/hook",
    ):
        with pytest.raises(ValueError):
            assert_safe_webhook_destination(blocked)
    fake_public = lambda h, p: [(2, 1, 6, "", ("93.184.216.34", p))]
    assert_safe_webhook_destination("https://hooks.example.org/ci", resolver=fake_public)
    fake_private = lambda h, p: [(2, 1, 6, "", ("10.20.30.40", p))]
    with pytest.raises(ValueError):
        assert_safe_webhook_destination("https://wecom.internal.corp/hook", resolver=fake_private)
    monkeypatch.setenv("DYBOT_WEBHOOK_ALLOW_PRIVATE_HOSTS", ".internal.corp")
    assert_safe_webhook_destination("https://wecom.internal.corp/hook", resolver=fake_private)

    # 3. Expired write-slot sweeper + online admin reconciliation + health/ready + rate limiting + MCP workflow bound targets
    monkeypatch.setenv("DYBOT_LOGIN_RATE_LIMIT", "3")
    monkeypatch.setenv("DYBOT_WEBHOOK_TEST_RATE_LIMIT", "2")
    store, _ = _setup_store(tmp_path, monkeypatch)
    batches = Batches(store.engine)
    batches.register_database("env-a", "pg-odoo-a")
    batches.register_role("env-a", type("R", (), {}) if False else __import__("dybot.testbot.batches", fromlist=["RoleSettings"]).RoleSettings(
        role="salesperson", login="sales@example.com", password_ref="SALES_PW", company_id=1,
    ))

    with TestClient(create_app(store), base_url="https://testserver") as web:
        # /api/ready probe
        ready = web.get("/api/ready")
        assert ready.status_code == 200 and ready.json() == {"status": "ok", "database": "ok"}

        # Login rate limiter returns 429 on 4th attempt for same IP+username
        for _ in range(3):
            assert web.post("/api/session", json={"username": "victim", "password": "bad"}).status_code == 401
        throttled = web.post("/api/session", json={"username": "victim", "password": "bad"})
        assert throttled.status_code == 429 and int(throttled.headers["Retry-After"]) >= 1

        # Admin setup & dev MCP workflow create/update WITHOUT environment_id in targets
        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        web.put("/api/admin/environments/env-a/testbot-grants/dev", headers=admin_csrf,
                json={"test_case_edit": True})

        dev_login = web.post("/api/session", json={"username": "dev", "password": "dev-password"})
        dev_csrf = {"X-CSRF-Token": dev_login.json()["csrf_token"]}
        mcp_token = web.post("/api/environments/env-a/mcp-tokens", headers=dev_csrf).json()["token"]

        def mcp_call(name, arguments=None):
            return web.post("/mcp", headers={
                "Authorization": f"Bearer {mcp_token}",
                "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }).json()["result"]

        mcp_call("test_case_create", {
            "id": "REC-001", "module": "sale", "role": "salesperson", "steps": "Write test",
        })
        repo = mcp_call("test_repository_create", {"data": {"slug": "rec-repo", "name": "Rec Repo"}})["structuredContent"]
        saved_script = mcp_call("test_repository_script_save", {
            "repository_id": repo["id"],
            "data": {
                "path": "tests/test_rec.py",
                "expected_revision": 0,
                "content": "import pytest\n@pytest.mark.case('REC-001')\ndef test_r():\n    assert True\n",
                "cases": [{"case_id": "REC-001", "revision": 1}],
            },
        })["structuredContent"]

        # Create & update workflow omitting environment_id in targets!
        wf = mcp_call("test_workflow_create", {
            "repository_id": repo["id"],
            "data": {
                "name": "Bound WF",
                "request_id": "wf-bound-1",
                "targets": [{"script_id": saved_script["script_id"], "revision": saved_script["script_revision"]}],
                "webhook": {"url": "https://hooks.example.org/ci", "kind": "webhook"},
            },
        })["structuredContent"]
        wf_upd = mcp_call("test_workflow_update", {
            "workflow_id": wf["id"],
            "data": {
                "name": "Bound WF v2",
                "expected_revision": wf["revision"],
                "targets": [{"script_id": saved_script["script_id"], "revision": saved_script["script_revision"]}],
                "webhook": {"url": "https://hooks.example.org/ci", "kind": "webhook"},
            },
        })["structuredContent"]
        assert wf_upd["revision"] == 2 and wf_upd["targets"][0]["environment_id"] == "env-a"

        # Webhook test endpoint rate limiting (limit = 2)
        monkeypatch.setattr("dybot.testbot.notifications.default_webhook_sender", lambda u, b, h: 200)
        assert web.post(f"/api/test-workflows/{wf['id']}/webhook/test", headers=dev_csrf).status_code == 200
        assert web.post(f"/api/test-workflows/{wf['id']}/webhook/test", headers=dev_csrf).status_code == 200
        assert web.post(f"/api/test-workflows/{wf['id']}/webhook/test", headers=dev_csrf).status_code == 429

        # Claim E2E run, expire its WriteSlot, run scheduler sweeper -> marks reconciling!
        batch = mcp_call("test_batch_start", {
            "targets": [{"script_id": saved_script["script_id"], "revision": saved_script["script_revision"]}],
            "request_id": "rec-batch-1",
        })["structuredContent"]
        run_id = batch["runs"][0]["id"]
        claim = batches.claim_odoo_e2e_pytest("crashed-e2e")
        assert claim is not None and claim.run_id == run_id

        with Session(store.engine) as db, db.begin():
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == run_id))
            slot.expires_at = int(time()) - 10

        tick = TestbotScheduler(batches).run_once()
        assert tick["swept"]["reconciling_marked"] == 1

        # Admin lists reconciliations, checks /api/admin/testbot/health, and reconciles online!
        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        health = web.get("/api/admin/testbot/health").json()
        assert health["reconciling_runs"] == 1

        recs = web.get("/api/admin/environments/env-a/testbot-reconciliations").json()
        assert len(recs) == 1 and recs[0]["run_id"] == run_id and "token" not in recs[0]

        # Reconciling without cleanup_ok=True rejected with 409
        bad_rec = web.post(f"/api/admin/test-runs/{run_id}/reconcile", headers=admin_csrf, json={
            "outcome": "execution_error", "cleanup_ok": False, "diagnostic": "crashed",
        })
        assert bad_rec.status_code == 409

        ok_rec = web.post(f"/api/admin/test-runs/{run_id}/reconcile", headers=admin_csrf, json={
            "outcome": "execution_error", "cleanup_ok": True, "diagnostic": "operator_cleaned_up",
        })
        assert ok_rec.status_code == 200 and ok_rec.json()["status"] == "finished"
        assert web.get("/api/admin/environments/env-a/testbot-reconciliations").json() == []
        assert web.get("/api/admin/testbot/health").json()["reconciling_runs"] == 0

        # 4. Built-in runner forwards E2E capture_artifact + live log chunks, AND reconciling triggers workflow_reconciling webhook
        from dybot.runtime.runner import run_odoo_e2e_pytest_once
        artifact_script = (
            "import pytest\n"
            "@pytest.mark.case('REC-001')\n"
            "def test_builtin_runner_art(capture_artifact):\n"
            "    print('builtin-runner-live-log')\n"
            "    capture_artifact('builtin_shot.png', b'\\x89PNGbuiltin')\n"
            "    assert True\n"
        )
        saved_art = mcp_call("test_repository_script_save", {
            "repository_id": repo["id"],
            "data": {
                "path": "tests/test_rec.py",
                "expected_revision": 1,
                "content": artifact_script,
                "cases": [{"case_id": "REC-001", "revision": 1}],
            },
        })["structuredContent"]
        wf_art = mcp_call("test_workflow_update", {
            "workflow_id": wf["id"],
            "data": {
                "name": "Bound WF v3",
                "expected_revision": wf_upd["revision"],
                "targets": [{"script_id": saved_art["script_id"], "revision": saved_art["script_revision"]}],
                "webhook": {"url": "https://hooks.example.org/ci", "kind": "wecom"},
            },
        })["structuredContent"]

        # Dispatch workflow & run via built-in runner -> verify artifact + live logs
        dispatched = mcp_call("test_workflow_dispatch", {
            "workflow_id": wf_art["id"],
            "data": {"request_id": "builtin-art-1"},
        })["structuredContent"]
        art_run_id = dispatched["runs"][0]["id"]
        assert run_odoo_e2e_pytest_once(store, runner_id="builtin-1") is True
        art_names = {a["name"] for a in ArtifactService(store.engine).list("dev", art_run_id)}
        assert "builtin_shot.png" in art_names
        live_logs = batches.get_run_logs("dev", art_run_id)
        assert live_logs["chunks"] and any("passed" in c["content"] for c in live_logs["chunks"])

        # Dispatch workflow, expire its write slot, sweep -> verify workflow_reconciling webhook alert fires!
        sent_payloads = []
        monkeypatch.setattr(
            "dybot.testbot.notifications.default_webhook_sender",
            lambda u, b, h: (sent_payloads.append(b.decode("utf-8")), 200)[1],
        )
        rec_batch = mcp_call("test_workflow_dispatch", {
            "workflow_id": wf_art["id"],
            "data": {"request_id": "rec-alert-1"},
        })["structuredContent"]
        rec_run_id = rec_batch["runs"][0]["id"]
        rec_claim = batches.claim_odoo_e2e_pytest("crashed-wf-e2e")
        assert rec_claim is not None and rec_claim.run_id == rec_run_id
        with Session(store.engine) as db, db.begin():
            slot = db.scalar(select(WriteSlot).where(WriteSlot.run_id == rec_run_id))
            slot.expires_at = int(time()) - 10

        TestbotScheduler(batches).run_once()
        assert any("待人工对账" in body for body in sent_payloads)
        with Session(store.engine) as db:
            rec_delivery = db.scalar(
                select(TestWebhookDelivery).where(
                    TestWebhookDelivery.batch_id == rec_batch["id"],
                    TestWebhookDelivery.event == "workflow_reconciling",
                )
            )
            assert rec_delivery is not None and rec_delivery.status == "delivered"


def test_environment_default_repository_and_zero_repo_id_mcp(tmp_path, monkeypatch):
    store, _ = _setup_store(tmp_path, monkeypatch)
    store.add_user("editor", "editor-pass")
    store.add_user("viewer", "viewer-pass")
    store.add_environment("erp-uat", "ERP UAT", "https://odoo.example", "erp_uat", "reader", "ODOO_PW")
    store.grant_environment("editor", "erp-uat")
    store.grant_environment("viewer", "erp-uat")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("editor", "erp-uat")).test_case_edit = True
        db.get(EnvironmentGrant, ("viewer", "erp-uat")).test_case_edit = False

    app = create_app(store)
    with TestClient(app, base_url="https://testserver") as client:
        v_login = client.post("/api/session", json={"username": "viewer", "password": "viewer-pass"})
        assert v_login.status_code == 200
        viewer_token = client.post(
            "/api/environments/erp-uat/mcp-tokens",
            headers={"X-CSRF-Token": v_login.json()["csrf_token"]},
        ).json()["token"]

        e_login = client.post("/api/session", json={"username": "editor", "password": "editor-pass"})
        assert e_login.status_code == 200
        editor_token = client.post(
            "/api/environments/erp-uat/mcp-tokens",
            headers={"X-CSRF-Token": e_login.json()["csrf_token"]},
        ).json()["token"]

        def mcp_call(token, tool_name, arguments=None):
            res = client.post(
                "/mcp",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments or {}},
                },
            )
            assert res.status_code == 200, res.text
            return res.json()["result"]

        # 0. Even BEFORE any Web call or test_repository_create, bound MCP token auto-provisions default repo!
        listed_repos = mcp_call(editor_token, "test_repository_list")["structuredContent"]["result"]
        assert len(listed_repos) == 1
        assert listed_repos[0]["slug"] == "default"
        assert listed_repos[0]["environment_id"] == "erp-uat"

        # Web: GET /api/environments/erp-uat/test-repository resolves the exact same default repo
        default_repo = client.get("/api/environments/erp-uat/test-repository")
        assert default_repo.status_code == 200
        repo_body = default_repo.json()
        assert repo_body["id"] == listed_repos[0]["id"]
        assert repo_body["can_edit"] is True

        # 1. Editor uses bound MCP token with ZERO repository_id and ZERO environment_id
        fetched_repo = mcp_call(editor_token, "test_repository_get")["structuredContent"]
        assert fetched_repo["id"] == repo_body["id"]

        created_case = mcp_call(editor_token, "test_case_create", {
            "id": "AUTO-REPO-001", "module": "sale", "role": "salesperson", "steps": "Create order",
        })["structuredContent"]
        assert created_case["revision"] == 1

        saved_script = mcp_call(editor_token, "test_repository_script_save", {
            "data": {
                "path": "tests/test_auto_repo.py",
                "expected_revision": 0,
                "content": "import pytest\n@pytest.mark.case('AUTO-REPO-001')\ndef test_auto():\n    assert True\n",
                "cases": [{"case_id": "AUTO-REPO-001", "revision": 1}],
            },
        })["structuredContent"]
        assert saved_script["path"] == "tests/test_auto_repo.py"
        assert saved_script["revision"] == 1

        listed_scripts = mcp_call(editor_token, "test_repository_script_list")["structuredContent"]["result"]
        assert len(listed_scripts) == 1 and listed_scripts[0]["path"] == "tests/test_auto_repo.py"

        script_src = mcp_call(editor_token, "test_repository_script_get", {"path": "tests/test_auto_repo.py"})["structuredContent"]
        assert "test_auto" in script_src["content"]

        hist = mcp_call(editor_token, "test_repository_script_history", {"path": "tests/test_auto_repo.py"})["structuredContent"]
        assert hist["current_revision"] == 1

        wf = mcp_call(editor_token, "test_workflow_create", {
            "data": {
                "name": "Auto Repo WF",
                "request_id": "auto-wf-1",
                "targets": [{"script_id": saved_script["script_id"], "revision": saved_script["script_revision"]}],
            },
        })["structuredContent"]
        assert wf["name"] == "Auto Repo WF"

        wfs = mcp_call(editor_token, "test_workflow_list")["structuredContent"]["result"]
        assert len(wfs) == 1 and wfs[0]["id"] == wf["id"]

        archived = mcp_call(editor_token, "test_repository_script_archive", {
            "path": "tests/test_auto_repo.py",
            "data": {"expected_revision": 1},
        })["structuredContent"]
        assert archived["active"] is False

        restored = mcp_call(editor_token, "test_repository_script_restore", {
            "path": "tests/test_auto_repo.py",
            "data": {"expected_revision": 1, "revision": 1},
        })["structuredContent"]
        assert restored["active"] is True and restored["revision"] == 2

        # 2. Read-only viewer can list scripts in default repo, but cannot save
        viewer_scripts = mcp_call(viewer_token, "test_repository_script_list")["structuredContent"]["result"]
        assert len(viewer_scripts) == 1
        denied = mcp_call(viewer_token, "test_repository_script_save", {
            "data": {
                "path": "tests/test_denied.py",
                "expected_revision": 0,
                "content": "def test_x():\n    assert True\n",
                "cases": [],
            },
        })
        assert denied["isError"] is True

        # 3. Admin 1-click bootstrap inherits environment DB, default role, and member edit grants
        admin_login = client.post("/api/session", json={"username": "admin", "password": "admin-password"})
        assert admin_login.status_code == 200
        boot = client.post(
            "/api/admin/environments/erp-uat/testbot-bootstrap",
            headers={"X-CSRF-Token": admin_login.json()["csrf_token"]},
        )
        assert boot.status_code == 200
        boot_cfg = boot.json()
        assert boot_cfg["write_database"] is not None
        assert any(r["role"] == "default" for r in boot_cfg["roles"])
        assert all(m["test_case_edit"] is True for m in boot_cfg["members"])

        # Now test_case_create works with ONLY id + steps (defaulting module="general", role="default")
        minimal_case = mcp_call(editor_token, "test_case_create", {
            "id": "AUTO-MIN-001", "steps": "Zero-boilerplate case creation",
        })["structuredContent"]
        assert minimal_case["module"] == "general"
        assert minimal_case["role"] == "default"

        # 4. Direct encrypted role password & reuse-environment-password (no password_ref required!)
        csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        enc_role = client.put(
            "/api/admin/environments/erp-uat/testbot-roles/buyer",
            headers=csrf,
            json={"login": "buyer@example.com", "password": "buyer-odoo-secret", "company_id": 2},
        )
        assert enc_role.status_code == 200
        assert enc_role.json()["credential_mode"] == "encrypted"
        assert enc_role.json()["has_password"] is True
        assert "buyer-odoo-secret" not in enc_role.text

        env_pw_role = client.put(
            "/api/admin/environments/erp-uat/testbot-roles/warehouse",
            headers=csrf,
            json={"login": "wh@example.com", "use_environment_password": True},
        )
        assert env_pw_role.status_code == 200
        assert env_pw_role.json()["credential_mode"] == "environment"
        assert env_pw_role.json()["company_id"] is None
