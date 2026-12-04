from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
from os import getenv
from threading import Barrier, Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config

from dybot.artifacts import ArtifactConflict
from dybot.runtime.runner import CheckError, run_cycle
from dybot.runtime.store import Store
from dybot.testbot.batches import BatchConflict, Batches, Completion, RoleSettings, Target
from dybot.testbot.browser import verified_odoo_page, verified_odoo_session, verified_run_page
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence


@pytest.mark.parametrize("failure", [None, "heartbeat", "business"])
def test_verified_write_page_keeps_claim_alive(monkeypatch, failure):
    renewed = Event()
    closed = Event()
    owner = current_thread()
    batches = Mock()
    monkeypatch.setenv("SALES_PASSWORD", "test-password")
    batches.browser_target.return_value = (object(), SimpleNamespace(
        login="sales", password_ref="SALES_PASSWORD", password_ciphertext=None, company_id=4,
    ))
    checked_page = object()

    @contextmanager
    def open_page(*args, **kwargs):
        try:
            yield checked_page
        finally:
            closed.set()

    def heartbeat(run_id, token):
        assert (run_id, token) == ("run", "token")
        if current_thread() != owner:
            renewed.set()
            if failure == "heartbeat":
                raise OSError("connection lost")

    batches.heartbeat_write.side_effect = heartbeat
    monkeypatch.setattr("dybot.testbot.browser.verified_odoo_page", open_page)
    monkeypatch.setattr("dybot.testbot.browser.WRITE_HEARTBEAT_INTERVAL", 0.02)

    def execute():
        with verified_run_page(object(), batches, "run", "sales", write_token="token") as page:
            assert page is checked_page
            assert renewed.wait(timeout=5)
            if failure == "business":
                raise RuntimeError("business step failed")

    if failure == "heartbeat":
        with pytest.raises(CheckError, match="write_heartbeat_failed"):
            execute()
    elif failure == "business":
        with pytest.raises(RuntimeError, match="business step failed"):
            execute()
    else:
        execute()

    assert closed.is_set()
    batches.release_write.assert_not_called()
    if failure:
        batches.mark_write_unknown.assert_called_once_with("run", "token")
    else:
        batches.mark_write_unknown.assert_not_called()


@pytest.mark.parametrize(("override", "route", "expected"), [
    ({}, "/web", None),
    ({"db": "other"}, "/web", "browser_identity_mismatch"),
    ({"company_id": 9}, "/web", "browser_identity_mismatch"),
    ({"uid": True}, "/web", "browser_identity_mismatch"),
    ({}, "/web/login", "browser_route_mismatch"),
])
def test_verified_page_requires_browser_and_rpc_agreement(monkeypatch, override, route, expected):
    base = "https://odoo.example/acceptance"
    environment = SimpleNamespace(url=base, database="test_db")
    @contextmanager
    def rpc(env, *, login, password):
        assert (env, login, password) == (environment, "sales", "test-password")

        def execute(model, method, args, kwargs):
            assert (model, method, args, kwargs) == ("res.users", "read", [[1]], {"fields": ["company_id"]})
            return [{"id": 1, "company_id": [4, "Test Company"]}]

        yield 1, execute

    monkeypatch.setattr("dybot.testbot.browser.odoo_rpc", rpc)
    identity = {"db": "test_db", "company_id": 4, "uid": 1}
    response = Mock(ok=True, url=base + "/web/session/authenticate")
    response.json.return_value = {"result": identity}
    check = Mock(ok=True, url=base + "/web/session/get_session_info")
    check.json.return_value = {"result": {**identity, **override}}
    destroyed = Mock(ok=True, url=base + "/web/session/destroy")
    destroyed.json.return_value = {"result": True}
    context = Mock()
    context.request.post.side_effect = [response, check, destroyed]
    page = context.new_page.return_value
    page.url = base + route
    browser = Mock()
    browser.new_context.return_value = context
    action = Mock()

    def run():
        with verified_odoo_page(browser, environment, role_login="sales",
                                password="test-password", company_id=4) as checked_page:
            action(checked_page)

    if expected:
        with pytest.raises(CheckError, match=expected):
            run()
        action.assert_not_called()
    else:
        run()
        action.assert_called_once_with(page)
    browser.new_context.assert_called_once_with()
    context.close.assert_called_once_with()
    request = context.request.post.call_args_list[0]
    assert request.kwargs["data"]["params"]["db"] == "test_db"
    assert all(call.kwargs["max_redirects"] == 0 for call in context.request.post.call_args_list)
    if route == "/web":
        check.dispose.assert_called_once_with()


def test_verified_odoo_session_switches_selected_user_and_destroys_session():
    base = "https://odoo.example/acceptance"
    environment = SimpleNamespace(
        url=base, database="test_db", login="admin", password="admin-password",
    )
    responses = []
    for path, result in (
        ("/web/session/authenticate", {"uid": 1}),
        ("/web/dataset/call_kw", [17]),
        ("/web/dataset/call_kw", {"type": "ir.actions.act_url", "url": "/web"}),
        ("/web/session/get_session_info", {
            "db": "test_db", "uid": 42, "company_id": 4, "username": "buyer",
        }),
        ("/web/dataset/call_kw", [{"id": 42}]),
        ("/web/session/destroy", True),
    ):
        response = Mock(ok=True, url=base + path)
        response.json.return_value = {"result": result}
        responses.append(response)
    context = Mock()
    context.request.post.side_effect = responses

    with verified_odoo_session(
        context, environment, selected_odoo_user={"id": 42, "login": "buyer"},
    ) as (uid, execute):
        assert uid == 42
        assert execute("res.users", "read", [[42]], {"fields": ["id"]}) == [{"id": 42}]

    calls = context.request.post.call_args_list
    assert calls[0].args[0] == base + "/web/session/authenticate"
    assert calls[1].kwargs["data"]["params"]["model"] == "dy.switch.user"
    assert calls[1].kwargs["data"]["params"]["method"] == "create"
    assert calls[2].kwargs["data"]["params"]["method"] == "confirm"
    assert calls[-1].args[0] == base + "/web/session/destroy"


def test_verified_run_page_uses_role_from_run_environment(tmp_path, monkeypatch):
    url = getenv("DYBOT_WRITE_SLOT_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'roles.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("operator", "test-password")
    batches = Batches(store.engine)
    for environment, company in (("a", 4), ("b", 9)):
        store.add_environment(environment, environment, f"https://{environment}.example", environment, "reader", "READ_PASSWORD")
        store.grant_environment("operator", environment)
        batches.register_role(environment, RoleSettings(
            role="sales", login=f"sales-{environment}", password=f"sales-password-{environment}", company_id=company,
        ))
    batches.register_role("b", RoleSettings(
        role="manager", login="manager-b", password_ref="MANAGER_B", company_id=9,
    ))
    batches.register_script("sale", "r1", "a" * 64, (CasePlan(
        id="quote", revision=1, assertions=(AssertionPlan(id="subtotal", expected=200),),
    ),))
    batch = batches.start("operator", [
        Target(environment_id=environment, script_id="sale", revision="r1") for environment in ("a", "b")
    ], "sale-test")
    a, b = [run["id"] for run in batch["runs"]]
    preflight = Mock()
    monkeypatch.setattr("dybot.testbot.browser.verified_odoo_page", preflight)
    browser = Mock()
    verified_run_page(browser, batches, a, "sales")
    verified_run_page(browser, batches, b, "sales")
    configurations = [
        (call.args[1].database, call.kwargs["role_login"], call.kwargs["password"], call.kwargs["company_id"])
        for call in preflight.call_args_list
    ]
    assert configurations == [("a", "sales-a", "sales-password-a", 4), ("b", "sales-b", "sales-password-b", 9)]
    with pytest.raises(ValueError, match="not registered"):
        verified_run_page(browser, batches, a, "manager")

    batches.register_database("a", "shared-db")
    batches.register_database("b", "SHARED-DB")
    with pytest.raises(BatchConflict, match="different physical database"):
        batches.register_database("b", "unrelated-db")
    with pytest.raises(BatchConflict, match="write claim required"):
        verified_run_page(browser, batches, a, "sales")

    barrier = Barrier(2)

    def claim(run_id):
        barrier.wait(timeout=5)
        try:
            return batches.claim_write(run_id, "order-" + run_id)
        except BatchConflict:
            return None

    with ThreadPoolExecutor(2) as pool:
        tokens = list(pool.map(claim, (a, b)))
    assert sum(token is not None for token in tokens) == 1
    winner_index = 0 if tokens[0] is not None else 1
    winner, loser = (a, b) if winner_index == 0 else (b, a)
    token = tokens[winner_index]
    restarted = Batches(Store(url).engine)
    verified_run_page(browser, restarted, winner, "sales", write_token=token)
    with pytest.raises(BatchConflict, match="already has a write claim"):
        restarted.claim_write(loser, "other-order")
    with pytest.raises(BatchConflict, match="write claim required"):
        verified_run_page(browser, restarted, loser, "sales", write_token=token)
    with pytest.raises(BatchConflict, match="claim not found"):
        restarted.release_write(winner, "wrong-token")
    restarted.release_write(winner, token)
    first_claim = {winner: token}
    next_token = restarted.claim_write(loser, "other-order")
    with pytest.raises(BatchConflict, match="claim not found"):
        restarted.release_write(loser, token)
    restarted.release_write(loser, next_token)
    first_claim[loser] = next_token

    now = 1000
    monkeypatch.setattr("dybot.testbot.batches.time", lambda: now)
    token = restarted.claim_write(a, "lost-order")
    late = Completion(outcome="completed", evidence=(
        Evidence(case_id="quote", assertion_id="subtotal", actual=999, source="verified_rpc", reference="sale.order:42"),
    ))
    earlier_artifact = restarted.archive_attempt_evidence(a, first_claim[a], late)
    with pytest.raises(BatchConflict, match="still active"):
        restarted.archive_attempt_evidence(a, token, late)
    now = 1030
    with pytest.raises(BatchConflict, match="claim not found"):
        restarted.heartbeat_write(a, "wrong-token")
    assert restarted.heartbeat_write(a, token) == 1120
    now = 1090
    assert not run_cycle(store, once=True)
    assert store.get_run("operator", a)["status"] == "awaiting_results"
    now = 1120
    with pytest.raises(BatchConflict, match="claim expired"):
        restarted.heartbeat_write(a, token)
    with pytest.raises(BatchConflict, match="claim expired"):
        verified_run_page(browser, restarted, a, "sales", write_token=token)
    assert run_cycle(store, once=True)
    assert not run_cycle(store, once=True)
    assert store.get_run("operator", a)["status"] == "reconciling"
    with pytest.raises(BatchConflict, match="attempt not found"):
        restarted.archive_attempt_evidence(b, token, late)
    artifact = restarted.archive_attempt_evidence(a, token, late)
    assert artifact["id"] != earlier_artifact["id"]
    assert restarted.archive_attempt_evidence(a, token, late) == artifact
    with pytest.raises(ArtifactConflict):
        restarted.archive_attempt_evidence(a, token, Completion(outcome="timed_out"))
    assert store.get_run("operator", a)["result"] is None
    store.add_user("other", "test-password")
    store.grant_environment("other", "b")
    assert restarted.artifacts.read("other", artifact["id"]) is None
    assert b'"actual": 999' in restarted.artifacts.read("operator", artifact["id"])[1]
    with pytest.raises(BatchConflict, match="requires reconciliation"):
        restarted.release_write(a, token)
    with pytest.raises(BatchConflict, match="not open"):
        verified_run_page(browser, restarted, a, "sales", write_token=token)

    verified_completion = Completion(outcome="completed", cleanup_ok=True, evidence=(
        Evidence(case_id="quote", assertion_id="subtotal", actual=200, source="verified_pytest", reference="pytest:test_quote"),
    ))
    with pytest.raises(BatchConflict, match="Confirm cleanup"):
        restarted.complete_reconciliation(a, token, Completion(outcome="completed", cleanup_ok=False))
    assert store.get_run("operator", a)["status"] == "reconciling"
    with monkeypatch.context() as fault:
        fault.setattr("dybot.testbot.batches.render_junit", Mock(side_effect=RuntimeError("archive failed")))
        with pytest.raises(RuntimeError, match="archive failed"):
            restarted.complete_reconciliation(a, token, verified_completion)
    assert store.get_run("operator", a)["status"] == "reconciling"
    with pytest.raises(BatchConflict, match="already has a write claim"):
        restarted.claim_write(b, "other-order")
    result = restarted.complete_reconciliation(a, token, verified_completion)
    assert result["result"]["result"] == "passed"
    assert restarted.archive_attempt_evidence(a, token, late) == artifact
    archived = [event for event in restarted.get_events("operator", a)["events"]
                if event["kind"] == "late_attempt_evidence_archived"]
    assert [event["details"]["artifact_id"] for event in archived] == [earlier_artifact["id"], artifact["id"]]
    assert archived[0]["attempt_id"] != archived[1]["attempt_id"]
    assert store.get_run("operator", a)["result"] == result["result"]
    remaining_token = restarted.claim_write(b, "other-order")
    restarted.begin_write_package(b, remaining_token)
    store.disable_user("operator")
    with pytest.raises(BatchConflict, match="authorization revoked"):
        verified_run_page(browser, batches, b, "sales", write_token=remaining_token)
    with pytest.raises(BatchConflict, match="authorization revoked"):
        restarted.complete(b, late, write_token=remaining_token)
    pending = store.get_run("other", b)
    assert pending["status"] == "awaiting_results"
    assert pending["result"] is None
    assert restarted.artifacts.list("other", b) == []
    now += 90
    assert restarted.expire_write_claims() == 1
    assert store.get_run("other", b)["status"] == "reconciling"
    assert restarted.archive_attempt_evidence(b, remaining_token, late)["run_id"] == b
    assert preflight.call_count == 3
