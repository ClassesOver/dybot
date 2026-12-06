"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


_MOVE_MODEL = "account.move"
_NEW_FORM_MODEL = "account.move.new.form"
_POST_LOG_MODEL = "dy.fin.acc.move.post.log"


def _many2one_id(value):
    """从 Many2one 返回值中提取编号，不保留可能含敏感信息的显示名称。"""
    return value[0] if isinstance(value, (list, tuple)) and value else False


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-046-N", True, marks=pytest.mark.case("GL-046-N")),
        pytest.param("GL-046-O", False, marks=pytest.mark.case("GL-046-O")),
    ],
)
def test_voucher_audit_trail_and_company_access(
    case_id, new_interface, e2e_case, e2e_context, voucher_interface, odoo_rpc, record_assertion,
):
    """只读核对凭证审计字段、登账日志、界面回显和未授权岗位的数据范围。"""
    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "company_ids"]})
    company_id = user["company_id"][0]

    # 选择本岗位可见的已登账凭证；只读取审计元数据，不读取摘要、分录或附件内容。
    candidates = execute(_MOVE_MODEL, "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "posted"],
        ["auditor_id", "!=", False], ["signatory_id", "!=", False], ["post_employee_id", "!=", False],
    ]], {"fields": ["company_id", "state", "new_number", "number", "period_id", "journal_id",
                   "create_uid", "create_date", "write_uid", "write_date", "auditor_id",
                   "signatory_id", "post_employee_id"], "order": "write_date desc, id desc", "limit": 30})
    selected = None
    selected_logs = None
    for candidate in candidates:
        logs = execute(_POST_LOG_MODEL, "search_read", [[
            ["finance_type", "=", "fin"], ["move_id", "=", str(candidate["id"])],
            ["post_type", "=", "post"], ["function_name", "=", "action_post"],
        ]], {"fields": ["move_id", "move_number", "function_name", "post_type", "finance_type", "create_date"],
            "order": "create_date desc", "limit": 5})
        if logs:
            selected, selected_logs = candidate, logs
            break
    if selected is None:
        pytest.skip("当前岗位没有可关联登账日志的已登账凭证样本")

    # 必须存在另一已配置岗位且该岗位不在凭证公司授权范围内，才验证未授权数据隔离。
    role_names = [name for name in e2e_context.roles if name != e2e_case.role]
    unauthorized_role = None
    for role_name in role_names:
        other_uid, other_execute = odoo_rpc(role_name, retry=False)
        other_user, = other_execute("res.users", "read", [[other_uid]], {"fields": ["company_id", "company_ids"]})
        if company_id not in set(other_user["company_ids"]):
            unauthorized_role = role_name
            break
    if unauthorized_role is None:
        pytest.skip("环境未配置公司范围之外的第二个岗位，无法验证未授权凭证不可见")

    # 检查关键元数据的存在性和状态关联，只比较布尔结果以避免暴露人员姓名及凭证号。
    audit_fields_match = (
        selected["state"] == "posted"
        and bool(selected.get("create_uid"))
        and bool(selected.get("create_date"))
        and bool(selected.get("auditor_id"))
        and bool(selected.get("signatory_id"))
        and bool(selected.get("post_employee_id"))
        and bool(selected.get("period_id"))
        and bool(selected.get("journal_id"))
        and all(log["move_id"] == str(selected["id"])
                and log["finance_type"] == "fin"
                and log["post_type"] == "post"
                and log["function_name"] == "action_post"
                and bool(log.get("create_date"))
                for log in selected_logs)
    )

    # 新版页面调用专用查询接口，旧版表单直接读取 account.move；统一比较状态和审计人员编号。
    if new_interface:
        page_data = execute(_NEW_FORM_MODEL, "open_new_account_move_form", [selected["id"], "financial"], {})
        interface_matches = (
            page_data.get("financial_id") == selected["id"]
            and page_data.get("state") == selected["state"]
            and _many2one_id(page_data.get("period_id")) == _many2one_id(selected.get("period_id"))
            and _many2one_id(page_data.get("auditor_id")) == _many2one_id(selected.get("auditor_id"))
            and _many2one_id(page_data.get("sign_employee_id")) == _many2one_id(selected.get("signatory_id"))
            and _many2one_id(page_data.get("post_employee_id")) == _many2one_id(selected.get("post_employee_id"))
        )
    else:
        old_form_move, = execute(_MOVE_MODEL, "read", [[selected["id"]]], {
            "fields": ["company_id", "state", "period_id", "auditor_id", "signatory_id", "post_employee_id"],
        })
        interface_matches = (
            old_form_move["company_id"][0] == company_id
            and old_form_move["state"] == selected["state"]
            and _many2one_id(old_form_move.get("period_id")) == _many2one_id(selected.get("period_id"))
            and _many2one_id(old_form_move.get("auditor_id")) == _many2one_id(selected.get("auditor_id"))
            and _many2one_id(old_form_move.get("signatory_id")) == _many2one_id(selected.get("signatory_id"))
            and _many2one_id(old_form_move.get("post_employee_id")) == _many2one_id(selected.get("post_employee_id"))
        )

    # 未授权岗位的 search_count 使用记录主键限定，不回读任何凭证字段或附件数据。
    other_uid, other_execute = odoo_rpc(unauthorized_role, retry=False)
    visible_to_unauthorized_role = other_execute(_MOVE_MODEL, "search_count", [[
        ["id", "=", selected["id"]], ["company_id", "=", company_id],
    ]], {}) > 0

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        """记录结构化断言，并与冻结用例中的预期结果逐项比对。"""
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    verify("posted_voucher_has_consistent_audit_trail", audit_fields_match)
    verify("interface_displays_recorded_audit_metadata", interface_matches)
    verify("unauthorized_role_cannot_read_voucher", not visible_to_unauthorized_role)
