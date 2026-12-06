"""Regression tests for Round 54 Testbot XLSX case export/import round-trip fixes."""

from io import BytesIO
from uuid import uuid4

from openpyxl import Workbook
from sqlalchemy.orm import Session

from dybot.runtime.store import EnvironmentGrant
from dybot.testbot.case_store import (
    COLUMNS, CaseInput, Cases, parse_cases, render_cases_workbook,
)


def test_current_8col_export_reimport_does_not_corrupt_when_steps_blank_or_priority_set():
    exported = render_cases_workbook([
        {
            "id": "CASE-1",
            "revision": 0,
            "module": "sale",
            "preconditions": "Buyer logged in",
            "steps": "Confirm RFQ",
            "expected": "Order confirmed",
            "assertions": [{"id": "a1", "expected": True}],
            "priority": "P1",
        },
        {
            "id": "CASE-2",
            "revision": 0,
            "module": "sale",
            "preconditions": "Buyer logged in",
            "steps": "Submit order",
            "expected": "Order posted",
            "assertions": [{"id": "a2", "expected": "posted"}],
            "priority": None,
        },
    ])
    parsed = [case for _, case in parse_cases(exported)]
    assert [c.id for c in parsed] == ["CASE-1", "CASE-2"]
    assert parsed[0].preconditions == "Buyer logged in"
    assert parsed[0].steps == "Confirm RFQ"
    assert parsed[0].expected == "Order confirmed"
    assert parsed[0].priority == "P1"
    assert len(parsed[0].assertions) == 1 and parsed[0].assertions[0].id == "a1"
    assert parsed[1].priority is None
    assert len(parsed[1].assertions) == 1 and parsed[1].assertions[0].id == "a2"


def test_current_8col_preconditions_with_blank_steps_reports_steps_error_not_legacy_shift():
    from dybot.testbot.case_store import CaseImportError
    import pytest

    exported = render_cases_workbook([{
        "id": "CASE-BLANK-STEPS",
        "revision": 0,
        "module": "sale",
        "preconditions": "buyer",
        "steps": "",
        "expected": "Order confirmed",
        "assertions": [{"id": "a1", "expected": True}],
        "priority": "P1",
    }])
    with pytest.raises(CaseImportError) as exc_info:
        parse_cases(exported)
    assert exc_info.value.field == "steps"


def test_parse_cases_treats_whitespace_priority_and_assertions_as_empty():
    book = Workbook()
    ws = book.active
    ws.append(COLUMNS)
    ws.append(["CASE-WS-1", 0, "sale", "pre", "step 1", "exp", "   ", "  "])
    buf = BytesIO()
    book.save(buf)

    parsed = parse_cases(buf.getvalue())
    assert len(parsed) == 1
    case = parsed[0][1]
    assert case.id == "CASE-WS-1"
    assert case.priority is None
    assert case.assertions == ()


def test_export_and_reimport_roundtrip_on_database(migrated_store):
    store = migrated_store
    cases = Cases(store.engine)
    user = f"case_u_{uuid4().hex[:8]}"
    env_id = f"case-env-{uuid4().hex[:8]}"
    store.add_user(user, "password123456")
    store.add_environment(env_id, "Case Env", "https://odoo.example", "db1", "admin", "secret")
    store.grant_environment(user, env_id)
    with Session(store.engine) as db, db.begin():
        db.get(EnvironmentGrant, (user, env_id)).test_case_edit = True

    cases.create(user, env_id, CaseInput(
        id="RT-001", expected_revision=0, module="purchase",
        preconditions="Vendor exists", steps="Create PO", expected="PO confirmed",
        assertions=({"id": "state", "expected": "purchase"},),
        priority=None,
    ))
    xlsx = cases.export_workbook(user, env_id)
    assert xlsx is not None
    reimported = cases.import_workbook(user, env_id, xlsx)
    assert len(reimported) == 1
    assert reimported[0]["id"] == "RT-001"
    assert reimported[0]["revision"] == 2
    assert reimported[0]["priority"] is None
    assert reimported[0]["assertions"] == [{"id": "state", "expected": "purchase"}]
