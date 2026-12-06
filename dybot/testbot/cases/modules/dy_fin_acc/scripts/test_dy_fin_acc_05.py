"""总账标准用例的 Testbot 独立 pytest 脚本。"""

from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import parse_qs, urlsplit

import pytest
from defusedxml import ElementTree


@pytest.mark.case("GL-027")
def test_manual_bank_reconciliation_matches_cancels_and_cleans_rows(
    e2e_case, feature_gate, odoo_rpc, record_assertion,
):
    """验证银行流水多对一手工匹配、金额差异拦截、撤销匹配和测试行清理。"""
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-027"
    feature_gate.require(
        "dy_fin_acc.bank_reconciliation",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    statements = execute("dy.fin.acc.bank.reconciliation", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"],
    ]], {"fields": ["account_period_id"], "limit": 100, "order": "id desc"})
    statement = None
    for candidate in statements:
        bank_lines = execute("dy.fin.acc.reconciliation.area", "search", [[
            ["reconciliation_bank_id", "=", candidate["id"]], ["period_mark", "=", "current"],
        ]], {})
        journal_lines = execute("dy.fin.acc.general.ledger.journal", "search", [[
            ["reconciliation_journal_id", "=", candidate["id"]], ["period_mark", "=", "current"],
        ]], {})
        if not bank_lines and not journal_lines and candidate.get("account_period_id"):
            statement = candidate
            break
    if not statement:
        pytest.skip("当前公司没有当期银行行和总账行均为空的开放对账单")

    statement_id = statement["id"]
    period_id = statement["account_period_id"][0]
    period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["date_from"]})
    token = uuid.uuid4().hex[:14]
    bank_model = "dy.fin.acc.reconciliation.area"
    journal_model = "dy.fin.acc.general.ledger.journal"
    wizard_model = "dy.fin.acc.manual.cancel.bank"
    bank_reference_domain = [["reconciliation_bank_id", "=", statement_id],
                             ["bank_receipt_number", "ilike", f"E2EGL027{token}"]]
    journal_reference_domain = [["reconciliation_journal_id", "=", statement_id],
                                ["journal_entry_number", "ilike", f"E2EGL027{token}"]]
    if execute(bank_model, "search_count", [bank_reference_domain], {}) or execute(
        journal_model, "search_count", [journal_reference_domain], {}
    ):
        pytest.skip("本次银行对账测试编号已存在")

    created_bank_ids = set()
    created_journal_ids = set()
    created_wizard_ids = set()
    matched = False
    mismatch_rejected = False
    cancelled = False
    cleanup_ok = False

    def create_scenario(suffix, bank_credits, journal_debit):
        """创建只属于本次运行的当期银行行、总账行及手工匹配向导。"""
        wizard_id = execute(wizard_model, "create", [{}], {})
        created_wizard_ids.add(wizard_id)
        bank_ids = []
        for index, amount in enumerate(bank_credits, 1):
            bank_ids.append(execute(bank_model, "create", [{
                "reconciliation_bank_id": statement_id,
                "manual_cancel_bank_id": wizard_id,
                "line_number": index,
                "is_flag": True,
                "bank_receipt_date": period["date_from"],
                "bank_receipt_number": f"E2EGL027{token}{suffix}{index}",
                "credit": amount,
                "debit": 0.0,
                "name": f"E2E 手工对账 {token} {suffix}",
                "period_mark": "current",
            }], {}))
        journal_id = execute(journal_model, "create", [{
            "reconciliation_journal_id": statement_id,
            "manual_cancel_bank_id": wizard_id,
            "line_number": 1,
            "is_flag": True,
            "journal_entry_date": period["date_from"],
            "bank_statement_date": period["date_from"],
            "journal_entry_number": f"E2EGL027{token}{suffix}",
            "bank_statement_number": f"E2EGL027{token}{suffix}",
            "debit": journal_debit,
            "credit": 0.0,
            "name": f"E2E 手工对账 {token} {suffix}",
            "period_mark": "current",
        }], {})
        created_bank_ids.update(bank_ids)
        created_journal_ids.add(journal_id)
        return wizard_id, bank_ids, journal_id

    def remove_scenario(wizard_id, bank_ids, journal_id):
        """仅删除本次创建并传入的对账行和手工向导。"""
        if bank_ids:
            execute(bank_model, "unlink", [bank_ids], {})
            created_bank_ids.difference_update(bank_ids)
        if journal_id:
            execute(journal_model, "unlink", [[journal_id]], {})
            created_journal_ids.discard(journal_id)
        if wizard_id and execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
            execute(wizard_model, "unlink", [[wizard_id]], {})

    try:
        wizard_id, bank_ids, journal_id = create_scenario("M", [4.0, 6.0], 10.0)
        execute(wizard_model, "manual_reconciliation", [[wizard_id]], {})
        bank_rows = execute(bank_model, "read", [bank_ids], {
            "fields": ["reconciliation_mark", "reconciliation_method", "is_flag"],
        })
        journal_row, = execute(journal_model, "read", [[journal_id]], {
            "fields": ["reconciliation_mark", "reconciliation_method", "is_flag"],
        })
        marks = {row["reconciliation_mark"] for row in bank_rows + [journal_row]}
        matched = (
            len(marks) == 1 and bool(next(iter(marks)))
            and all(row["reconciliation_method"] == "manual_recon" and row["is_flag"] for row in bank_rows)
            and journal_row["reconciliation_method"] == "manual_recon" and journal_row["is_flag"]
        )
        try:
            execute(wizard_model, "cancel_reconciliation", [[wizard_id]], {})
        except OdooRPCError:
            cancelled = False
        else:
            bank_after_cancel = execute(bank_model, "read", [bank_ids], {
                "fields": ["reconciliation_mark", "reconciliation_method", "is_flag"],
            })
            journal_after_cancel, = execute(journal_model, "read", [[journal_id]], {
                "fields": ["reconciliation_mark", "reconciliation_method", "is_flag"],
            })
            cancelled = all(
                not row["reconciliation_mark"] and not row["reconciliation_method"] and not row["is_flag"]
                for row in bank_after_cancel + [journal_after_cancel]
            )
        remove_scenario(wizard_id, bank_ids, journal_id)

        mismatch_wizard_id, mismatch_bank_ids, mismatch_journal_id = create_scenario("D", [10.0], 9.0)
        try:
            execute(wizard_model, "manual_reconciliation", [[mismatch_wizard_id]], {})
        except OdooRPCError as error:
            mismatch_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and str(error.odoo_message).strip() in {
                    "Money is unequal.",
                    "请检查选择的记录金额是否相等。",
                }
            )
        remove_scenario(mismatch_wizard_id, mismatch_bank_ids, mismatch_journal_id)
    finally:
        owned_bank_ids = execute(bank_model, "search", [bank_reference_domain], {})
        owned_journal_ids = execute(journal_model, "search", [journal_reference_domain], {})
        owned_wizard_ids = set(created_wizard_ids)
        if owned_bank_ids:
            bank_rows = execute(bank_model, "read", [owned_bank_ids], {"fields": ["manual_cancel_bank_id"]})
            owned_wizard_ids.update(row["manual_cancel_bank_id"][0] for row in bank_rows
                                    if row.get("manual_cancel_bank_id"))
        if owned_journal_ids:
            journal_rows = execute(journal_model, "read", [owned_journal_ids], {"fields": ["manual_cancel_bank_id"]})
            owned_wizard_ids.update(row["manual_cancel_bank_id"][0] for row in journal_rows
                                    if row.get("manual_cancel_bank_id"))
        if owned_bank_ids:
            execute(bank_model, "unlink", [owned_bank_ids], {})
        if owned_journal_ids:
            execute(journal_model, "unlink", [owned_journal_ids], {})
        for wizard_id in owned_wizard_ids:
            if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
                execute(wizard_model, "unlink", [[wizard_id]], {})
        cleanup_ok = (
            execute(bank_model, "search_count", [bank_reference_domain], {}) == 0
            and execute(journal_model, "search_count", [journal_reference_domain], {}) == 0
            and all(execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
                    for wizard_id in owned_wizard_ids)
        )

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("manual_many_to_one_match_shares_one_mark", matched),
        ("unequal_manual_match_is_rejected", mismatch_rejected),
        ("cancel_reconciliation_clears_test_match", cancelled),
        ("test_reconciliation_rows_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.case("GL-034")
def test_financial_statements_use_selected_company_and_period(
    e2e_case, feature_gate, odoo_rpc, odoo_page, e2e_context, record_assertion,
):
    """按当前岗位可见的公司和期间运行资产负债表、利润表并核对报表上下文。"""
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id, company_name = user["company_id"]
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["special", "=", False], ["state", "in", ["open", "done"]],
    ]], {"fields": ["name", "date_from", "date_to", "fiscal_year_id", "order_sequence"],
        "order": "order_sequence desc", "limit": 1})
    if not periods:
        pytest.skip("当前公司没有可用于财务报表查询的常规期间")
    period = periods[0]
    period_id = period["id"]
    reports = execute("dy.base.ureport.config", "search_read", [[
        ["active_flag", "=", True], ["report_type.code", "in", ["BS", "PL"]],
    ]], {"fields": ["code", "report_type", "report_design_type"], "order": "id",
         "context": {"company_filter": company_id}})
    type_ids = sorted({report["report_type"][0] for report in reports if report.get("report_type")})
    report_types = execute("dy.base.lookup.value", "read", [type_ids], {"fields": ["code"]}) if type_ids else []
    type_codes = {item["id"]: item["code"] for item in report_types}
    by_type = {type_codes[report["report_type"][0]]: report for report in reports
               if report.get("report_type") and report["report_type"][0] in type_codes}
    if not {"BS", "PL"}.issubset(by_type):
        pytest.skip("当前环境未同时配置启用的资产负债表和利润表模板")

    feature_gate.require(
        "dy_fin_acc.financial_statement_report_actions",
        lambda run: all(run("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", action_id],
        ]], {}) > 0 for action_id in ("dy_fin_balance_sheet_para_action", "dy_fin_acc_profit_sheet_report_action")),
        "当前项目未同时启用资产负债表和利润表参数界面",
    )
    page = odoo_page(e2e_case.role)
    definitions = (
        ("BS", "dy.fin.acc.balance.sheet.para", {"company_id": company_id, "period_id": period_id,
         "report_id": by_type["BS"]["id"], "target_move": "posted"},
         "balance_sheet_uses_selected_company_and_period"),
        ("PL", "dy.fin.acc.profit.sheet.report", {"company_id": company_id, "period_id": period_id,
         "report_id": by_type["PL"]["id"], "target_move": "posted"},
         "profit_statement_uses_selected_company_and_period"),
    )
    for report_type, model, values, assertion_id in definitions:
        wizard_id = execute(model, "create", [values], {})
        try:
            action = execute(model, "open_report", [[wizard_id]], {})
        finally:
            assert execute(model, "unlink", [[wizard_id]], {}), f"{report_type} 报表临时参数未清理"
        report = by_type[report_type]
        url = action.get("url", "") if isinstance(action, dict) else ""
        # UReport 链接携带参数；SmartBI 链接使用参数键名，两类模板均需回显公司与期间。
        query = parse_qs(urlsplit(url).query)
        company_values = (query.get("p_company_id", []) + query.get("param.p_company_id", [])
                          + query.get("paramDisplay.p_company_id", []))
        period_ids = query.get("p_period_id", []) + query.get("param.p_period_id", [])
        period_values = query.get("p_period_name", []) + query.get("paramDisplay.p_period_id", [])
        expected_period_label = period["date_to"] if report_type == "BS" else period["name"]
        context_matches = (
            action.get("type") == "ir.actions.dy.report.url"
            and action.get("target") == "new"
            and bool(url)
            and str(company_id) in company_values
            and str(period_id) in period_ids
            and expected_period_label in period_values
            and (report["code"] in url or report["report_design_type"] == "ureport")
        )
        if context_matches and report["report_design_type"] == "ureport":
            response = page.goto(f"{e2e_context.base_url}{url}", wait_until="domcontentloaded")
            body = page.locator("body").inner_text(timeout=15000) if response and response.ok else ""
            context_matches = bool(body) and company_name in body
        record_assertion(assertion_id, context_matches)
        assert context_matches, f"{report_type} 报表未按选定公司和期间返回结果"


@pytest.mark.case("GL-035")
def test_cash_flow_details_trace_to_vouchers_and_report_period(
    e2e_case, feature_gate, odoo_rpc, odoo_page, e2e_context, record_assertion,
):
    """只读抽查已收集现金流明细的凭证来源，并核对现金流量表查询参数。"""
    feature_gate.require(
        "dy_fin_acc.cash_flow_data_collection_and_report_actions",
        lambda run: all(run("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", action_id],
        ]], {}) > 0 for action_id in (
            "dy_fin_account_cash_flow_data_collection_action", "dy_fin_cash_flow_sheet_report_action",
        )),
        "当前项目未同时启用现金流量明细收集和现金流量表",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id, company_name = user["company_id"]
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["special", "=", False], ["state", "in", ["open", "done"]],
    ]], {"fields": ["name", "date_from", "date_to", "fiscal_year_id", "order_sequence", "sequence"],
        "order": "order_sequence desc", "limit": 20})
    if not periods:
        pytest.skip("当前公司没有可用于现金流量表查询的常规期间")

    sample = None
    for period in periods:
        details = execute("dy.fin.account.cash.flow.detail.statement", "search_read", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]], ["move_line_id", "!=", False],
        ]], {"fields": ["move_line_id", "company_id", "period_id", "cash_flow_statement_entry_id",
                       "account_id", "debit", "credit", "journal_entry_number_id"],
            "order": "id", "limit": 50})
        if details:
            sample = period, details
            break
    if not sample:
        pytest.skip("当前公司近期期间没有可追溯到凭证行的已收集现金流明细")

    period, details = sample
    source_ids = sorted({item["move_line_id"][0] for item in details if item.get("move_line_id")})
    source_lines = execute("account.move.line", "read", [source_ids], {
        "fields": ["company_id", "period_id", "account_id", "debit", "credit", "move_id"],
    })
    source_by_id = {line["id"]: line for line in source_lines}
    details_match = len(source_by_id) == len(source_ids) and all(
        item["move_line_id"][0] in source_by_id
        and item["company_id"][0] == company_id
        and item["period_id"][0] == period["id"]
        and item["company_id"][0] == source_by_id[item["move_line_id"][0]]["company_id"][0]
        and item["period_id"][0] == source_by_id[item["move_line_id"][0]]["period_id"][0]
        and item["account_id"][0] == source_by_id[item["move_line_id"][0]]["account_id"][0]
        and Decimal(str(item["debit"] or 0)) == Decimal(str(source_by_id[item["move_line_id"][0]]["debit"] or 0))
        and Decimal(str(item["credit"] or 0)) == Decimal(str(source_by_id[item["move_line_id"][0]]["credit"] or 0))
        and item["journal_entry_number_id"][0] == source_by_id[item["move_line_id"][0]]["move_id"][0]
        for item in details
    )
    record_assertion("cash_flow_detail_records_trace_to_vouchers", details_match)
    assert details_match, "现金流明细样本与来源凭证行不一致"

    reports = execute("dy.base.ureport.config", "search_read", [[
        ["active_flag", "=", True], ["report_type.code", "=", "CF"],
    ]], {"fields": ["code", "report_type", "report_design_type"], "order": "id",
         "context": {"company_filter": company_id}, "limit": 1})
    if not reports:
        pytest.skip("当前公司未配置启用的现金流量表模板")
    report = reports[0]
    wizard_model = "dy.fin.cash.flow.sheet.report"
    wizard_id = execute(wizard_model, "create", [{
        "company_id": company_id, "period_id": period["id"], "report_id": report["id"],
    }], {})
    try:
        action = execute(wizard_model, "open_report", [[wizard_id]], {})
    finally:
        assert execute(wizard_model, "unlink", [[wizard_id]], {}), "现金流量表临时参数未清理"
    url = action.get("url", "") if isinstance(action, dict) else ""
    query = parse_qs(urlsplit(url).query)
    company_values = (query.get("p_company_id", []) + query.get("param.p_company_id", [])
                      + query.get("paramDisplay.p_company_id", []))
    period_values = query.get("p_period_id", []) + query.get("param.p_period_id", [])
    names = query.get("p_period_name", []) + query.get("paramDisplay.p_period_id", [])
    report_matches = (
        action.get("type") == "ir.actions.dy.report.url"
        and action.get("target") == "new"
        and str(company_id) in company_values
        and str(period["id"]) in period_values
        and period["name"] in names
    )
    if report_matches and report["report_design_type"] == "ureport":
        page = odoo_page(e2e_case.role)
        response = page.goto(f"{e2e_context.base_url}{url}", wait_until="domcontentloaded")
        body = page.locator("body").inner_text(timeout=15000) if response and response.ok else ""
        report_matches = bool(body) and company_name in body
    record_assertion("cash_flow_report_uses_selected_company_and_period", report_matches)
    assert report_matches, "现金流量表未按选定公司和期间返回结果"


_RECON_MODEL = "dy.fin.acc.bank.reconciliation"
_REPORT_NAME = "dy_fin_acc.bank_recon_statement_report"


def _read_reconciliation_lines(execute, statement):
    """按对账单绑定行取数，保留上期带入的未达项。"""
    fields = ["debit", "credit", "reconciliation_mark", "reconciliation_method"]
    sides = (
        ("dy.fin.acc.reconciliation.area", "recon_statement_bank_ids"),
        ("dy.fin.acc.general.ledger.journal", "recon_statement_journal_ids"),
    )
    result = []
    for model, relation in sides:
        ids = statement[relation]
        rows = execute(model, "read", [ids], {"fields": fields}) if ids else []
        assert {row["id"] for row in rows} == set(ids), "当前岗位未能读取全部关联对账行"
        result.append(rows)
    return result


def _is_matched(line):
    # 报表只有在对账标识及匹配方式均存在时才排除该流水。
    return bool(line["reconciliation_mark"] and line["reconciliation_method"])


def _reconciliation_amounts(statement, bank_rows, journal_rows):
    """以原始流水复算四行两列，顺序为账面、银行。"""
    def amount(value):
        return Decimal(str(value or 0))

    def unmatched_total(rows, field):
        return sum((amount(row[field]) for row in rows if not _is_matched(row)), Decimal(0))

    before_book = amount(statement["right_closing_balance"])
    before_bank = amount(statement["left_closing_balance"])
    book_add, book_subtract = (unmatched_total(bank_rows, field) for field in ("credit", "debit"))
    bank_add, bank_subtract = (unmatched_total(journal_rows, field) for field in ("debit", "credit"))
    return [
        (before_book, before_bank),
        (book_add, bank_add),
        (book_subtract, bank_subtract),
        (before_book + book_add - book_subtract, before_bank + bank_add - bank_subtract),
    ]


@pytest.mark.case("GL-028")
def test_bank_reconciliation_report(e2e_case, e2e_context, feature_gate, odoo_rpc, odoo_page, record_assertion):
    """从实际调节表取证；公司、银行和期间均来自当前岗位可见数据。"""
    feature_gate.require(
        "dy_fin_acc.action_report_bank_recon_statement",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "action_report_bank_recon_statement"],
        ]], {}) > 0,
        "当前账套没有启用银行余额调节表",
    )
    uid, execute = odoo_rpc(e2e_case.role)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    fields = ["bank_name_id", "account_period_id", "left_closing_balance", "right_closing_balance",
              "recon_statement_bank_ids", "recon_statement_journal_ids"]
    domain = [["company_id", "=", company_id], ["state", "=", "closed"], ["bank_name_id", "!=", False],
              ["account_period_id", "!=", False]]
    candidates = execute(_RECON_MODEL, "search_read", [domain], {"fields": fields, "order": "id desc", "limit": 20})
    if not candidates:
        pytest.skip("当前公司没有可读的已关闭银行对账单")
    # 优先选择同时有匹配和未匹配金额的样本，防止只用全零报表通过勾稽检查。
    for statement in candidates:
        bank_rows, journal_rows = _read_reconciliation_lines(execute, statement)
        statuses = {_is_matched(row) for row in [*bank_rows, *journal_rows] if row["debit"] or row["credit"]}
        if statuses == {True, False}:
            break
    else:
        pytest.skip("最近已关闭的对账单中缺少同时有非零已匹配和未匹配流水的样本")

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    bank_id = statement["bank_name_id"][0]
    bank, = execute("res.partner.bank", "read", [[bank_id]], {"fields": ["acc_number"]})
    scoped = [*domain, ["bank_name_id", "=", bank_id]]
    period_ids = [statement["account_period_id"][0]]
    other = execute(_RECON_MODEL, "search_read", [[*scoped, ["account_period_id", "!=", period_ids[0]]]],
                    {"fields": ["account_period_id"], "order": "id desc", "limit": 1})
    if other:
        period_ids.append(other[0]["account_period_id"][0])

    page = odoo_page(e2e_case.role)
    report_url = f"{e2e_context.base_url}/report/html/{_REPORT_NAME}"

    def render(ids):
        # 使用实际 QWeb 报表的 HTML 入口核对表格，无需下载文件，也不新建对账记录。
        suffix = "/" + ",".join(map(str, ids)) if ids else ""
        response = page.goto(report_url + suffix, wait_until="domcontentloaded")
        assert response is not None and response.ok and response.url.split("?")[0] == report_url + suffix, "报表未成功加载"
        # 先识别 QWeb 外框，避免把错误页或登录页误判成无数据报表。
        report_body = page.locator("#wrapwrap > main")
        assert report_body.count() == 1, "页面不是标准 QWeb 报表"
        return report_body.locator("div.page > table.table")

    scope_matches = True
    raw_amounts = []
    for period_id in period_ids:
        selected = execute(_RECON_MODEL, "search_read", [[*scoped, ["account_period_id", "=", period_id]]],
                           {"fields": ["account_period_id"], "order": "id"})
        tables = render([row["id"] for row in selected])
        selected_ids = [row["id"] for row in selected]
        scope_matches &= bool(selected) and tables.count() == len(selected)
        for i, row in enumerate(selected[:tables.count()]):
            # 期间和账户在表头各自的内层 span，按值检查可避开界面翻译差异。
            header_values = tables.nth(i).locator("thead td span span").all_text_contents()
            scope_matches &= (row["account_period_id"][0] == period_id
                              and row["account_period_id"][1] in header_values and bank["acc_number"] in header_values)
        if period_id == period_ids[0]:
            assert statement["id"] in selected_ids, "选定期间未返回本次用于复算的对账单"
            position = selected_ids.index(statement["id"])
            assert position < tables.count(), "报表缺少对应期间的对账单表格"
            cells = tables.nth(position).locator("tbody tr")
            assert cells.count() >= 4, "调节表缺少余额或未达项行"
            for index in range(4):
                row = cells.nth(index).locator("td")
                raw_amounts.append(tuple(Decimal(row.nth(col).inner_text().strip().replace(",", "")) for col in (1, 3)))

    # 财务报表保留两位小数；不把银行账号或余额写进运行证据。
    calculated = _reconciliation_amounts(statement, bank_rows, journal_rows)
    rounded = [tuple(Decimal(f"{value:.2f}") for value in pair) for pair in calculated]
    verify("unmatched_flows_and_adjusted_balances_match", raw_amounts == rounded)
    if other:
        verify("report_matches_selected_period", scope_matches)
    else:
        assert scope_matches, "报表未显示所选账户或期间"

    # 无匹配的期间查询不替换成未过滤数据；空记录集渲染不应出现任何对账单表格。
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["special", "=", False],
    ]], {})
    existing_periods = execute(_RECON_MODEL, "read_group", [scoped, ["account_period_id"], ["account_period_id"]], {})
    used = {row["account_period_id"][0] for row in existing_periods if row["account_period_id"]}
    empty_period = next((period for period in periods if period not in used), None)
    if empty_period is not None:
        empty_ids = execute(_RECON_MODEL, "search", [[*scoped, ["account_period_id", "=", empty_period]]], {})
        verify("empty_period_selection_has_no_report_rows", not empty_ids and render(empty_ids).count() == 0)
    if not other or empty_period is None:
        pytest.skip("当前账户缺少另一有数据期间或无数据期间，无法完整验证筛选及空结果")


_BALANCE_WIZARD = "dy.fin.account.balance.report"
_BALANCE_COLUMNS = ("open_bal_debit", "open_bal_credit", "current_debit", "current_credit",
                    "close_bal_debit", "close_bal_credit")
_ZERO_PAIR = (Decimal(0), Decimal(0))


def _read_amount_groups(execute, model, domain, debit, credit):
    """按科目汇总原始来源，空科目不进入财务科目报表。"""
    # 凭证行重写了 read_group，会给 orderby 拼接科目排序，不能传默认的 False。
    groups = execute(model, "read_group", [domain, ["account_id", debit, credit], ["account_id"]],
                     {"orderby": "account_id"})
    return {row["account_id"][0]: (Decimal(str(row[debit] or 0)), Decimal(str(row[credit] or 0)))
            for row in groups if row["account_id"]}


def _balance_columns(opening, movement, direction):
    """按维护方向显示余额；反向余额仍在该方向列显示负数。"""
    def directed(net):
        if direction == "debit" or (not direction and net > 0):
            return net, Decimal(0)
        if direction == "credit" or (not direction and net < 0):
            return Decimal(0), -net
        return _ZERO_PAIR

    start = opening[0] - opening[1]
    end = start + movement[0] - movement[1]
    return tuple(Decimal(f"{value:.2f}") for value in (*directed(start), *movement, *directed(end)))


def _report_amounts(row):
    # 自定义报表用空字符串表示零，千分位仅是显示格式。
    return tuple(Decimal(str(row[field] or 0).replace(",", "")) for field in _BALANCE_COLUMNS)


@pytest.mark.case("GL-029")
def test_financial_account_balance_report(e2e_case, feature_gate, odoo_rpc, record_assertion):
    """调用财务科目余额表的原生查询动作，核对本位币口径、层级和试算平衡。"""
    feature_gate.require(
        "dy_fin_acc.dy_fin_account_move_balance_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "dy_fin_account_move_balance_report_action"],
        ]], {}) > 0,
        "当前账套没有启用财务科目余额表",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "lang"]})
    company_id = user["company_id"][0]
    company_domain = [["company_id", "=", company_id]]
    defaults = execute(_BALANCE_WIZARD, "default_get", [["period_from_id"]], {})
    period_id = defaults.get("period_from_id")
    if not period_id:
        pytest.skip("当前公司没有可查询的常规会计期间")
    period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["order_sequence"]})
    same_order = execute("dy.fin.account.period", "search", [[
        *company_domain, ["state", "!=", "future"], ["order_sequence", "=", period["order_sequence"]],
    ]], {})
    if same_order != [period_id]:
        pytest.skip("期间排序值覆盖多个会计期间，须按项目结账期间口径准备独立样本")

    accounts = execute("account.account", "search_read", [[*company_domain, ["type", "in", ["other", "view"]]]], {
        "fields": ["type", "balance_direction", "parent_id"], "order": "code, id",
    })
    by_id = {account["id"]: account for account in accounts}
    leaf_ids = [account["id"] for account in accounts if account["type"] == "other"]
    if not leaf_ids:
        pytest.skip("当前公司没有可查询的末级科目")
    account_scope = [*company_domain, ["account_id", "in", leaf_ids]]
    current_scope = [*account_scope, ["period_id", "=", period_id]]
    # 期初基数来自余额底表；本期已登账发生额则直接从原始凭证行分组复算。
    opening = _read_amount_groups(execute, "dy.fin.account.balance.sheet", current_scope,
                                  "standard_open_debit", "standard_open_credit")
    posted = _read_amount_groups(execute, "account.move.line", [*current_scope, ["move_id.state", "=", "posted"]],
                                 "debit", "credit")
    if not any(debit or credit for debit, credit in posted.values()):
        pytest.skip("默认期间缺少非零已登账发生额")
    unposted_scope = [["move_id.state", "!=", "posted"], ["move_id.equal", "=", True]]
    pending = _read_amount_groups(execute, "account.move.line", [*current_scope, *unposted_scope], "debit", "credit")
    carry = _read_amount_groups(execute, "account.move.line", [
        *account_scope, *unposted_scope, ["period_id.state", "!=", "done"],
        ["period_id.order_sequence", "<", period["order_sequence"]],
    ], "debit", "credit")

    def combine(base, adjustment, account_id):
        return tuple(a + b for a, b in zip(base.get(account_id, _ZERO_PAIR), adjustment.get(account_id, _ZERO_PAIR)))

    def expected_rows(include_pending):
        rows = {}
        for account_id in leaf_ids:
            start = combine(opening, carry if include_pending else {}, account_id)
            movement = combine(posted, pending if include_pending else {}, account_id)
            # 本次不显示年初和本年累计，因此仅期初净额或本期发生额非零时有明细行。
            if start[0] != start[1] or any(movement):
                rows[account_id] = _balance_columns(start, movement, by_id[account_id]["balance_direction"])
        return rows

    def query(include_pending, *, account_id=False, detail=True):
        # 写入仅限本次临时查询向导，不创建凭证；用原生 open_report 获取页面消费的真实数据。
        options = {"context": {"lang": user["lang"] or "en_US"}}
        wizard_id = execute(_BALANCE_WIZARD, "create", [{
            "company_id": company_id, "period_from_id": period_id, "period_to_id": period_id,
            "currency_id": False, "detail_account": detail, "include_inactive_account": True,
            "include_unposted_entries": include_pending, "display_partner": False, "display_analytics_account": False,
            "show_beginning_balance": False, "show_year_accumulation": False,
            "range_of_display": "journal_with_accrual_amount_cumulative",
            "account_from_id": account_id, "account_to_id": account_id,
        }], options)
        try:
            action = execute(_BALANCE_WIZARD, "open_report", [[wizard_id]], options)
        finally:
            assert execute(_BALANCE_WIZARD, "unlink", [[wizard_id]], options), "科目余额表临时向导未清理"
        assert action["type"] == "ir.actions.dy.report" and action["tag"] == "dy_fin_balance_report_tag"
        context = action["context"]
        filters = context["data"]
        assert (filters["company_id"], filters["period_from_id"], filters["period_to_id"],
                filters["include_unposted_entries"]) == (company_id, period_id, period_id, include_pending)
        lines, totals = {}, []
        for row in context["lines"]:
            key = row["account_id"]
            if key:
                assert key not in lines, "未启用辅助维度时，每个科目只能有一行"
                lines[key] = _report_amounts(row)
            else:
                totals.append(_report_amounts(row))
        assert len(totals) == 1, "科目余额表须返回唯一合计行"
        return lines, totals[0]

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    booked_expected, all_expected = expected_rows(False), expected_rows(True)
    booked, booked_total = query(False)
    all_rows, all_total = query(True)
    verify("posted_amounts_and_directed_balances_match", booked == booked_expected)
    if all_expected != booked_expected:
        verify("unposted_adjustments_match", all_rows == all_expected and all_rows != booked)
    else:
        assert all_rows == all_expected, "没有未登账影响的样本不应因切换口径改变金额"

    def totals_match(rows, total):
        # 只累加末级科目，不把上级汇总重复计入；完整本位币范围的借贷发生额应平衡。
        sums = tuple(sum(column, Decimal(0)) for column in zip(*rows.values()))
        return total == sums and all(total[left] == total[left + 1] for left in (0, 2, 4))

    verify("trial_balance_and_totals_match", totals_match(booked, booked_total) and totals_match(all_rows, all_total))
    sample = next((key for key in booked if by_id[key]["parent_id"]
                   and by_id.get(by_id[key]["parent_id"][0], {}).get("type") == "view"), next(iter(booked)))
    focused, _ = query(False, account_id=sample)
    verify("report_respects_company_period_and_account", focused == {sample: booked_expected[sample]})

    # 同一科目范围改为显示层级，直接父级仅汇总该范围内的末级数据，按父级自己的余额方向显示。
    parent = by_id.get(by_id[sample]["parent_id"][0]) if by_id[sample]["parent_id"] else None
    if parent and parent["type"] == "view":
        hierarchy, _ = query(False, account_id=sample, detail=False)
        parent_amount = _balance_columns(opening.get(sample, _ZERO_PAIR), posted.get(sample, _ZERO_PAIR),
                                         parent["balance_direction"])
        verify("parent_account_rollup_matches", hierarchy.get(parent["id"]) == parent_amount
               and hierarchy.get(sample) == booked_expected[sample])
    if (all_expected == booked_expected or not parent or parent["type"] != "view"
            or not any(debit != credit for debit, credit in opening.values())):
        pytest.skip("当前期间缺少非零期初、可区分两种口径的未登账金额或父子科目样本")


_LEDGER_WIZARD = "dy.account.gl.detail.report"
_ITEM = "account.move.line"


def _ledger_decimal(value):
    return Decimal(str(value or 0).replace(",", ""))


def _ledger_amounts(row):
    return tuple(_ledger_decimal(row[field]) for field in ("debit", "credit"))


def _ledger_signed_balance(row):
    # 报表把余额绝对值和借／贷／平拆开，比较时先恢复带符号余额。
    direction = {"借": 1, "贷": -1, "平": 0}
    amount = _ledger_decimal(row["balance"])
    sign = direction[row["direction"]]
    assert amount >= 0 and (sign != 0 or amount == 0), "报表的余额方向与金额组合无效"
    return amount * sign


def _ledger_money(amount):
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@pytest.mark.case("GL-030")
def test_financial_ledger_and_voucher_drilldown(e2e_case, feature_gate, odoo_rpc, voucher_interface, record_assertion):
    """对照底表和原始分录验收两种账簿，实际执行穿透动作，不新增凭证。"""
    actions = ["dy_fin_acc_account_general_ledger_report_action", "dy_fin_acc_account_detail_report_action"]
    feature_gate.require(
        "dy_fin_acc.general_and_detail_ledger",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "in", actions],
        ]], {}) == len(actions),
        "当前账套没有启用总账及明细账入口",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "lang"]})
    company_id = user["company_id"][0]
    period_model = "dy.fin.account.period"
    company = [["company_id", "=", company_id]]
    defaults = execute(_LEDGER_WIZARD, "default_get", [["start_period_id"]], {})
    period_id = defaults.get("start_period_id")
    if not period_id:
        pytest.skip("当前公司没有可查询的常规会计期间")
    period, = execute(period_model, "read", [[period_id]], {"fields": ["order_sequence", "fiscal_year_id"]})
    order_sequence = period["order_sequence"]
    if execute(period_model, "search", [[*company, ["order_sequence", "=", order_sequence]]], {}) != [period_id]:
        pytest.skip("当前期间排序值不唯一，须准备独立期间样本")

    item_scope = [*company, ["move_id.state", "=", "posted"], ["move_id.equal", "=", True]]
    current_scope = [*item_scope, ["period_id", "=", period_id]]
    samples = execute(_ITEM, "search_read", [[*current_scope, ["account_id.active_flag", "=", True],
                                              ["account_id.type", "=", "other"]]], {
        "fields": ["account_id", "date", "analytic_id", "move_id"], "order": "id desc", "limit": 200,
    })
    grouped = {}
    for row in samples:
        grouped.setdefault(row["account_id"][0], []).append(row)
    suitable = [account_id for account_id, rows in grouped.items() if len({row["move_id"][0] for row in rows}) > 1]
    if not suitable:
        pytest.skip("默认期间未找到至少两张已登账凭证使用的同一有效末级科目")
    # 优先选择有辅助核算且跨日期的科目，便于同时验证日期筛选和穿透维度。
    account_id = max(suitable, key=lambda key: (
        len({row["date"] for row in grouped[key]}) > 1, any(row["analytic_id"] for row in grouped[key]),
    ))
    current_scope.append(["account_id", "=", account_id])
    fields = ["date", "number", "new_number", "line_number", "debit", "credit", "move_id", "analytic_id"]
    source = execute(_ITEM, "search_read", [current_scope], {"fields": fields, "order": "id asc"})
    assert len(source) >= 2, "筛选后的原始凭证明细不足两行"
    by_id = {row["id"]: row for row in source}
    opening = _read_amount_groups(execute, "dy.fin.account.balance.sheet", [
        *company, ["account_id", "=", account_id], ["period_id", "=", period_id],
    ], "standard_open_debit", "standard_open_credit").get(account_id, _ZERO_PAIR)
    opening_net = opening[0] - opening[1]
    movement = tuple(sum((_ledger_decimal(row[field]) for row in source), Decimal(0)) for field in ("debit", "credit"))
    ending = opening_net + movement[0] - movement[1]
    fiscal_id = period["fiscal_year_id"][0]
    fiscal, = execute("account.fiscal.year", "read", [[fiscal_id]], {"fields": ["date_from"]})
    year_totals = {}
    # 总账按财年 ID 取累计，明细账按财年起始日期取累计；分别复算，不拿一张报表当另一张的预期。
    for detail, year_filter in ((False, ["fiscal_year_id", "=", fiscal_id]),
                                (True, ["date_from", ">=", fiscal["date_from"]])):
        year_periods = execute(period_model, "search", [[
            *company, year_filter, ["order_sequence", "<=", order_sequence],
        ]], {})
        year_totals[detail] = _read_amount_groups(execute, _ITEM, [
            *item_scope, ["account_id", "=", account_id], ["period_id", "in", year_periods],
        ], "debit", "credit").get(account_id, _ZERO_PAIR)

    def report(detail):
        opts = {"context": {"lang": user["lang"] or "en_US", "no_range_of_display": detail}}
        # 只创建临时查询向导，不改期间和账簿；无论报表调用成功与否都清理。
        wizard_id = execute(_LEDGER_WIZARD, "create", [{
            "company_id": company_id, "start_period_id": period_id, "end_period_id": period_id,
            "currency_id": False, "account_from_id": account_id, "account_to_id": account_id,
            "detail_account": True, "include_inactive_account": False, "include_unposted_journal_items": False,
        }], opts)
        try:
            action = execute(_LEDGER_WIZARD, "open_report", [[wizard_id]], opts)
        finally:
            assert execute(_LEDGER_WIZARD, "unlink", [[wizard_id]], opts), "账簿临时向导未清理"
        tag = "dy_fin_acc_account_detail" if detail else "dy_fin_acc_account_gl_report"
        assert action["type"] == "ir.actions.dy.report" and action["tag"] == tag
        data = action["context"]["data"]
        assert (data["company_id"], data["period_from_id"], data["period_to_id"],
                data["include_unposted_journal_items"]) == (company_id, period_id, period_id, False)
        return action["context"]["lines"]

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    summary_labels = ["期初余额", "本期合计", "本年累计"]

    def scope_matches(rows):
        return all((row["account_id"], row["period_id"]) == (account_id, period_id) for row in rows)

    def summary_matches(rows, detail):
        expected_amounts = [_ZERO_PAIR, movement, year_totals[detail]]
        return ([row["abstract"] for row in rows] == summary_labels
                and [_ledger_amounts(row) for row in rows] == [tuple(map(_ledger_money, pair)) for pair in expected_amounts]
                and [_ledger_signed_balance(row) for row in rows] == list(map(_ledger_money, (opening_net, ending, ending))))

    general = report(False)
    verify("ledger_scope_and_amounts_match", scope_matches(general) and summary_matches(general, False))
    detail = report(True)
    entries = [row for row in detail if row["account_move_id"]]
    detail_ok = (scope_matches(detail) and detail[1:-2] == entries and len(entries) == len(by_id)
                 and {row["account_move_id"] for row in entries} == by_id.keys()
                 and summary_matches([row for row in detail if not row["account_move_id"]], True))
    # 产品保证按日期及凭证号顺序；同号多行没有规定次级顺序，按实际顺序逐行验证余额。
    if detail_ok:
        running = opening_net
        order = []
        for row in entries:
            original = by_id[row["account_move_id"]]
            debit, credit = _ledger_amounts(original)
            running += debit - credit
            order.append((original["date"], original["number"]))
            detail_ok &= (row["date"] == original["date"] and row["number"] == original["new_number"]
                          and _ledger_amounts(row) == (_ledger_money(debit), _ledger_money(credit))
                          and _ledger_signed_balance(row) == _ledger_money(running))
        detail_ok &= order == sorted(order)
    verify("detail_rows_sorted_and_balances_match", detail_ok)

    def list_options(action):
        assert (action["type"], action["res_model"], action["view_mode"]) == ("ir.actions.act_window", _ITEM, "tree")
        assert action["context"]["report_link"] is True
        return {"context": action["context"]}

    summary = general[1]
    from_total = execute(_LEDGER_WIZARD, "open_action_gl_from", [
        summary["account_id"], company_id, period_id, period_id, False, False, summary["period_id"], summary["abstract"], False,
    ], {})
    opts = list_options(from_total)
    view_id, view_type = from_total["views"][0]
    assert view_type == "list"
    view = execute(_ITEM, "fields_view_get", [], {**opts, "view_id": view_id, "view_type": "tree"})
    native_order = ElementTree.fromstring(view["arch"]).get("default_order")
    assert native_order == "period_id desc, date desc, number desc, line_number asc", "穿透列表默认排序与产品定义不符"
    # 按穿透列表默认顺序读两个不同页；ID 仅用于固定业务排序完全相同的并列行。
    order = native_order + ", id asc"
    scope = from_total["domain"]
    all_ids = execute(_ITEM, "search", [scope], {**opts, "order": order})
    ordered_source = sorted(source, key=lambda row: (
        -int(row["date"].replace("-", "")), -row["number"], row["line_number"], row["id"],
    ))
    pages = [execute(_ITEM, "search", [scope], {**opts, "order": order, "offset": offset, "limit": 1})
             for offset in (0, 1)]
    list_ok = all_ids == [row["id"] for row in ordered_source] and pages == [[row["id"]] for row in ordered_source[:2]]
    if ordered_source[0]["date"] != ordered_source[-1]["date"]:
        day = ordered_source[0]["date"]
        filtered = execute(_ITEM, "search", [[*scope, ["date", ">=", day], ["date", "<=", day]]], {**opts, "order": order})
        verify("drilldown_list_filters_and_pages_match", list_ok and filtered == [
            row["id"] for row in ordered_source if row["date"] == day
        ])
    else:
        assert list_ok, "总账穿透列表的排序或分页错误"

    selected = next((row for row in entries if by_id[row["account_move_id"]]["analytic_id"]), entries[0])
    item = by_id[selected["account_move_id"]]
    from_item = execute(_LEDGER_WIZARD, "open_action_from", [
        item["id"], company_id, period_id, period_id, period_id, False, False, selected["abstract"], account_id, False,
    ], {})
    item_opts = list_options(from_item)
    matched = execute(_ITEM, "search_read", [from_item["domain"]], {**item_opts, "fields": fields})
    if matched != [item]:
        verify("detail_drilldown_opens_source_voucher", False)
        return
    # 模拟列表原生凭证号链接的入参，核对返回的目标窗口及真实凭证，而非仅比较显示文本。
    move_id = matched[0]["move_id"][0]
    target = execute(_ITEM, "open_account_move", [{"data": {"move_id": {"data": {"id": move_id}}}}], item_opts)
    if voucher_interface.is_new(e2e_case.role):
        link_matches = (target["type"] == "ir.actions.client" and target["tag"] == "account_move_new_page"
                        and target["params"] == {"move_id": move_id, "move_type": "financial"})
    else:
        link_matches = (target["type"] == "ir.actions.act_window" and target["res_model"] == "account.move"
                        and target["res_id"] == move_id)
    move, = execute("account.move", "read", [[move_id]], {
        "fields": ["state", "company_id", "period_id", "new_number", "line_ids"],
    })
    verify("detail_drilldown_opens_source_voucher", link_matches and item["id"] in move["line_ids"]
           and move["id"] == move_id and move["state"] == "posted" and move["company_id"][0] == company_id
           and move["period_id"][0] == period_id and move["new_number"] == item["new_number"])
    # 穿透样本须确实含多科目，而非把凭证有多行等同于科目不同。
    voucher_rows = execute(_ITEM, "read", [move["line_ids"]], {"fields": ["account_id"]})
    if (ordered_source[0]["date"] == ordered_source[-1]["date"] or not item["analytic_id"]
            or len({row["account_id"][0] for row in voucher_rows if row["account_id"]}) < 2):
        pytest.skip("当前样本缺少跨日期、辅助核算或多科目已登账凭证，部分范围待验")


_MOVE_MODEL = "account.move"
_MOVE_LINE_MODEL = "account.move.line"
_MOVE_HEADERS = ("id", "company_id", "date", "number", "new_number", "source_type", "state", "abstract",
                 "amount", "equal", "line_ids")


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-031-N")),
        pytest.param(False, marks=pytest.mark.case("GL-031-O")),
    ],
)
def test_financial_voucher_search_and_lines(
    new_interface, e2e_case, feature_gate, voucher_interface, odoo_rpc, record_assertion,
):
    """按真实凭证字段查询并分页，再从明细行重算每张凭证的借贷合计。"""
    # 新旧界面由项目公司的实际配置决定，用例编号不代表账套配置。
    voucher_interface.require(new_interface, role=e2e_case.role)
    feature_gate.require(
        "dy_fin_acc.action_account_move_new_form" if new_interface else "dy_fin_acc.action_account_move",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"],
            ["name", "=", "action_account_move_new_form" if new_interface else "action_account_move"],
        ]], {}) > 0,
        "当前项目没有启用该界面的财务凭证查询入口",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "!=", "future"], ["special", "=", False],
    ]], {"fields": ["date_from", "date_to"], "order": "order_sequence desc", "limit": 2})
    if len(periods) < 2:
        pytest.skip("当前公司需要至少两个已开立的常规期间才能验证跨日期查询")
    date_from = periods[-1]["date_from"]
    date_to = periods[0]["date_to"]
    if date_from > date_to:
        pytest.skip("最近两个期间的日期范围无效，无法验证凭证日期筛选")

    base_domain = [["company_id", "=", company_id], ["date", ">=", date_from], ["date", "<=", date_to]]
    candidates = execute(_MOVE_MODEL, "search_read", [base_domain], {
        "fields": list(_MOVE_HEADERS), "order": "date asc, id asc",
    })
    if len(candidates) < 3:
        pytest.skip("所选期间缺少至少三张凭证，无法验证分页与筛选")
    # 固定来源、状态和摘要关键字，并要求样本跨日期，避免日期筛选只测到单日。
    buckets = {}
    for row in candidates:
        if row["source_type"] and row["abstract"]:
            keyword = row["abstract"].strip().split()[0][:8] if row["abstract"].strip() else ""
            if keyword:
                buckets.setdefault((row["source_type"], row["state"], keyword), []).append(row)
    bucket = next((values for values in buckets.values()
                   if len(values) >= 2 and len({row["date"] for row in values}) >= 2), None)
    if not bucket:
        pytest.skip("样本中没有来源、状态及摘要关键字相同且跨日期的两张凭证")
    bucket.sort(key=lambda row: (row["date"], row["number"], row["id"]))
    first, second = bucket[0], next(row for row in bucket if row["date"] != bucket[0]["date"])
    sample_ids = {first["id"], second["id"]}
    source_type, state = first["source_type"], first["state"]
    keyword = first["abstract"].strip().split()[0][:8]
    if not keyword:
        pytest.skip("摘要样本为空，无法执行关键字筛选")

    number_result = execute(_MOVE_MODEL, "search_read", [[
        ["company_id", "=", company_id], ["date", "=", first["date"]],
        ["number", "=", first["number"]],
    ]], {"fields": list(_MOVE_HEADERS), "order": "date asc, number asc, id asc"})
    number_filter_matches = len(number_result) == 1 and number_result[0]["id"] == first["id"]

    # 日期范围明确覆盖两个样本日期，查询集合由实际条件筛选，不以样本 ID 替代业务过滤。
    sample_dates = sorted({row["date"] for row in candidates if row["id"] in sample_ids})
    start_date, end_date = sample_dates[0], sample_dates[-1]
    filters = [
        ["company_id", "=", company_id], ["date", ">=", start_date], ["date", "<=", end_date],
        ["source_type", "=", source_type], ["state", "=", state], ["abstract", "ilike", keyword],
    ]
    filtered = execute(_MOVE_MODEL, "search_read", [filters], {
        "fields": list(_MOVE_HEADERS), "order": "date asc, number asc, id asc",
    })
    expected_filtered = [
        row for row in candidates
        if row["source_type"] == source_type and row["state"] == state
        and start_date <= row["date"] <= end_date
        and keyword.casefold() in row["abstract"].casefold()
    ]
    filter_matches = (
        {row["id"] for row in filtered} == {row["id"] for row in expected_filtered}
        and all(row["company_id"][0] == company_id and row["source_type"] == source_type
                and row["state"] == state and start_date <= row["date"] <= end_date
                and keyword.casefold() in row["abstract"].casefold() for row in filtered)
    )

    # 使用同一组真实业务筛选条件获取完整列表和各分页，核对分页无遗漏及重复。
    sample_domain = filters
    total = execute(_MOVE_MODEL, "search_count", [sample_domain], {})
    expected_ids = execute(_MOVE_MODEL, "search", [sample_domain], {"order": "date asc, number asc, id asc"})
    page_size = 1
    pages = [execute(_MOVE_MODEL, "search", [sample_domain], {
        "order": "date asc, number asc, id asc", "offset": offset, "limit": page_size,
    }) for offset in range(0, total, page_size)]
    paged_ids = [record_id for page in pages for record_id in page]
    pagination_ok = (total == len(expected_ids) == len(paged_ids)
                     and paged_ids == expected_ids and len(paged_ids) == len(set(paged_ids)))

    # 凭证头 amount 与实际分录借贷合计逐张比对，并验证所有返回行归属对应凭证。
    line_ids = [line_id for row in filtered for line_id in row["line_ids"]]
    if line_ids:
        lines = execute(_MOVE_LINE_MODEL, "read", [line_ids], {"fields": ["id", "move_id", "debit", "credit"]})
        lines_by_move = {}
        for line in lines:
            move_id = line["move_id"][0]
            lines_by_move.setdefault(move_id, []).append(line)
    else:
        lines_by_move = {}
    currency = execute("res.company", "read", [[company_id]], {"fields": ["currency_id"]})[0]["currency_id"]
    rounding = execute("res.currency", "read", [[currency[0]]], {"fields": ["rounding"]})[0]["rounding"]
    precision = Decimal(str(rounding))

    def rounded(value):
        return Decimal(str(value or 0)).quantize(precision)

    totals_match = True
    for move in filtered:
        move_lines = lines_by_move.get(move["id"], [])
        debit = sum((Decimal(str(line["debit"] or 0)) for line in move_lines), Decimal(0))
        credit = sum((Decimal(str(line["credit"] or 0)) for line in move_lines), Decimal(0))
        totals_match &= (len(move_lines) == len(move["line_ids"])
                         and {line["id"] for line in move_lines} == set(move["line_ids"])
                         and all(line["move_id"][0] == move["id"] for line in move_lines)
                         and rounded(debit) == rounded(move["amount"])
                         and (not move["equal"] or rounded(debit) == rounded(credit)))

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    actuals = {
        "voucher_number_filter_matches": number_filter_matches,
        "date_source_state_and_keyword_filters_match": bool(filtered) and bool(expected_filtered) and filter_matches,
        "voucher_search_sorting_matches": [row["id"] for row in filtered] == [
            row["id"] for row in sorted(expected_filtered, key=lambda row: (row["date"], row["number"], row["id"]))
        ],
        "voucher_pagination_has_no_duplicates_or_gaps": pagination_ok,
        "voucher_rows_reconcile_to_header_totals": bool(filtered) and totals_match,
    }
    for assertion_id, actual in actuals.items():
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.case("GL-032")
def test_financial_analytic_balance_and_detail_reports(e2e_case, feature_gate, odoo_rpc, record_assertion):
    """用真实已登账辅助核算样本检查余额表和明细账的筛选范围。"""
    # 两个报表分别按功能开关探测，项目未部署对应功能时不伪报通过。
    feature_gate.require(
        "dy_fin_acc.dy_account_analytic_balance_sheet_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "dy_account_analytic_balance_sheet_report_action"],
        ]], {}) > 0,
        "当前项目未启用财务辅助核算余额表",
    )
    feature_gate.require(
        "dy_fin_acc.analytic_balance_detail_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "analytic_balance_detail_report_action"],
        ]], {}) > 0,
        "当前项目未启用财务辅助核算明细账",
    )
    feature_gate.require(
        "dy_fin_acc.dy_fin_acc_partner_balance_sheet_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "dy_fin_acc_partner_balance_sheet_report_action"],
        ]], {}) > 0,
        "当前项目未启用财务往来单位余额表",
    )
    feature_gate.require(
        "dy_fin_acc.dy_partner_balance_detail_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "dy_partner_balance_detail_report_action"],
        ]], {}) > 0,
        "当前项目未启用财务往来单位明细账",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]

    # 只使用当前公司已有的常规期间、已登账且借贷平衡的辅助核算凭证行。
    source_lines = execute("account.move.line", "search_read", [[
        ["company_id", "=", company_id], ["period_id.special", "=", False],
        ["move_id.state", "=", "posted"], ["move_id.equal", "=", True], ["analytic_id", "!=", False],
    ]], {"fields": ["id", "account_id", "period_id", "analytic_id"], "order": "date desc, id desc", "limit": 100})
    sample = None
    for line in source_lines:
        instance_id = line["analytic_id"][0]
        instance_lines = execute("dy.fin.account.analytic.plan.instance.line", "search_read", [[
            ["head_id", "=", instance_id], ["root_analytic_id", "!=", False],
        ]], {"fields": ["analytic_account_id", "root_analytic_id"], "order": "id"})
        leaf = next((row for row in instance_lines if row["analytic_account_id"]), None)
        if leaf:
            sample = (line, leaf)
            break
    if not sample:
        pytest.skip("当前公司没有可读取的已登账辅助核算凭证行")

    source, analytic_line = sample
    account_id = source["account_id"][0]
    period_id = source["period_id"][0]
    analytic_id = analytic_line["analytic_account_id"][0]
    analytic_type_id = analytic_line["root_analytic_id"][0]
    period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["company_id", "special", "state"]})
    analytic, = execute("account.analytic.account", "read", [[analytic_id]], {"fields": ["company_id", "type"]})
    if period["company_id"][0] != company_id or period["special"] or period["state"] == "future":
        pytest.skip("辅助核算样本不属于当前公司的常规有效期间")
    if analytic["company_id"][0] != company_id or analytic["type"] != "normal":
        pytest.skip("凭证辅助项不是当前公司可用于报表查询的末级辅助项")

    # 往来报表只使用真实带往来单位、且科目已配置往来类型的凭证行。
    partner_lines = execute("account.move.line", "search_read", [[
        ["company_id", "=", company_id], ["period_id.special", "=", False], ["partner_id", "!=", False],
        ["move_id.state", "=", "posted"], ["move_id.equal", "=", True],
    ]], {"fields": ["id", "account_id", "period_id", "partner_id", "debit", "credit"],
         "order": "date desc, id desc", "limit": 100})
    partner_sample = None
    for line in partner_lines:
        account_id_candidate = line["account_id"][0]
        account, = execute("account.account", "read", [[account_id_candidate]], {"fields": ["partner_unit_ids"]})
        if account["partner_unit_ids"] and (line["debit"] or line["credit"]):
            partner_sample = (line, account["partner_unit_ids"])
            break
    if not partner_sample:
        pytest.skip("当前公司没有科目配置往来类型的已登账凭证行")
    partner_source, partner_unit_ids = partner_sample
    partner_account_id = partner_source["account_id"][0]
    partner_period_id = partner_source["period_id"][0]
    partner_id = partner_source["partner_id"][0]
    partner_period, = execute("dy.fin.account.period", "read", [[partner_period_id]],
                              {"fields": ["company_id", "special", "state"]})
    if (partner_period["company_id"][0] != company_id or partner_period["special"]
            or partner_period["state"] == "future"):
        pytest.skip("往来单位样本不属于当前公司的常规有效期间")

    # 两张报表共用同一公司、期间、科目和辅助项，便于逐项核对实际返回范围。
    common_values = {
        "company_id": company_id,
        "period_from_id": period_id,
        "period_to_id": period_id,
        "account_from_id": account_id,
        "account_to_id": account_id,
        "account_ids": [[6, 0, [account_id]]],
        "analytic_type": analytic_type_id,
        "analytic_from_id": analytic_id,
        "analytic_to_id": analytic_id,
        "analytic_ids": [[6, 0, [analytic_id]]],
        "include_unposted_journal_items": False,
        "include_inactive_account": False,
        "detail_account": True,
    }
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    reports = (
        ("dy.account.analytic.balance.sheet.report", "dy_fin_acc_analytic_balance_statements_sheet",
         "analytic_balance_report_respects_selected_dimensions", common_values, "analytic_id", analytic_id),
        ("analytic.balance.detail.report", "analytic_balance_statements_detail",
         "analytic_detail_report_respects_selected_dimensions", common_values, "analytic_id", analytic_id),
        ("dy.fin.acc.partner.balance.sheet.report", "dy_fin_acc_partner_balance_statements_sheet",
         "partner_balance_report_respects_selected_dimensions", {
             "company_id": company_id, "period_from_id": partner_period_id, "period_to_id": partner_period_id,
             "account_from_id": partner_account_id, "account_to_id": partner_account_id,
             "account_ids": [[6, 0, [partner_account_id]]], "partner_from_id": partner_id,
             "partner_to_id": partner_id, "partner_ids": [[6, 0, [partner_id]]],
             "partner_unit_ids": [[6, 0, partner_unit_ids]], "include_unposted_journal_items": False,
             "include_inactive_account": False, "detail_account": True,
         }, "partner_id", partner_id),
        ("partner.balance.detail.report", "dy_partner_balance_statements_detail",
         "partner_detail_report_respects_selected_dimensions", {
             "company_id": company_id, "period_from_id": partner_period_id, "period_to_id": partner_period_id,
             "account_from_id": partner_account_id, "account_to_id": partner_account_id,
             "account_ids": [[6, 0, [partner_account_id]]], "partner_from_id": partner_id,
             "partner_to_id": partner_id, "partner_ids": [[6, 0, [partner_id]]],
             "partner_unit_ids": [[6, 0, partner_unit_ids]], "include_unposted_journal_items": False,
             "include_inactive_account": False, "detail_account": True,
         }, "partner_id", partner_id),
    )

    def run_report(model, tag, assertion_id, values, dimension_field, dimension_id):
        # 向导是临时记录；即使报表调用或断言失败也必须清理。
        wizard_id = execute(model, "create", [values], {})
        try:
            action = execute(model, "turn_table", [[wizard_id]], {})
        finally:
            assert execute(model, "unlink", [[wizard_id]], {}), "辅助核算报表临时向导未清理"
        data = action.get("context", {}).get("data", {})
        rows = action.get("context", {}).get("lines", [])

        def row_in_scope(row):
            if row.get("account_id") == values["account_from_id"] and row.get(dimension_field) == dimension_id:
                return True
            # 余额报表允许一条全局合计行；只有产品明确标记的合计行才不受维度限制。
            summary_name = row.get("analytic_code") if dimension_field == "analytic_id" else row.get("partner_name")
            return row.get("account_id") in (False, 0) and summary_name == "合计"

        scope_matches = (
            action.get("type") == "ir.actions.dy.report"
            and action.get("tag") == tag
            and data.get("company_id") == company_id
            and data.get("period_from_id") == values["period_from_id"]
            and data.get("period_to_id") == values["period_to_id"]
            and bool(rows)
            and any(row.get("account_id") == values["account_from_id"]
                    and row.get(dimension_field) == dimension_id for row in rows)
            and all(row_in_scope(row) for row in rows)
        )
        record_assertion(assertion_id, scope_matches)
        assert scope_matches == expected[assertion_id], assertion_id

    for model, tag, assertion_id, values, dimension_field, dimension_id in reports:
        run_report(model, tag, assertion_id, values, dimension_field, dimension_id)


@pytest.mark.case("GL-033")
def test_cash_bank_journal_and_balance_report(e2e_case, feature_gate, odoo_rpc, record_assertion):
    """按真实现金或银行科目核对日记账明细及现金银行余额表。"""
    feature_gate.require(
        "dy_fin_acc.dy_fin_bank_cash_balance_sheet_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "dy_fin_bank_cash_balance_sheet_action"],
        ]], {}) > 0,
        "当前项目未启用现金银行余额表",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    accounts = execute("account.account", "search_read", [[
        ["company_id", "=", company_id], ["active_flag", "=", True],
        ["type", "=", "other"], ["bank_or_cash", "in", ["cash", "bank"]],
    ]], {"fields": ["code", "name", "bank_or_cash"], "order": "code"})
    if not accounts:
        pytest.skip("当前公司没有启用的现金或银行科目")

    sample = None
    for account in accounts:
        heads = execute("dy.fin.bank.cash.journal", "search_read", [[
            ["company_id", "=", company_id], ["cash_bank_account_id", "=", account["id"]],
            ["period_id.special", "=", False], ["period_id.state", "!=", "future"],
        ]], {"fields": ["period_id", "bank_name_id", "line_ids"], "order": "period_id desc, id desc", "limit": 20})
        for head in heads:
            period_id = head["period_id"][0]
            register_lines = execute("dy.fin.bank.cash.journal.line", "search_read", [[
                ["head_id", "=", head["id"]], ["abstract", "=", "本日合计"],
            ]], {"fields": ["cashier_date", "balance", "amount_income", "amount_paid"],
                 "order": "cashier_date desc, id desc"})
            if register_lines:
                source_lines = execute("account.move.line", "search_read", [[
                    ["company_id", "=", company_id], ["account_id", "=", account["id"]],
                    ["period_id", "=", period_id], ["move_id.state", "=", "posted"],
                    ["move_id.equal", "=", True],
                ]], {"fields": ["id", "date", "debit", "credit", "period_id"], "order": "date, id"})
                if source_lines:
                    sample = (account, head, register_lines, source_lines)
                    break
        if sample:
            break
    if not sample:
        pytest.skip("当前公司没有同时具备登记账日结记录和已登账凭证明细的现金/银行科目")

    account, head, register_days, source_lines = sample
    period_id = head["period_id"][0]
    period, = execute("dy.fin.account.period", "read", [[period_id]], {
        "fields": ["company_id", "date_from", "date_to", "order_sequence", "special", "state"],
    })
    if period["company_id"][0] != company_id or period["special"] or period["state"] == "future":
        pytest.skip("样本期间不属于当前公司的常规有效期间")
    kind = account["bank_or_cash"]
    journal_model = "dy.fin.cash.journal.report" if kind == "cash" else "dy.fin.acc.bank.cash.journal.report"
    journal_action_id = "dy_fin_cash_journal_report_action" if kind == "cash" else "dy_fin_acc_bank_cash_journal_report_action"
    feature_gate.require(
        f"dy_fin_acc.{journal_action_id}",
        lambda run: run("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", journal_action_id],
        ]], {}) > 0,
        "当前项目没有与样本科目类型对应的日记账报表",
    )

    journal_values = {
        "company_id": company_id,
        "account_id": account["id"],
        "start_period_id": period_id,
        "end_period_id": period_id,
        "output_by_date": False,
        "is_include_unposted_entries": False,
        "is_opposite_account": False,
    }
    journal_context = {"context": {"cash": kind == "cash"}}
    journal_id = execute(journal_model, "create", [journal_values], journal_context)
    try:
        journal_action = execute(journal_model, "open_report", [[journal_id]], journal_context)
    finally:
        assert execute(journal_model, "unlink", [[journal_id]], {}), "日记账临时向导未清理"

    journal_data = journal_action.get("context", {}).get("data", {})
    journal_rows = journal_action.get("context", {}).get("lines", [])
    # 汇总行不参与凭证明细合计；源金额来自同公司、同科目、同期间的已登账平衡凭证行。
    summary_names = {"昨日结转", "期初余额", "本日合计", "本月合计", "本年累计"}
    detail_rows = [row for row in journal_rows if row.get("name") not in summary_names]

    def amount(value):
        return Decimal(str(value or 0).replace(",", "").strip() or "0")

    journal_matches = (
        journal_action.get("type") == "ir.actions.dy.report"
        and journal_action.get("tag") in {"dy_fin_acc_cash", "dy_fin_acc_bank"}
        and journal_data.get("company_id") == company_id
        and journal_data.get("start_period_id") == period_id
        and journal_data.get("end_period_id") == period_id
        and bool(detail_rows)
        and all(row.get("account_id") == account["id"]
                and period["date_from"] <= row.get("am_date", "") <= period["date_to"] for row in detail_rows)
        and sum((amount(row.get("debit")) for row in detail_rows), Decimal(0))
            == sum((amount(row["debit"]) for row in source_lines), Decimal(0))
        and sum((amount(row.get("credit")) for row in detail_rows), Decimal(0))
            == sum((amount(row["credit"]) for row in source_lines), Decimal(0))
    )
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    record_assertion("cash_bank_journal_matches_source_entries", journal_matches)
    assert journal_matches == expected["cash_bank_journal_matches_source_entries"]

    # 余额表按登记账日结合计取数；期末余额与最后一条日结余额核对。
    bank = head["bank_name_id"]
    bank_id = bank[0] if bank else False
    balance_values = {
        "company_id": company_id,
        "period_from_id": period_id,
        "period_to_id": period_id,
        "account_ids": [[6, 0, [account["id"]]]],
        "show_bank": True,
        "bank_id": bank_id,
        "range_of_display": "journal_with_accrual_amount_cumulative",
    }
    balance_model = "dy.fin.bank.cash.balance.sheet.report"
    balance_wizard_id = execute(balance_model, "create", [balance_values], {})
    try:
        balance_action = execute(balance_model, "action_preview", [[balance_wizard_id]], {})
    finally:
        assert execute(balance_model, "unlink", [[balance_wizard_id]], {}), "现金银行余额表临时向导未清理"
    balance_data = balance_action.get("context", {}).get("data", {})
    balance_rows = balance_data.get("lines", [])
    bank_account_number = False
    if bank_id:
        bank_account_number = execute("res.partner.bank", "read", [[bank_id]], {"fields": ["acc_number"]})[0]["acc_number"]
    matches = [line for line in balance_rows if line[0] == account["code"]
               and (not bank_id or line[2] == bank_account_number)]
    result_line = matches[0] if len(matches) == 1 else []
    register_income = sum((Decimal(str(day["amount_income"] or 0)) for day in register_days), Decimal(0))
    register_paid = sum((Decimal(str(day["amount_paid"] or 0)) for day in register_days), Decimal(0))
    latest_balance = Decimal(str(register_days[0]["balance"] or 0)) if register_days else None
    balance_matches = (
        balance_action.get("type") == "ir.actions.dy.report"
        and balance_action.get("tag") == "bank_cash_balance_sheet_tag"
        and bool(result_line) and latest_balance is not None
        and amount(result_line[5]) == abs(register_income)
        and amount(result_line[6]) == abs(register_paid)
        and amount(result_line[7]) - amount(result_line[8]) == latest_balance
    )
    record_assertion("cash_bank_balance_report_matches_register_totals", balance_matches)
    assert balance_matches == expected["cash_bank_balance_report_matches_register_totals"]
