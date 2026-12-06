from contextlib import contextmanager
from io import BytesIO

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
import pytest
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.tools.catalog import Catalog
from dybot.runtime.store import EnvironmentGrant, Store
from dybot.testbot.batches import (
    Batches, Completion, RepositoryScript, RoleSettings, Script, TestRepository as RepositoryModel,
)
from dybot.testbot.case_store import (
    PRE_PRIORITY_COLUMNS, PRE_PRIORITY_LEGACY_COLUMNS, CaseRevision, Cases, parse_cases,
)
from dybot.testbot.reports import Evidence


def test_workbook_import_keeps_pre_priority_headers_compatible():
    old_formats = (
        (PRE_PRIORITY_COLUMNS, ["OLD-001", 0, "dy_fin_acc", "Open period", "Create voucher", "Saved", "[]"]),
        (PRE_PRIORITY_LEGACY_COLUMNS, [
            "OLD-002", 0, "dy_fin_acc", "accountant", "Open period", "Create voucher", "Saved", "[]",
        ]),
    )
    for headers, row in old_formats:
        workbook = Workbook()
        workbook.active.append(headers)
        workbook.active.append(row)
        output = BytesIO()
        workbook.save(output)

        number, case = parse_cases(output.getvalue())[0]
        assert number == 2
        assert case.priority is None
        assert case.id == row[0]
        assert case.role == ("accountant" if len(headers) == len(PRE_PRIORITY_LEGACY_COLUMNS) else None)


def test_deleting_case_archives_only_scripts_bound_exclusively_to_it(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'case-script-cascade.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "db-a", "reader", "PASSWORD")
    store.grant_environment("editor", "a")
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
        db.add_all([
            CaseRevision(environment_id="a", case_id=case_id, revision=1, username="editor",
                         content={"assertions": [{"id": "passed", "expected": True}]})
            for case_id in ("ONLY", "SHARED")
        ])
        db.add(RepositoryModel(id="repo", environment_id="a", slug="suite", name="Suite",
                               revision=1, active=True))
        for script_id, case_ids in (("repo-only", ["ONLY"]), ("repo-shared", ["ONLY", "SHARED"])):
            db.add(RepositoryScript(id=script_id, repository_id="repo", path=f"tests/{script_id}.py",
                                    current_revision=1, active=True))
            db.add(Script(
                id=script_id, revision="r1", digest="a" * 64, environment_id="a",
                content="def test_case(): pass\n", cases=[
                    {"id": case_id, "revision": 1, "assertions": [{"id": "passed", "expected": True}]}
                    for case_id in case_ids
                ],
            ))

    deleted = Cases(store.engine).delete("editor", "a", "ONLY", expected_revision=1)
    assert deleted["revision"] == 2 and deleted["deleted"] is True
    with Session(store.engine) as db:
        assert db.get(RepositoryScript, "repo-only").active is False
        assert db.get(RepositoryScript, "repo-shared").active is True
        assert db.get(Script, ("repo-only", "r1")) is not None


def test_workbook_import_versions_cases_and_rolls_back_conflicts(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'cases.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    for environment in ("a", "b"):
        store.add_environment(environment, environment, "https://odoo.example", environment, "reader", "PASSWORD")
    store.grant_environment("editor", "a")
    Catalog(store.engine).bind("check-b", "environment-check", "b")
    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "editor", "password": "test-password"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        template = web.get("/api/test-cases/template").content
        path = "/api/environments/a/test-cases"

        def upload(*rows):
            workbook = load_workbook(BytesIO(template))
            for row in rows:
                workbook.active.append(row)
            output = BytesIO()
            workbook.save(output)
            return web.post(path + "/import", content=output.getvalue(), headers=headers)

        row = ["quote", 0, "sale", "salesperson", "", "Confirm quotation", "Subtotal 200",
               '[{"id":"subtotal","expected":200},{"id":"state","expected":"sale"},'
               '{"id":"reference","expected":"test-order-42"}]']
        assert upload(row).status_code == 403
        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True

        bad = upload([*row[:-1], "not JSON"])
        assert (bad.status_code, bad.json()["row"], bad.json()["field"]) == (422, 2, "assertions")
        assert upload(row, ["empty", 0, "sale", "salesperson", "", "Draft"]).status_code == 201
        rows = {item["id"]: item for item in web.get(path).json()}
        assert rows["empty"]["status"] == "needs_expectations"
        assert rows["quote"]["revision"] == 1
        priority_row = ["priority-case", 0, "dy_fin_acc", "Open period", "Create a voucher", "Balanced draft", "[]", "P1"]
        assert upload(priority_row).status_code == 201
        assert next(item for item in web.get(path).json() if item["id"] == "priority-case")["priority"] == "P1"
        invalid_priority = ["invalid-priority", 0, "dy_fin_acc", "Open period", "Create a voucher", "Balanced draft", "[]", "P3"]
        invalid_response = upload(invalid_priority)
        assert (invalid_response.status_code, invalid_response.json()["field"]) == (422, "priority")

        conflict = upload(["aaa", *row[1:]], row)
        assert (conflict.status_code, conflict.json()["row"], conflict.json()["field"]) == (409, 3, "expected_revision")
        assert [item["id"] for item in web.get(path).json()] == ["empty", "priority-case", "quote"]
        updated = upload([row[0], 1, *row[2:-1], row[-1].replace("200", "201")])
        assert updated.status_code == 201
        assert updated.json()[0]["revision"] == 2
        assert web.get("/api/environments/b/test-cases").status_code == 404
        assert web.get("/api/environments/b/test-roles").status_code == 404

        token, _ = store.issue("editor", "mcp")
        response = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "test_case_get", "arguments": {
                "environment_id": "a", "case_id": "quote", "revision": 1,
            }},
        })
        original = response.json()["result"]["structuredContent"]
        assert original["assertions"] == [
            {"id": "subtotal", "expected": 200},
            {"id": "state", "expected": "sale"},
            {"id": "reference", "expected": "test-order-42"},
        ]

        def call(name, arguments, path="/mcp"):
            return web.post(path, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }).json()["result"]

        submission = {"environment_id": "a", "script_id": "sale", "revision": "r1", "sha256": "a" * 64,
                      "cases": [{"case_id": "quote", "revision": 1}]}
        first = call("test_script_submit", {"data": submission})["structuredContent"]
        assert first["cases"][0]["assertions"] == original["assertions"]
        assert call("test_script_submit", {"data": submission})["structuredContent"] == first
        new_case = [{"case_id": "quote", "revision": 2}]
        assert call("test_script_submit", {"data": {**submission, "cases": new_case}})["isError"]
        assert call("test_script_submit", {"data": {
            **submission, "revision": "missing-expectations", "cases": [{"case_id": "empty", "revision": 1}],
        }})["isError"]
        second = call("test_script_submit", {"data": {
            **submission, "revision": "r2", "cases": new_case,
        }})["structuredContent"]
        assert second["sha256"] == first["sha256"]
        assert second["cases"][0]["assertions"][0]["expected"] == 201

        context_args = {"environment_id": "a", "case_id": "quote", "revision": 1}
        context = call("test_context_get", context_args)["structuredContent"]
        assert context["case"] == original
        assert "role" not in context
        assert context["environment"] == {"id": "a", "name": "a", "write_database_registered": False}
        assert context["scripts"] == [{"script_id": "sale", "revision": "r1", "sha256": "a" * 64,
                                       "active": True}]
        assert call("test_context_get", {**context_args, "environment_id": "b"})["isError"]

        store.grant_environment("editor", "b")
        batches = Batches(store.engine)
        batches.register_database("a", "physical-a")
        batches.register_role("a", RoleSettings(
            role="salesperson", login="private-login", password_ref="PRIVATE_PASSWORD", company_id=4,
        ))
        assert web.get("/api/environments/a/test-roles").json() == [{"role": "salesperson", "company_id": 4}]
        context = call("test_context_get", {**context_args, "revision": 2})["structuredContent"]
        assert "role" not in context
        assert context["environment"]["write_database_registered"] is True
        assert context["scripts"] == [{"script_id": "sale", "revision": "r2", "sha256": "a" * 64,
                                       "active": True}]
        assert call("test_context_get", context_args, "/mcp?binding_id=check-b")["isError"]

        targets = [{"environment_id": "a", "script_id": "sale", "revision": revision} for revision in ("r1", "r2")]
        assert web.post("/api/test-batches", headers=headers, json={
            "targets": [targets[0], {**targets[1], "environment_id": "b"}], "request_id": "test-batch",
        }).status_code == 404
        batch = web.post("/api/test-batches", headers=headers, json={
            "targets": targets, "request_id": "test-batch",
        }).json()

        evidence = (
            Evidence(case_id="quote", assertion_id="subtotal", actual=200.0,
                     source="verified_rpc", reference="sale.order:42"),
            Evidence(case_id="quote", assertion_id="state", actual="sale",
                     source="verified_rpc", reference="sale.order:42"),
            Evidence(case_id="quote", assertion_id="reference", actual="test-order-42",
                     source="verified_rpc", reference="sale.order:42"),
        )
        completion = Completion(outcome="completed", cleanup_ok=True, evidence=evidence)
        results = [
            batches.complete(run["id"], completion)["result"]
            for run in batch["runs"]
        ]
        assert [item["result"] for item in results] == ["passed", "business_failure"]
        assert [item["cases"][0]["revision"] for item in results] == [1, 2]
        assert results[0]["cases"][0]["assertions"][0]["evidence"]["reference"] == "sale.order:42"
        assert [item["status"] for item in results[1]["cases"][0]["assertions"]] == ["failed", "passed", "passed"]

        # Structured MCP test_case_save & Web JSON endpoint
        saved_po = call("test_case_save", {
            "environment_id": "a",
            "items": [
                {
                    "id": "PO-001",
                    "expected_revision": 0,
                    "module": "purchase",
                    "role": "buyer",
                    "preconditions": "Supplier exists",
                    "steps": "Create RFQ and confirm purchase order",
                    "expected": "Order reaches purchase state",
                },
                {
                    "id": "PO-DRAFT",
                    "expected_revision": 0,
                    "module": "purchase",
                    "role": "buyer",
                    "steps": "Draft outline",
                    "assertions": [],
                },
            ],
        })["structuredContent"]["result"]
        assert [(item["id"], item["revision"], item["status"]) for item in saved_po] == [
            ("PO-001", 1, "ready"),
            ("PO-DRAFT", 1, "needs_expectations"),
        ]
        assert saved_po[0]["assertions"] == [{"id": "e2e_passed", "expected": True}]
        assert call("test_case_save", {
            "environment_id": "a",
            "items": [{
                "id": "PO-001", "expected_revision": 0, "module": "purchase",
                "role": "buyer", "steps": "Stale revision",
            }],
        })["isError"]
        assert call("test_case_save", {
            "environment_id": "a",
            "items": [{
                "id": "PO-001", "expected_revision": 1, "module": "purchase",
                "role": "buyer", "steps": "Updated via MCP",
            }],
        }, "/mcp?binding_id=check-b")["isError"]
        web_saved = web.post(path, headers=headers, json={
            "cases": [{
                "id": "PO-001",
                "expected_revision": 1,
                "module": "purchase",
                "role": "buyer",
                "steps": "Create RFQ, approve, and check picking",
                "expected": "Purchase order confirmed",
            }],
        })
        assert web_saved.status_code == 201
        assert web_saved.json()[0]["revision"] == 2
        web_deleted = web.request("DELETE", path + "/PO-DRAFT", headers=headers, json={"expected_revision": 1})
        assert (web_deleted.status_code, web_deleted.json()["revision"], web_deleted.json()["deleted"]) == (200, 2, True)
        assert "PO-DRAFT" not in {item["id"] for item in web.get(path).json()}
        assert call("test_case_get", {
            "environment_id": "a", "case_id": "PO-DRAFT", "revision": 1,
        })["structuredContent"]["status"] == "needs_expectations"

        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = False
        assert call("test_case_save", {
            "environment_id": "a",
            "items": [{
                "id": "PO-001", "expected_revision": 2, "module": "purchase",
                "role": "buyer", "steps": "Unauthorized edit",
            }],
        })["isError"]
        assert call("test_case_delete", {
            "environment_id": "a", "case_id": "PO-001", "expected_revision": 1,
        })["isError"]
        assert call("test_script_submit", {"data": submission})["isError"]

        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
        assert call("test_case_delete", {
            "environment_id": "a", "case_id": "PO-001", "expected_revision": 1,
        })["isError"]
        assert call("test_case_delete", {
            "environment_id": "a", "case_id": "PO-001", "expected_revision": 2,
        }, "/mcp?binding_id=check-b")["isError"]
        deleted_po = call("test_case_delete", {
            "environment_id": "a", "case_id": "PO-001", "expected_revision": 2,
        })["structuredContent"]
        assert (deleted_po["revision"], deleted_po["deleted"]) == (3, True)
        assert "PO-001" not in {item["id"] for item in call("test_case_list", {
            "environment_id": "a",
        })["structuredContent"]["result"]}
        historical = call("test_case_get", {
            "environment_id": "a", "case_id": "PO-001", "revision": 2,
        })["structuredContent"]
        assert historical["steps"] == "Create RFQ, approve, and check picking"


def test_mcp_and_http_testcase_full_crud_with_bound_token(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'mcp_crud.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    for environment in ("a", "b"):
        store.add_environment(environment, f"Env {environment}", "https://odoo.example", environment, "reader", "PASSWORD")
        store.grant_environment("editor", environment)
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
        db.get(EnvironmentGrant, ("editor", "b")).test_case_edit = True

    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "editor", "password": "test-password"})
        csrf = {"X-CSRF-Token": login.json()["csrf_token"]}
        bound_token_a = web.post("/api/environments/a/mcp-tokens", headers=csrf).json()["token"]
        generic_token, _ = store.issue("editor", "mcp")

        def rpc(token, method, params=None, path="/mcp"):
            return web.post(path, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
            }).json()["result"]

        def call(token, name, arguments=None, path="/mcp"):
            return rpc(token, "tools/call", {"name": name, "arguments": arguments or {}}, path=path)

        # Verify MCP tool discovery & clean CaseInput schema (no leaked revision field)
        tools = {tool["name"]: tool for tool in rpc(bound_token_a, "tools/list")["tools"]}
        expected_tools = {
            "test_case_list", "test_case_get", "test_case_history",
            "test_case_create", "test_case_update", "test_case_save",
            "test_case_delete", "test_case_restore", "test_context_get",
        }
        assert expected_tools <= set(tools)
        case_input_props = tools["test_case_save"]["inputSchema"]["$defs"]["CaseInput"]["properties"]
        assert "revision" not in case_input_props
        assert "expected_revision" in case_input_props
        assert "priority" in case_input_props
        assert "priority" in tools["test_case_create"]["inputSchema"]["properties"]
        assert "priority" in tools["test_case_update"]["inputSchema"]["properties"]

        # Unbound token without environment_id fails cleanly
        assert call(generic_token, "test_case_list", {})["isError"]

        # Create via environment-bound token WITHOUT passing environment_id
        created = call(bound_token_a, "test_case_create", {
            "id": "SO-001",
            "module": "sale",
            "priority": "P0",
            "role": "salesperson",
            "preconditions": "Customer exists",
            "steps": "Create quotation and confirm",
            "expected": "Order state becomes sale",
        })["structuredContent"]
        assert (created["id"], created["environment_id"], created["revision"], created["status"]) == (
            "SO-001", "a", 1, "ready",
        )
        assert created["assertions"] == [{"id": "e2e_passed", "expected": True}]
        assert created["priority"] == "P0"

        draft = call(bound_token_a, "test_case_create", {
            "id": "INV-001",
            "module": "account",
            "role": "accountant",
            "steps": "Post vendor bill",
            "assertions": [],
        })["structuredContent"]
        assert (draft["id"], draft["revision"], draft["status"]) == ("INV-001", 1, "needs_expectations")

        # Duplicate create fails with conflict
        assert call(bound_token_a, "test_case_create", {
            "id": "SO-001", "module": "sale", "role": "salesperson", "steps": "Duplicate",
        })["isError"]

        # List with filters (no environment_id needed)
        assert [c["id"] for c in call(bound_token_a, "test_case_list", {})["structuredContent"]["result"]] == [
            "INV-001", "SO-001",
        ]
        assert [c["id"] for c in call(bound_token_a, "test_case_list", {"module": "sale"})["structuredContent"]["result"]] == [
            "SO-001",
        ]
        assert [c["id"] for c in call(bound_token_a, "test_case_list", {"status": "needs_expectations"})["structuredContent"]["result"]] == [
            "INV-001",
        ]
        assert [c["id"] for c in call(bound_token_a, "test_case_list", {"query": "vendor bill"})["structuredContent"]["result"]] == [
            "INV-001",
        ]

        # Partial update via MCP (preserves module/role/preconditions/assertions)
        updated = call(bound_token_a, "test_case_update", {
            "case_id": "SO-001",
            "expected_revision": 1,
            "steps": "Create quotation, apply discount, confirm",
            "assertions": [
                {"id": "state", "expected": "sale"},
                {"id": "amount_total", "expected": 180},
            ],
        })["structuredContent"]
        assert (updated["revision"], updated["module"], updated["role"], updated["preconditions"]) == (
            2, "sale", "salesperson", "Customer exists",
        )
        assert updated["steps"] == "Create quotation, apply discount, confirm"
        assert len(updated["assertions"]) == 2

        # Empty patch update is rejected (prevents no-op revision churn)
        assert call(bound_token_a, "test_case_update", {
            "case_id": "SO-001", "expected_revision": 2,
        })["isError"]

        # Environment-bound token also omits environment_id on runner/script listing
        assert not call(bound_token_a, "test_runner_list", {})["isError"]
        assert not call(bound_token_a, "test_script_list", {})["isError"]
        assert call(bound_token_a, "test_script_list", {"environment_id": "b"})["isError"]

        # Stale expected_revision fails
        assert call(bound_token_a, "test_case_update", {
            "case_id": "SO-001", "expected_revision": 1, "steps": "Stale",
        })["isError"]

        # Get latest revision & context without specifying revision or environment_id
        latest = call(bound_token_a, "test_case_get", {"case_id": "SO-001"})["structuredContent"]
        assert latest["revision"] == 2
        ctx = call(bound_token_a, "test_context_get", {"case_id": "SO-001"})["structuredContent"]
        assert ctx["case"]["revision"] == 2
        assert ctx["environment"]["id"] == "a"

        # Cross-environment isolation: token bound to 'a' cannot access 'b'
        assert call(bound_token_a, "test_case_list", {"environment_id": "b"})["isError"]
        assert call(bound_token_a, "test_case_create", {
            "environment_id": "b", "id": "X-1", "module": "sale", "role": "buyer", "steps": "Nope",
        })["isError"]

        # Delete via MCP
        deleted = call(bound_token_a, "test_case_delete", {
            "case_id": "SO-001", "expected_revision": 2,
        })["structuredContent"]
        assert (deleted["revision"], deleted["deleted"], deleted["status"]) == (3, True, "deleted")

        # Deleted case hidden from default list/get/context, visible with include_deleted & history
        assert "SO-001" not in {c["id"] for c in call(bound_token_a, "test_case_list", {})["structuredContent"]["result"]}
        assert any(
            c["id"] == "SO-001" and c["deleted"]
            for c in call(bound_token_a, "test_case_list", {"include_deleted": True})["structuredContent"]["result"]
        )
        assert call(bound_token_a, "test_case_get", {"case_id": "SO-001"})["isError"]
        assert call(bound_token_a, "test_context_get", {"case_id": "SO-001"})["isError"]
        assert call(bound_token_a, "test_context_get", {"case_id": "SO-001", "revision": 3})["isError"]
        tombstone = call(bound_token_a, "test_case_get", {
            "case_id": "SO-001", "include_deleted": True,
        })["structuredContent"]
        assert (tombstone["revision"], tombstone["deleted"]) == (3, True)

        # Updating a deleted case is rejected
        assert call(bound_token_a, "test_case_update", {
            "case_id": "SO-001", "expected_revision": 3, "steps": "Should fail",
        })["isError"]

        # History pagination newest-first
        page1 = call(bound_token_a, "test_case_history", {"case_id": "SO-001", "limit": 2})["structuredContent"]
        assert [r["revision"] for r in page1["revisions"]] == [3, 2]
        assert page1["next_before"] == 2
        page2 = call(bound_token_a, "test_case_history", {
            "case_id": "SO-001", "before": page1["next_before"], "limit": 2,
        })["structuredContent"]
        assert [r["revision"] for r in page2["revisions"]] == [1]
        assert page2["next_before"] is None

        # Cannot restore a tombstone revision
        assert call(bound_token_a, "test_case_restore", {
            "case_id": "SO-001", "source_revision": 3, "expected_revision": 3,
        })["isError"]

        # Restore revision 2 as active revision 4
        restored = call(bound_token_a, "test_case_restore", {
            "case_id": "SO-001", "source_revision": 2, "expected_revision": 3,
        })["structuredContent"]
        assert (restored["revision"], restored["status"], restored["steps"]) == (
            4, "ready", "Create quotation, apply discount, confirm",
        )
        assert call(bound_token_a, "test_case_get", {"case_id": "SO-001"})["structuredContent"]["revision"] == 4

        # Permission enforcement: read-only user can list/get/history, cannot mutate
        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = False
        assert not call(bound_token_a, "test_case_list", {})["isError"]
        assert not call(bound_token_a, "test_case_get", {"case_id": "SO-001"})["isError"]
        assert not call(bound_token_a, "test_case_history", {"case_id": "SO-001"})["isError"]
        assert call(bound_token_a, "test_case_create", {
            "id": "NO-1", "module": "sale", "role": "salesperson", "steps": "Blocked",
        })["isError"]
        assert call(bound_token_a, "test_case_update", {
            "case_id": "SO-001", "expected_revision": 4, "steps": "Blocked",
        })["isError"]
        assert call(bound_token_a, "test_case_restore", {
            "case_id": "SO-001", "source_revision": 1, "expected_revision": 4,
        })["isError"]

        # HTTP parity: filter list, get latest, history, PATCH partial update, POST restore
        with Session(store.engine) as db, db.begin():
            db.get(EnvironmentGrant, ("editor", "a")).test_case_edit = True
        assert [c["id"] for c in web.get("/api/environments/a/test-cases?module=sale").json()] == ["SO-001"]
        assert web.get("/api/environments/a/test-cases/SO-001").json()["revision"] == 4
        assert len(web.get("/api/environments/a/test-cases/SO-001/history").json()["revisions"]) == 4
        patched = web.patch("/api/environments/a/test-cases/SO-001", headers=csrf, json={
            "expected_revision": 4, "expected": "Order confirmed and invoiced",
        })
        assert patched.status_code == 200
        assert (patched.json()["revision"], patched.json()["expected"]) == (5, "Order confirmed and invoiced")
        rolled_back = web.post("/api/environments/a/test-cases/SO-001/restore", headers=csrf, json={
            "source_revision": 1, "expected_revision": 5,
        })
        assert rolled_back.status_code == 201
        assert (rolled_back.json()["revision"], rolled_back.json()["steps"]) == (6, "Create quotation and confirm")

        # Excel export -> edit -> re-import round-trip (including literal '=' string safety)
        exported = web.get("/api/environments/a/test-cases/export?module=sale")
        assert exported.status_code == 200
        assert "attachment; filename=\"testbot-cases-a.xlsx\"" == exported.headers["content-disposition"]
        book = load_workbook(BytesIO(exported.content))
        rows = list(book.active.iter_rows(values_only=True))
        assert rows[0] == (
            "case_id", "expected_revision", "module", "preconditions", "steps", "expected", "assertions", "priority",
        )
        assert len(rows) == 2
        assert rows[1][0] == "SO-001" and rows[1][1] == 6
        book.active["E2"] = "Updated from exported workbook"
        buf = BytesIO()
        book.save(buf)
        reimported = web.post("/api/environments/a/test-cases/import", content=buf.getvalue(), headers=csrf)
        assert reimported.status_code == 201
        assert (reimported.json()[0]["id"], reimported.json()[0]["revision"], reimported.json()[0]["steps"]) == (
            "SO-001", 7, "Updated from exported workbook",
        )
        assert web.get("/api/environments/nonexistent/test-cases/export").status_code == 404
