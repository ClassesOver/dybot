"""GL-042-N 新版凭证并发登账及重复提交 E2E 脚本。"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from dybot.runtime.runner import OdooRPCError


@pytest.mark.case("GL-042-N")
def test_new_voucher_parallel_post_is_single_and_cleaned(
    e2e_case, e2e_context, feature_gate, voucher_interface, odoo_rpc, record_assertion,
):
    """在明确登记的隔离环境中并行登账同一张凭证，并验证唯一性及业务清理。"""
    # 并发登账会更新总账余额；只允许环境管理员显式登记的隔离数据库执行。
    isolated_ids = {item.strip() for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",") if item.strip()}
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: 请将隔离账套环境 ID 配入 DYBOT_E2E_ISOLATED_ENVIRONMENTS")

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
        pytest.skip("当前制单账号未关联员工，无法登账及清理测试凭证")
    company_id = user["company_id"][0]
    context = {"type": "financial", "new_account": True}
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的新版凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment", "to_check", "to_sign"],
    })
    if journal.get("to_check") or journal.get("to_sign"):
        pytest.skip("当前默认分类账要求先审核或签字，不能直接验证并发登账")
    if not journal.get("voucher_type_id") or not journal.get("account_structure_id"):
        pytest.skip("当前分类账没有配置凭证类别或科目结构")
    if not execute("dy.fin.account.period", "search_count", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {}):
        pytest.skip("新版凭证默认日期没有对应的开放常规期间")
    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算的有效明细科目")

    # 唯一摘要仅用于限定本次测试写入和清理的凭证范围。
    reference = f"E2E-GL042N-{uuid4().hex[:16]}"
    domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    parallel_result = False
    unique_result = False
    cleanup_result = False
    move_id = False
    try:
        # 新版服务端会同时创建凭证头、汇总行及借贷平衡的明细行。
        entries = [
            {"line_number": 1, "update_number": 1, "account_subject_id": accounts[0],
             "account_abstract": reference, "debit_amount": 10.0, "credit_amount": 0.0, "analytic": {}},
            {"line_number": 2, "update_number": 2, "account_subject_id": accounts[1],
             "account_abstract": reference, "debit_amount": 0.0, "credit_amount": 10.0, "analytic": {}},
        ]
        saved = execute("account.move.new.form", "save_data", [[{
            "company_id": company_id, "current_time": defaults["date"], "gl_journal_id": journal_id,
            "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
            "attm_num": 1 if journal["check_attachment"] else 0, "financial_line_data": entries,
        }]], {"context": context})
        move_id = saved.get("financial_move_id") if isinstance(saved, dict) else False
        if not move_id:
            raise AssertionError("新版凭证保存没有返回凭证编号")

        # 两条独立 RPC 会话使用屏障同时提交同一凭证，分别记录成功或业务冲突。
        barrier = Barrier(2)

        def post_once(_worker_number):
            """在线程中建立独立 RPC 会话，等待双方就绪后尝试一次登账。"""
            _, rpc = odoo_rpc(e2e_case.role, retry=False)
            barrier.wait(timeout=15)
            try:
                rpc("account.move", "action_post", [[move_id]], {"context": context})
                return "posted"
            except OdooRPCError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(post_once, (1, 2)))
        parallel_result = outcomes.count("posted") == 1 and outcomes.count("rejected") == 1

        owned = execute("account.move", "search", [domain], {"order": "id"})
        if owned == [move_id]:
            move, = execute("account.move", "read", [[move_id]], {"fields": ["state", "new_number", "number"]})
            number = move.get("new_number") or move.get("number")
            same_number = execute("account.move", "search_count", [[
                ["company_id", "=", company_id], ["new_number", "=", number], ["state", "=", "posted"],
            ]], {}) == 1 if number else False
            logs = execute("dy.fin.acc.move.post.log", "search_count", [[
                ["finance_type", "=", "fin"], ["move_id", "=", str(move_id)],
                ["function_name", "=", "action_post"], ["post_type", "=", "post"],
            ]], {})
            unique_result = move["state"] == "posted" and same_number and logs == 1
    finally:
        # 先按业务流程撤销成功登账，再删除本测试唯一摘要对应的草稿。
        owned = execute("account.move", "search", [domain], {})
        if owned:
            states = execute("account.move", "read", [owned], {"fields": ["state", "period_id"]})
            if any(row["state"] == "posted" for row in states):
                if any(not row.get("period_id") for row in states):
                    raise AssertionError("测试凭证缺少期间，拒绝自动撤销登账")
                execute("account.move", "action_cancel_post", [[row["id"] for row in states if row["state"] == "posted"]],
                        {"context": context})
            remaining = execute("account.move", "search", [domain], {})
            if remaining:
                remaining_states = execute("account.move", "read", [remaining], {"fields": ["state"]})
                assert all(row["state"] == "created" for row in remaining_states), "清理时发现非草稿状态，拒绝删除"
                assert execute("account.move", "unlink", [remaining], {}), "新版并发测试凭证未能清理"
        cleanup_result = execute("account.move", "search_count", [domain], {}) == 0

    # 每个结构化断言都写入 Testbot 结果，并与已冻结用例的预期逐项比对。
    for assertion_id, actual in (
        ("parallel_post_has_one_success_and_one_rejection", parallel_result),
        ("one_voucher_and_one_post_log_remain", unique_result),
        ("test_voucher_is_cancelled_and_cleaned", cleanup_result),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
