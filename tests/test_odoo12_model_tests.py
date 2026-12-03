import sys
import unittest
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.odoo12_model_tests import run


@pytest.mark.parametrize("rows,diagnostic", [
    ([("replica",), ("installed",)], None),
    ([("source",)], "prepared, initialized"),
    ([("replica",), ("uninstalled",)], "already be installed"),
])
def test_collects_only_planned_methods_on_the_installed_replica(monkeypatch, rows, diagnostic):
    module_name = "odoo.addons.checks.tests.test_order"

    class OrderTests(unittest.TestCase):
        def test_pass(self):
            pass

        def test_fail(self):
            with self.subTest(line=1):
                self.fail("wrong total")

        @unittest.skip("requires fixture")
        def test_skip(self):
            pass

        def test_unplanned(self):
            pytest.fail("Unplanned method was executed")

    OrderTests.__module__ = module_name
    OrderTests.__qualname__ = "OrderTests"
    module = ModuleType(module_name)
    module.OrderTests = OrderTests
    names = [f"{module_name}.OrderTests.test_{name}" for name in ("pass", "fail", "skip", "missing")]
    plan = {"job_id": "install-id", "database": "replica", "release": "release-1",
            "module": "checks", "module_revision": "checks@abc", "tests": names}

    class Config(dict):
        parse_config = Mock()

    config = Config(init={}, update={})
    cursor = Mock()
    cursor.fetchone.side_effect = rows
    connect = Mock(return_value=SimpleNamespace(cursor=lambda: nullcontext(cursor)))
    registry = Mock()
    discovery = Mock(return_value=[module])
    monkeypatch.setitem(sys.modules, "odoo", SimpleNamespace(
        tools=SimpleNamespace(config=config), sql_db=SimpleNamespace(db_connect=connect),
        registry=registry, api=SimpleNamespace(Environment=SimpleNamespace(manage=nullcontext)),
    ))
    monkeypatch.setitem(sys.modules, "odoo.modules.db", SimpleNamespace(is_initialized=lambda _: True))
    monkeypatch.setitem(sys.modules, "odoo.modules.module", SimpleNamespace(
        get_test_modules=discovery, unwrap_suite=lambda suite: (case for group in suite for case in group),
    ))
    if diagnostic:
        with pytest.raises(ValueError, match=diagnostic):
            run(plan, "replica.conf")
        registry.assert_not_called()
        discovery.assert_not_called()
        return

    receipt = run(plan, "replica.conf")
    config.parse_config.assert_called_once_with(["-c", "replica.conf", "-d", "replica", "--no-http"])
    connect.assert_called_once_with("replica")
    registry.assert_called_once_with("replica")
    collection = receipt["collection"]
    assert collection["job_id"] == "install-id"
    assert collection["module_revision"] == "checks@abc"
    assert {test["name"]: test["status"] for test in collection["tests"]} == dict(zip(
        names[:3], ("passed", "failed", "not_executed"),
    ))
    assert "wrong total" in collection["tests"][1]["diagnostic"]
