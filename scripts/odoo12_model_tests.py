"""Collect planned model tests with the Python interpreter used by Odoo 12."""

import argparse
import json
import os
import tempfile
import unittest
from pathlib import Path
from threading import current_thread


class ModelResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.observations = {}

    def record(self, test, status, diagnostic=""):
        self.observations[test.id()] = {"kind": "model", "name": test.id(), "status": status,
                                        "diagnostic": diagnostic[:4000]}

    def addSuccess(self, test):
        self.record(test, "passed")

    def addFailure(self, test, err):
        self.record(test, "failed", self._exc_info_to_string(err, test))

    addError = addFailure

    def addSkip(self, test, reason):
        self.record(test, "not_executed", reason)

    def addExpectedFailure(self, test, err):
        self.record(test, "not_executed", "Expected failure")

    def addUnexpectedSuccess(self, test):
        self.record(test, "failed", "Unexpected success")

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self.addFailure(test, err)


def collect_model_tests(plan, modules, unwrap_suite):
    planned = set(plan["tests"])
    found = {}
    prefix = "odoo.addons.{}.tests.".format(plan["module"])
    for module in modules:
        for test in unwrap_suite(unittest.TestLoader().loadTestsFromModule(module)):
            if isinstance(test, unittest.TestCase) and test.id().startswith(prefix) and test.id() in planned:
                if test.id() in found:
                    raise ValueError("Duplicate discovered test: " + test.id())
                found[test.id()] = test

    result = ModelResult()
    unittest.TestSuite(found.values()).run(result)
    return [result.observations[name] for name in plan["tests"] if name in result.observations]


def run(plan, config):
    import odoo
    from odoo.modules.db import is_initialized
    from odoo.modules.module import get_test_modules, unwrap_suite

    database = plan["database"]
    if not database or "," in database:
        raise ValueError("Expected a single prepared replica database")
    odoo.tools.config.parse_config(["-c", config, "-d", database, "--no-http"])
    if odoo.tools.config["init"] or odoo.tools.config["update"]:
        raise ValueError("Model collection requires a configuration without install or upgrade options")
    with odoo.sql_db.db_connect(database).cursor() as cursor:
        cursor.execute("SELECT current_database()")
        if cursor.fetchone() != (database,) or not is_initialized(cursor):
            raise ValueError("Database is not the prepared, initialized Odoo replica")
        cursor.execute("SELECT state FROM ir_module_module WHERE name = %s", (plan["module"],))
        if cursor.fetchone() != ("installed",):
            raise ValueError("Test addon must already be installed on the prepared replica")

    odoo.registry(database)
    thread = current_thread()
    was_testing = getattr(thread, "testing", False)
    thread.testing = True
    try:
        with odoo.api.Environment.manage():
            tests = collect_model_tests(plan, get_test_modules(plan["module"]), unwrap_suite)
    finally:
        thread.testing = was_testing
    return {"succeeded": True, "isolated": True, "database": database, "release": plan["release"],
            "collection": {"job_id": plan["job_id"], "module_revision": plan["module_revision"], "tests": tests}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("config", help="Odoo configuration for the prepared replica")
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    if args.receipt.exists():
        parser.error("Receipt already exists")
    receipt = run(json.loads(args.plan.read_text(encoding="utf-8-sig")), args.config)
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=str(args.receipt.parent), delete=False)
    try:
        with output:
            json.dump(receipt, output, ensure_ascii=False)
        os.replace(output.name, str(args.receipt))
    finally:
        if os.path.exists(output.name):
            os.unlink(output.name)


if __name__ == "__main__":
    main()
