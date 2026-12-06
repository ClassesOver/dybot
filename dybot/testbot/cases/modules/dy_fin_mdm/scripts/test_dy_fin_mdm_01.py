"""总账会计期间标准用例的 Testbot 独立 pytest 脚本。"""

import os

import pytest

pytestmark = pytest.mark.case("GL-020")


def _require_isolated_environment(e2e_context, feature_gate):
    """确认期间状态写入仅发生在登记的隔离账套。"""
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-020 期间状态测试仅允许在登记的隔离账套执行")
    feature_gate.require(
        "dy_fin_mdm",
        lambda execute: execute(
            "ir.module.module",
            "search_count",
            [[['name', '=', 'dy_fin_mdm'], ['state', '=', 'installed']]],
            {},
        ) > 0,
        "当前账套未安装会计期间管理模块",
    )


def test_future_period_can_open_and_close_with_state_restored(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """打开并关闭一个无凭证的未来期间，随后恢复其原始状态。"""
    assert e2e_case.id == "GL-020"
    _require_isolated_environment(e2e_context, feature_gate)

    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    child_company_ids = execute("res.company", "search", [[
        ["id", "child_of", company_id], ["id", "!=", company_id],
    ]], {})
    if child_company_ids:
        pytest.skip("当前公司包含下级公司，开关期间需要项目确认的合并操作范围")

    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "future"], ["special", "=", False],
    ]], {"fields": ["name", "fiscal_year_id"], "order": "order_sequence, sequence", "limit": 30})
    candidate = None
    for period in periods:
        if not period.get("fiscal_year_id"):
            continue
        fiscal_year, = execute("account.fiscal.year", "read", [[period["fiscal_year_id"][0]]], {
            "fields": ["state"],
        })
        if fiscal_year["state"] == "done":
            continue
        move_count = execute("account.move", "search_count", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ]], {})
        if move_count == 0:
            candidate = period
            break
    if candidate is None:
        pytest.skip("当前公司没有可安全验证的无凭证未来期间")

    period_id = candidate["id"]
    opened = False
    closed = False
    restored = False
    try:
        execute("dy.fin.account.period", "open_period", [[period_id]], {})
        period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
        opened = period["state"] == "open"

        if opened:
            execute("dy.fin.account.period", "close_period", [[period_id]], {})
            period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
            closed = period["state"] == "done"
    finally:
        period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
        if period["state"] != "future":
            execute("dy.fin.account.period", "write", [[period_id], {"state": "future"}], {})
        period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
        restored = period["state"] == "future"

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("future_period_open_updates_state", opened),
        ("empty_open_period_close_updates_state", closed),
        ("temporary_period_state_is_restored", restored),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


def test_unposted_voucher_prevents_period_close(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """尝试关闭含未完成凭证的开放期间，并核对期间仍保持开放。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-020"
    _require_isolated_environment(e2e_context, feature_gate)

    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["name", "fiscal_year_id"], "order": "order_sequence desc, sequence desc", "limit": 30})
    candidate = None
    for period in periods:
        if not period.get("fiscal_year_id"):
            continue
        fiscal_year, = execute("account.fiscal.year", "read", [[period["fiscal_year_id"][0]]], {
            "fields": ["state"],
        })
        if fiscal_year["state"] == "done":
            continue
        unposted_moves = execute("account.move", "search", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]], ["state", "!=", "posted"],
        ]], {"limit": 1})
        if unposted_moves:
            candidate = period
            break
    if candidate is None:
        pytest.skip("当前公司没有开放期间及未完成凭证组合可验证关账阻断")

    period_id = candidate["id"]
    close_rejected = False
    state_preserved = False
    try:
        try:
            execute("dy.fin.account.period", "close_period", [[period_id]], {})
        except OdooRPCError as error:
            close_rejected = error.odoo_name == "odoo.exceptions.ValidationError"
    finally:
        period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
        if period["state"] != "open":
            execute("dy.fin.account.period", "write", [[period_id], {"state": "open"}], {})
        period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["state"]})
        state_preserved = period["state"] == "open"

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("unposted_voucher_blocks_period_close", close_rejected),
        ("period_remains_open_after_close_is_rejected", state_preserved),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
