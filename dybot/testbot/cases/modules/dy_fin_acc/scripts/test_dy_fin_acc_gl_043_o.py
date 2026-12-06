"""GL-043-O 旧版凭证保存异常与修正重试 E2E 脚本。"""

import pytest

from dybot.runtime.runner import OdooRPCError


@pytest.mark.case("GL-043-O")
def test_old_voucher_closed_period_failure_and_corrected_retry(
    e2e_case, e2e_context, feature_gate, voucher_interface, odoo_rpc, record_assertion,
):
    """用显式临时序列触发关账期校验，再改用开放期间保存一张草稿。"""
    feature_gate.require(
        "dy_fin_acc.action_account_move_create",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "action_account_move_create"],
        ]], {}) > 0,
        "当前账套未启用旧版财务凭证创建界面",
    )
    voucher_interface.require(False, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法准备凭证头信息")
    company_id = user["company_id"][0]
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {
        "context": {"show_code_and_name": True, "create": True, "finance": True},
    })
    if defaults.get("company_id") != company_id or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的旧版凭证默认分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前分类账未配置科目结构或凭证类别")

    # 只选择当前公司的实际关账期间和开放期间，不修改期间状态或日期主数据。
    closed_periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "done"], ["special", "=", False],
    ]], {"fields": ["date_from", "date_to"], "order": "date_from desc", "limit": 1})
    open_periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["date_from", "date_to"], "order": "order_sequence desc", "limit": 1})
    if not closed_periods or not open_periods:
        pytest.skip("当前公司缺少常规关账期间或开放期间，无法验证失败后重试")

    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前分类账科目结构中没有两个无需辅助核算的有效明细科目")

    reference = f"{e2e_context.reference[:28]}-GL043O"
    domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    voucher_type_id = journal["voucher_type_id"][0]
    originator_id = user["employee_ids"][0]
    attachment_number = 1 if journal["check_attachment"] else 0
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    failed_save_rejected = False
    no_failed_record = False
    corrected_save_is_unique = False
    cleanup_ok = False

    def lines():
        """返回借贷平衡、且不依赖辅助核算配置的两条凭证分录。"""
        return [[0, 0, {
            "name": reference,
            "account_id": accounts[0],
            "debit": 10.0,
            "credit": 0.0,
            "line_number": 10,
            "update_number": 1,
        }], [0, 0, {
            "name": reference,
            "account_id": accounts[1],
            "debit": 0.0,
            "credit": 10.0,
            "line_number": 20,
            "update_number": 2,
        }]]

    try:
        # 失败请求显式提供临时序列，源码会在期间校验处先行抛错，不消耗正式序列或创建记录。
        invalid_values = {
            "company_id": company_id,
            "journal_id": journal_id,
            "voucher_type_id": voucher_type_id,
            "date": closed_periods[0]["date_from"],
            "period_id": closed_periods[0]["id"],
            "entry_sequence": f"E2E-{e2e_context.reference[:16]}",
            "abstract": reference,
            "attachment_number": attachment_number,
            "originator_id": originator_id,
            "line_ids": lines(),
        }
        try:
            execute("account.move", "create", [invalid_values], {
                "context": {"show_code_and_name": True, "create": True, "finance": True},
            })
        except OdooRPCError as error:
            failed_save_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and any(message in str(error.odoo_message) for message in (
                    "date has been closed", "date is done", "期间已关闭", "期间已结账",
                ))
            )
        no_failed_record = execute("account.move", "search_count", [domain], {}) == 0

        # 修正期间为当前真实开放期间后重试一次，正式凭证号由系统正常分配。
        corrected_values = {
            "company_id": company_id,
            "journal_id": journal_id,
            "voucher_type_id": voucher_type_id,
            "date": open_periods[0]["date_from"],
            "period_id": open_periods[0]["id"],
            "abstract": reference,
            "attachment_number": attachment_number,
            "originator_id": originator_id,
            "line_ids": lines(),
        }
        move_id = execute("account.move", "create", [corrected_values], {
            "context": {"show_code_and_name": True, "create": True, "finance": True},
        })
        rows = execute("account.move", "search", [domain], {"order": "id"})
        if rows == [move_id]:
            move, = execute("account.move", "read", [[move_id]], {"fields": ["state", "equal", "line_ids"]})
            lines_read = execute("account.move.line", "read", [move["line_ids"]], {
                "fields": ["debit", "credit"],
            })
            corrected_save_is_unique = (
                move["state"] == "created" and move["equal"] is True
                and sorted((row["debit"], row["credit"]) for row in lines_read) == [(0.0, 10.0), (10.0, 0.0)]
            )
    finally:
        # 只删除当前公司、当前创建人和唯一摘要下的草稿；非草稿状态不自动清理。
        owned_ids = execute("account.move", "search", [domain], {})
        if owned_ids:
            states = execute("account.move", "read", [owned_ids], {"fields": ["state"]})
            assert all(row["state"] == "created" for row in states), "清理范围中出现非草稿凭证，拒绝自动删除"
            assert execute("account.move", "unlink", [owned_ids], {}), "旧版凭证测试草稿未能清理"
        cleanup_ok = execute("account.move", "search_count", [domain], {}) == 0

    for assertion_id, actual in (
        ("invalid_save_rejected_without_creating_record", failed_save_rejected and no_failed_record),
        ("corrected_retry_creates_one_balanced_draft", corrected_save_is_unique),
        ("test_voucher_is_cleaned_up", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
