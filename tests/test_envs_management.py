from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.runtime.store import (
    Environment,
    EnvironmentGrant,
    Store,
    decrypt_environment_password,
    encrypt_environment_password,
)
from dybot.envs_management import service as environment_service
from dybot.testbot.batches import (
    Batches, EnvironmentDatabase, EnvironmentRole, ODOO_CHECK, ODOO_CHECK_REVISION,
    RepositoryScript, Target, TestRepository as TestRepositoryModel,
)


@pytest.fixture(autouse=True)
def environment_encryption_key(monkeypatch):
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")


def test_cli_creates_environment_with_encrypted_password(tmp_path, monkeypatch):
    from argparse import ArgumentParser

    from dybot.admin.access import execute, register_commands

    url = f"sqlite:///{tmp_path / 'cli-environment.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    parser = ArgumentParser()
    register_commands(parser.add_subparsers(dest="command"))
    args = parser.parse_args([
        "add-environment", "uat", "UAT", "https://odoo.example", "uat", "reader",
    ])
    monkeypatch.setattr("dybot.admin.access.getpass", lambda prompt: "reader-secret")

    assert execute(args, store, parser)

    with Session(store.engine) as db:
        environment = db.get(Environment, "uat")
        assert environment.password_ref == ""
        assert decrypt_environment_password(environment.password_ciphertext) == "reader-secret"
        assert db.get(EnvironmentRole, ("uat", "default")).password_ref == "DYBOT_E2E_ENV_PASSWORD"
        assert db.get(EnvironmentDatabase, "uat").physical_database == "uat"


def test_environment_admin_can_manage_environment_lifecycle(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'environments.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("admin", "admin-password")
    store.add_user("reader", "reader-password")
    store.add_environment("hrp-a", "HRP A", "https://hrp-a.example", "hrp_a", "reader", "HRP_A_PASSWORD")
    with Session(store.engine) as db, db.begin():
        db.get(Environment, "hrp-a").password_ciphertext = encrypt_environment_password("reader-secret")
    store.grant_environment("reader", "hrp-a")
    store.set_environment_admin("admin", True)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        reader_login = web.post("/api/session", json={"username": "reader", "password": "reader-password"})
        reader_csrf = {"X-CSRF-Token": reader_login.json()["csrf_token"]}
        assert web.get("/api/admin/environments").status_code == 403

        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        listed = web.get("/api/admin/environments")
        assert listed.status_code == 200
        assert listed.json()[0] == {
            "id": "hrp-a", "name": "HRP A", "url": "https://hrp-a.example",
            "database": "hrp_a", "login": "reader", "password_configured": True, "active": True,
        }
        created = web.post("/api/admin/environments", headers=admin_csrf, json={
            "id": "hrp-b", "name": "HRP B", "url": "https://hrp-b.example",
            "database": "hrp_b", "login": "reader", "password": "correct horse battery staple",
        })
        assert created.status_code == 201
        with Session(store.engine) as db:
            assert db.get(EnvironmentDatabase, "hrp-b").physical_database == "hrp_b"
            default_role = db.get(EnvironmentRole, ("hrp-b", "default"))
            assert default_role.login == "reader"
            assert default_role.password_ref == "DYBOT_E2E_ENV_PASSWORD"
            assert default_role.company_id is None
        assert web.post("/api/admin/environments", json=created.json()).status_code == 403

        run = store.start_check("reader", "hrp-a", "before-disable")
        with Session(store.engine) as db:
            assert db.get(EnvironmentGrant, ("reader", "hrp-a")) is not None
        updated = web.put("/api/admin/environments/hrp-a", headers=admin_csrf, json={
            "name": "HRP A renamed", "url": "https://hrp-a.example/erp", "database": "hrp_a",
            "login": "reader", "active": False,
        })
        assert updated.status_code == 200
        assert updated.json()["active"] is False
        assert updated.json()["id"] == "hrp-a"

        reader_login = web.post("/api/session", json={"username": "reader", "password": "reader-password"})
        reader_csrf = {"X-CSRF-Token": reader_login.json()["csrf_token"]}
        assert web.get("/api/environments").json() == []
        assert web.post("/api/environments/hrp-a/check", headers=reader_csrf,
                        json={"request_id": "after-disable"}).status_code == 404
        assert store.claim_check()[2:] == (None, "environment_disabled")
        batches = Batches(store.engine)
        batches.register_odoo_check()
        assert batches.start("reader", [Target(
            environment_id="hrp-a", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION,
        )], "after-disable") is None
        assert web.get(f"/api/runs/{run['id']}").status_code == 200
        with Session(store.engine) as db:
            assert db.get(EnvironmentGrant, ("reader", "hrp-a")) is not None
        assert web.get("/api/admin/environments").status_code == 403

        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}
        assert web.put("/api/admin/environments/hrp-a", headers=admin_csrf, json={
            "name": "HRP A renamed", "url": "https://hrp-a.example/erp", "database": "hrp_a",
            "login": "reader", "active": True,
        }).status_code == 200
        web.post("/api/session", json={"username": "reader", "password": "reader-password"})
        assert web.get("/api/environments").json() == [{"id": "hrp-a", "name": "HRP A renamed"}]


def test_environment_password_is_encrypted_and_used_by_connection_probe(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'environment-password.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("admin", "admin-password")
    store.set_environment_admin("admin", True)
    def check_password(env):
        assert env.password == "runner-secret"
        return {"uid": 7}

    monkeypatch.setattr(environment_service, "check_odoo", check_password)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        payload = {
            "id": "secured", "name": "Secured", "url": "https://hrp.example",
            "database": "hrp", "login": "runner", "password": "runner-secret",
        }
        probe = web.post("/api/admin/environments/probe", headers=headers, json={
            key: payload[key] for key in ("url", "database", "login", "password")
        })
        assert probe.status_code == 200 and probe.json()["ok"] is True
        created = web.post("/api/admin/environments", headers=headers, json=payload)
        assert created.status_code == 201
        with Session(store.engine) as db:
            row = db.get(Environment, "secured")
            assert row.password_ciphertext != "runner-secret"
            assert decrypt_environment_password(row.password_ciphertext) == "runner-secret"
        saved_probe = web.post("/api/admin/environments/secured/probe", headers=headers)
        assert saved_probe.status_code == 200 and saved_probe.json()["ok"] is True


def test_environment_changes_revoke_only_affected_mcp_codes(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'environment-codes.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("admin", "admin-password")
    store.set_environment_admin("admin", True)
    for name in ("a", "b"):
        store.add_environment(name, name.upper(), "https://hrp.example", name, "reader", "HRP_PASSWORD")
        store.grant_environment("admin", name)

    with TestClient(create_app(store), base_url="https://testserver") as web:
        login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}

        def issue(environment):
            response = web.post(f"/api/environments/{environment}/mcp-tokens", headers=headers)
            assert response.status_code == 201
            return response.json()["token"]

        def update_a(**changes):
            path = "/api/admin/environments/a"
            data = next(row for row in web.get("/api/admin/environments").json() if row["id"] == "a")
            del data["id"]
            del data["password_configured"]
            assert web.put(path, json={**data, **changes}, headers=headers).status_code == 200

        def call(token):
            return web.post("/mcp", headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                     "params": {"name": "environment_list", "arguments": {}}})

        token_a, token_b = issue("a"), issue("b")
        update_a(name="HRP A")
        assert call(token_a).status_code == 200
        update_a(active=False)
        assert call(token_a).status_code == 401
        update_a(active=True)
        assert call(token_a).status_code == 401
        assert web.get("/api/environments/a/mcp-tokens").json() == []
        for change in ({"url": "https://new-hrp.example"}, {"database": "other_db"}):
            token_a = issue("a")
            assert call(token_a).status_code == 200
            update_a(**change)
            assert call(token_a).status_code == 401
        assert call(issue("a")).status_code == 200
        assert call(token_b).json()["result"]["structuredContent"]["result"] == [{"id": "b", "name": "B"}]


def test_environment_admin_can_delete_environment_with_safety_checks(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'delete-env.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("admin", "admin-password")
    store.add_user("reader", "reader-password")
    store.set_environment_admin("admin", True)
    store.add_environment("env-clean", "Clean Env", "https://clean.example", "clean_db", "reader", "CLEAN_PWD")
    store.add_environment("env-busy", "Busy Env", "https://busy.example", "busy_db", "reader", "BUSY_PWD")
    with Session(store.engine) as db, db.begin():
        db.get(Environment, "env-clean").password_ciphertext = encrypt_environment_password("clean-secret")
        db.get(Environment, "env-busy").password_ciphertext = encrypt_environment_password("busy-secret")
    store.grant_environment("admin", "env-clean")
    store.grant_environment("reader", "env-clean")
    store.grant_environment("admin", "env-busy")

    with TestClient(create_app(store), base_url="https://testserver") as web:
        # Non-admin cannot delete
        reader_login = web.post("/api/session", json={"username": "reader", "password": "reader-password"})
        reader_csrf = {"X-CSRF-Token": reader_login.json()["csrf_token"]}
        assert web.delete("/api/admin/environments/env-clean", headers=reader_csrf).status_code == 403

        admin_login = web.post("/api/session", json={"username": "admin", "password": "admin-password"})
        admin_csrf = {"X-CSRF-Token": admin_login.json()["csrf_token"]}

        # Missing CSRF is rejected
        assert web.delete("/api/admin/environments/env-clean").status_code == 403
        # Non-existent environment returns 404
        assert web.delete("/api/admin/environments/missing", headers=admin_csrf).status_code == 404

        # Issue MCP token and attach physical database & role to clean env
        assert web.post("/api/environments/env-clean/mcp-tokens", headers=admin_csrf).status_code == 201
        assert web.put(
            "/api/admin/environments/env-clean/testbot-database",
            headers=admin_csrf,
            json={"physical_database": "pg-clean"},
        ).status_code == 200
        assert web.put(
            "/api/admin/environments/env-clean/testbot-roles/buyer",
            headers=admin_csrf,
            json={"login": "buyer", "password_ref": "BUYER_PWD", "company_id": 1},
        ).status_code == 200

        # Active in-flight check run blocks deletion
        in_flight = store.start_check("admin", "env-clean", "inflight-check")
        conflict = web.delete("/api/admin/environments/env-clean", headers=admin_csrf)
        assert conflict.status_code == 409

        # Once check run finishes, deletion succeeds and cleans up config/grants/tokens/check run
        claimed = store.claim_check()
        assert claimed[0] == in_flight["id"]
        store.finish_check(claimed[0], claimed[1], "succeeded", {"uid": 2})

        deleted = web.delete("/api/admin/environments/env-clean", headers=admin_csrf)
        assert deleted.status_code == 204
        ids = [row["id"] for row in web.get("/api/admin/environments").json()]
        assert "env-clean" not in ids
        assert "env-busy" in ids
        with Session(store.engine) as db:
            assert db.get(EnvironmentGrant, ("reader", "env-clean")) is None

        # Historical runs and repository data are removed with the environment.
        batches = Batches(store.engine)
        batches.register_odoo_check()
        batch = batches.start(
            "admin",
            [Target(environment_id="env-busy", script_id=ODOO_CHECK, revision=ODOO_CHECK_REVISION)],
            "busy-batch",
        )
        assert batch is not None
        with Session(store.engine) as db, db.begin():
            repository = TestRepositoryModel(
                id="repository-env-busy", environment_id="env-busy", slug="default",
                name="Default", revision=1, active=True,
            )
            db.add(repository)
            db.add(RepositoryScript(
                id="repository-script-env-busy", repository_id=repository.id,
                path="tests/test_example.py", current_revision=1, active=True,
            ))
        # Complete the run so it's historical, not in-flight
        run_id = batch["runs"][0]["id"]
        with Session(store.engine) as db, db.begin():
            from dybot.runtime.store import Run
            run_row = db.get(Run, run_id)
            assert run_row is not None
            run_row.status = "passed"
            run_row.result = {"result": "passed"}

        deleted = web.delete("/api/admin/environments/env-busy", headers=admin_csrf)
        assert deleted.status_code == 204
        ids_after = [row["id"] for row in web.get("/api/admin/environments").json()]
        assert "env-busy" not in ids_after
        with Session(store.engine) as db:
            assert db.get(TestRepositoryModel, "repository-env-busy") is None
            assert db.get(RepositoryScript, "repository-script-env-busy") is None
