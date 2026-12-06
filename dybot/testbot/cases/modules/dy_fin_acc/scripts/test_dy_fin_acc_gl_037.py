"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


_REPORTS = (
    ("财务", "dy.fin.account.balance.report", "dy_fin_acc"),
    ("预算", "dy.fin.budget.account.balance.report", "dy_fin_gaap"),
)


@pytest.mark.case("GL-037")
def test_financial_and_budget_reports_respect_company_scope(
    e2e_case, odoo_rpc, record_assertion,
):
    """分别运行财务及预算余额表，核对可选组织和查询结果的公司范围。"""
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "company_ids", "lang"]})
    main_company_id = user["company_id"][0]
    user_company_ids = set(user["company_ids"])

    # 本标准用例只适用于多组织环境；单公司账套无法验证组织间隔离。
    child_companies = execute("res.company", "search", [["id", "child_of", main_company_id]], {})
    if len(child_companies) < 2:
        pytest.skip("当前主公司组织树不足两个公司，无法验证多组织隔离")

    company_by_report = {}
    for label, model, module in _REPORTS:
        # 财务和预算报表都必须安装，缺少任一模块时不把部分覆盖标记为通过。
        installed = execute("ir.module.module", "search_count", [[
            ["name", "=", module], ["state", "=", "installed"],
        ]], {})
        if not installed:
            pytest.skip(f"当前账套未安装{label}会计模块")
        model_exists = execute("ir.model", "search_count", [[("model", "=", model)]], {})
        if not model_exists:
            pytest.skip(f"当前账套未启用{label}科目余额表")

        # 用模型实际授权方法作为权限口径，再与向导计算字段中的可选范围交叉核验。
        allowed_by_model = set(execute(model, "get_allow_company_list", [], {}))
        expected_allowed = user_company_ids.intersection(child_companies)
        wizard_id = execute(model, "create", [{}], {"context": {"lang": user["lang"] or "zh_CN"}})
        try:
            wizard, = execute(model, "read", [[wizard_id]], {"fields": ["company_id", "company_ids"]})
            selectable = set(wizard["company_ids"])
            assert allowed_by_model == expected_allowed, f"{label}报表授权公司口径与用户组织权限不一致"
            assert selectable == allowed_by_model, f"{label}报表向导可选公司超出授权范围"
            company_by_report[label] = (model, selectable)
        finally:
            assert execute(model, "unlink", [[wizard_id]], {}), f"{label}报表临时向导未清理"

    # 选取当前主公司及一个其他授权公司；同时要求存在未授权的同树公司作为隔离对照。
    financial_allowed = company_by_report["财务"][1]
    budget_allowed = company_by_report["预算"][1]
    common_allowed = financial_allowed.intersection(budget_allowed)
    secondary_company_id = next((company_id for company_id in sorted(common_allowed)
                                 if company_id != main_company_id), None)
    unauthorized_company_id = next((company_id for company_id in child_companies
                                    if company_id not in common_allowed), None)
    if secondary_company_id is None or unauthorized_company_id is None:
        pytest.skip("当前用户缺少第二个共同授权公司或同组织树未授权公司，无法完成隔离对照")

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        """记录结构化证据，并与冻结用例的预期值逐项比对。"""
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    # 只有两个报表均具备授权、未授权和第二组织样本后，才核验完整结构化断言。
    verify(
        "company_choices_match_authorized_scope",
        all(unauthorized_company_id not in selectable and secondary_company_id in selectable
            for _, selectable in company_by_report.values()),
    )

    all_report_lines_match = True
    queried_company_ids = {label: [] for label, _, _ in _REPORTS}
    for label, model, _module in _REPORTS:
        # 同一报表分别查询两个授权组织，验证向导参数和实际返回科目均属于所选公司。
        for selected_company_id in (main_company_id, secondary_company_id):
            if selected_company_id not in company_by_report[label][1]:
                pytest.skip(f"{label}科目余额表未同时授权主公司和对照公司")
            periods = execute("dy.fin.account.period", "search", [[
                ["company_id", "=", selected_company_id], ["special", "=", False],
                ["state", "in", ["open", "done"]],
            ]], {"order": "order_sequence desc", "limit": 1})
            if not periods:
                pytest.skip(f"{label}对照公司没有可查询的常规会计期间")

            options = {"context": {"lang": user["lang"] or "zh_CN"}}
            wizard_id = execute(model, "create", [{
                "company_id": selected_company_id,
                "period_from_id": periods[0],
                "period_to_id": periods[0],
                "include_inactive_account": True,
                "include_unposted_entries": True,
                "detail_account": True,
                "range_of_display": "journal_with_accrual_amount_cumulative",
            }], options)
            try:
                action = execute(model, "open_report", [[wizard_id]], options)
            finally:
                assert execute(model, "unlink", [[wizard_id]], options), f"{label}查询向导未清理"

            assert action.get("type") == "ir.actions.dy.report", f"{label}余额表未返回报表动作"
            context = action.get("context", {})
            assert context.get("data", {}).get("company_id") == selected_company_id, \
                f"{label}报表上下文未保留所选公司"
            queried_company_ids[label].append(context["data"]["company_id"])
            account_ids = [line["account_id"] for line in context.get("lines", []) if line.get("account_id")]
            if not account_ids:
                pytest.skip(f"{label}所选组织没有可核验的余额表科目明细")
            account_companies = execute("account.account", "read", [account_ids], {"fields": ["company_id"]}) \
                if account_ids else []
            scope_matches = (
                len(account_companies) == len(account_ids)
                and all(row["company_id"] and row["company_id"][0] == selected_company_id
                        for row in account_companies)
            )
            all_report_lines_match &= scope_matches

    verify("report_lines_match_selected_company", all_report_lines_match)
    verify(
        "switching_company_updates_report_scope",
        all(company_ids == [main_company_id, secondary_company_id]
            for company_ids in queried_company_ids.values()),
    )
