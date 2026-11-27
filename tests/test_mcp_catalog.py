import json

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.catalog import Catalog
from dybot.store import Store


def test_mcp_catalog_respects_environment_grants_and_binding_scope(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'catalog.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    catalog = Catalog(store.engine)
    store.add_user("alice", "alice-password")
    store.add_user("bob", "bob-password")
    for environment in ("a", "b"):
        store.add_environment(environment, environment.upper(), "https://odoo.example",
                              environment, "odoo", "ODOO_PASSWORD")
        store.grant_environment("alice", environment)
        catalog.bind("check-" + environment, "environment-check", environment)
    store.grant_environment("bob", "b")
    alice, _ = store.issue("alice", "mcp")
    bob, _ = store.issue("bob", "mcp")

    with TestClient(create_app(store), base_url="https://testserver") as api:
        def rpc(token, method, params, path="/mcp"):
            return api.post(path, headers={
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {token}",
            }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        uri = {"uri": "dybot://mcp/catalog"}
        result = rpc(bob, "resources/read", uri).json()["result"]
        categories = json.loads(result["contents"][0]["text"])
        services = [service for category in categories for service in category["services"]]
        assert [binding["id"] for service in services for binding in service["bindings"]] == ["check-b"]

        path_a = "/mcp?binding_id=check-a"
        assert rpc(bob, "resources/read", uri, path_a).status_code == 404
        assert rpc(alice, "resources/read", uri, path_a + "&binding_id=check-b").status_code == 400
        start = {"name": "environment_check_start", "arguments": {"environment_id": "b", "request_id": "x"}}
        assert rpc(alice, "tools/call", start, path_a).json()["result"]["isError"]
        accepted = rpc(alice, "tools/call", start).json()["result"]["structuredContent"]
        read = {"name": "run_get", "arguments": {"run_id": accepted["id"]}}
        assert rpc(alice, "tools/call", read, path_a).json()["result"]["isError"]
        catalog.set_binding_enabled("check-a", False, expected_revision=1)
        assert rpc(alice, "resources/read", uri, path_a).status_code == 404
        assert rpc(alice, "tools/call", read, "/mcp?binding_id=check-b").json()["result"]["structuredContent"] == accepted
