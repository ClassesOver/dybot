import ast

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.runtime.store import Store
from dybot.testbot.cases.catalog import MODULES, get_module, list_modules


def test_standard_case_definitions_match_standalone_pytest_scripts():
    for module, details in MODULES.items():
        source = details["script"].read_text(encoding="utf-8")
        tree = ast.parse(source)
        bound_cases = set()
        recorded_assertions = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                            and isinstance(decorator.func.value, ast.Attribute)
                            and isinstance(decorator.func.value.value, ast.Name)
                            and decorator.func.value.value.id == "pytest"
                            and decorator.func.value.attr == "mark" and decorator.func.attr == "case"):
                        if decorator.args and isinstance(decorator.args[0], ast.Constant):
                            bound_cases.add(decorator.args[0].value)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "record_assertion" and node.args
                    and isinstance(node.args[0], ast.Constant)):
                recorded_assertions.add(node.args[0].value)

        expected_cases = {case["id"] for case in details["cases"]}
        expected_assertions = {
            assertion["id"] for case in details["cases"] for assertion in case["assertions"]
        }
        assert bound_cases == expected_cases
        assert recorded_assertions == expected_assertions
        assert all(case["module"] == module for case in details["cases"])


def test_standard_cases_api_is_read_only_and_module_grouped(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'case-library.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("reader", "test-password")
    store.add_environment("env-a", "Environment A", "https://odoo.example", "db-a", "reader", "PASSWORD")
    store.grant_environment("reader", "env-a")

    with TestClient(create_app(store), base_url="https://testserver") as client:
        assert client.get("/api/test-case-library").status_code == 401
        client.post("/api/session", json={"username": "reader", "password": "test-password"})
        response = client.get("/api/test-case-library")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        data = response.json()
        assert [item["module"] for item in data["modules"]] == [item["module"] for item in list_modules()]
        sale = next(item for item in data["modules"] if item["module"] == "sale")
        assert sale["cases"] == get_module("sale")["cases"]
        assert client.post("/api/test-case-library").status_code == 405
