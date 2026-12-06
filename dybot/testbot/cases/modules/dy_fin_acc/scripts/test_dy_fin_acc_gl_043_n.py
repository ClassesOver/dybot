"""GL-043-N 新版凭证保存异常与修正重试 E2E 脚本。"""

import pytest

from dybot.runtime.runner import OdooRPCError


@pytest.mark.case("GL-043-N")
def test_new_voucher_validation_failure_and_corrected_retry(
    e2e_case, e2e_context, feature_gate, voucher_interface, odoo_rpc, record_assertion,
):
    """先触发行摘要校验失败，再修正并保存一次，确认失败尝试未生成凭证。"""
    feature_gate.require(
        "dy_fin_acc.action_account_move_new_form",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "action_account_move_new_form"],
        ]], {}) > 0,
        "当前账套未启用新版财务凭证界面",
    )
    voucher_interface.require(True, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法准备凭证头信息")
    company_id = user["company_id"][0]
    context = {"type": "financial", "new_account": True}
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的新版凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    voucher_type_id = journal["voucher_type_id"][0] if journal.get("voucher_type_id") else False
    if not voucher_type_id:
        pytest.skip("新版凭证默认分类账未配置凭证类别")
    open_period = execute("dy.fin.account.period", "search_count", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {})
    if not open_period:
        pytest.skip("默认凭证日期没有对应的开放常规期间")
    if not journal.get("account_structure_id"):
        pytest.skip("当前分类账没有关联科目结构")

    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前分类账科目结构中没有两个无需辅助核算的有效明细科目")

    # 测试摘要仅用于精准清理本用例创建的草稿，不包含人员或业务敏感信息。
    reference = f"{e2e_context.reference[:28]}-GL043N"
    domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    values = {
        "company_id": company_id,
        "current_time": defaults["date"],
        "gl_journal_id": journal_id,
        "voucher_type_id": voucher_type_id,
        "originator_id": user["employee_ids"][0],
        "attm_num": 1 if journal["check_attachment"] else 0,
        "financial_line_data": [],
    }

    def line(account_id, abstract):
        """构造不含辅助核算明细的标准凭证行。"""
        return {
            "line_number": 1 if account_id == accounts[0] else 2,
            "update_number": 1 if account_id == accounts[0] else 2,
            "account_subject_id": account_id,
            "account_abstract": abstract,
            "debit_amount": 10.0 if account_id == accounts[0] else 0.0,
            "credit_amount": 0.0 if account_id == accounts[0] else 10.0,
            "analytic": {},
        }

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    failed_save_rejected = False
    no_failed_record = False
    corrected_save_is_unique = False
    cleanup_ok = False
    move_id = False
    try:
        # 摘要缺失会在新版服务端的分录校验中抛出业务错误，该路径先于 account.move.create 和编号分配。
        values["financial_line_data"] = [line(accounts[0], "")]
        try:
            execute("account.move.new.form", "save_data", [[values]], {"context": context})
        except OdooRPCError as error:
            failed_save_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and "请录入行摘要" in str(error.odoo_message)
            )
        no_failed_record = execute("account.move", "search_count", [domain], {}) == 0

        # 保留唯一摘要并补齐必填字段后重试一次，核对服务端只生成一张平衡草稿。
        values["financial_line_data"] = [line(accounts[0], reference), line(accounts[1], reference)]
        saved = execute("account.move.new.form", "save_data", [[values]], {"context": context})
        move_id = saved.get("financial_move_id") if isinstance(saved, dict) else False
        rows = execute("account.move", "search", [domain], {"order": "id"})
        if move_id and rows == [move_id]:
            move, = execute("account.move", "read", [[move_id]], {"fields": ["state", "equal", "line_ids"]})
            lines = execute("account.move.line", "read", [move["line_ids"]], {"fields": ["debit", "credit"]})
            corrected_save_is_unique = (
                saved.get("state") == "success" and move["state"] == "created" and move["equal"] is True
                and sorted((row["debit"], row["credit"]) for row in lines) == [(0.0, 10.0), (10.0, 0.0)]
            )
    finally:
        # 仅删除本用例唯一摘要、当前公司和当前创建人的草稿，避免误清理既有凭证。
        owned_ids = execute("account.move", "search", [domain], {})
        if owned_ids:
            states = execute("account.move", "read", [owned_ids], {"fields": ["state"]})
            assert all(row["state"] == "created" for row in states), "清理范围中出现非草稿凭证，拒绝自动删除"
            assert execute("account.move", "unlink", [owned_ids], {}), "新版凭证测试草稿未能清理"
        cleanup_ok = execute("account.move", "search_count", [domain], {}) == 0

    for assertion_id, actual in (
        ("invalid_save_rejected_without_creating_record", failed_save_rejected and no_failed_record),
        ("corrected_retry_creates_one_balanced_draft", corrected_save_is_unique),
        ("test_voucher_is_cleaned_up", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
