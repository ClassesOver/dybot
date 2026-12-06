"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import base64
from collections import Counter
from decimal import Decimal
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from openpyxl import load_workbook
from docx import Document


@pytest.mark.parametrize(
    "case_id",
    [
        pytest.param("GL-045", marks=pytest.mark.case("GL-045")),
    ],
)
def test_standard_case_contract(case_id, e2e_case, feature_gate, voucher_interface):
    assert e2e_case.id == case_id
    # 未编写结构化业务断言时直接跳过，避免占用 Odoo 连接。
    if not e2e_case.assertions:
        pytest.skip("needs_expectations: 尚未定义结构化业务断言")
    feature_gate.require(
        "dy_fin_acc",
        lambda execute: execute(
            "ir.module.module",
            "search_count",
            [[["name", "=", "dy_fin_acc"], ["state", "=", "installed"]]],
            {},
        ) > 0,
        "dy_fin_acc is not installed in this database",
    )
    if case_id.endswith("-N"):
        voucher_interface.require(True, role=e2e_case.role)
    elif case_id.endswith("-O"):
        voucher_interface.require(False, role=e2e_case.role)
    pytest.fail("用例已有断言，但对应的业务操作脚本尚未实现")


@pytest.mark.case("GL-036-C")
def test_three_column_ledger_export_matches_voucher_entries(
    e2e_case, feature_gate, odoo_rpc, odoo_page, e2e_context, record_assertion,
):
    """导出三栏明细账并按来源凭证行核对期间、公司、科目及借贷发生额。"""
    feature_gate.require(
        "dy_fin_acc.books_printed_report_action",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"], ["name", "=", "books_printed_report_action"],
        ]], {}) > 0,
        "当前项目未启用财务账簿打印",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id, company_name = user["company_id"]
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["special", "=", False], ["state", "in", ["open", "done"]],
    ]], {"fields": ["name", "date_from", "date_to", "order_sequence", "special"],
        "order": "order_sequence desc", "limit": 20})
    sample = None
    for period in periods:
        lines = execute("account.move.line", "search_read", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["move_id.state", "=", "posted"], ["move_id.equal", "=", True],
        ]], {"fields": ["account_id"], "order": "account_id, date, id", "limit": 1000})
        account_ids = list(dict.fromkeys(line["account_id"][0] for line in lines if line.get("account_id")))
        if account_ids:
            accounts = execute("account.account", "search_read", [[
                ["id", "in", account_ids], ["company_id", "=", company_id], ["active_flag", "=", True],
                ["type", "!=", "view"],
            ]], {"fields": ["code", "name", "active_flag", "type"], "order": "code", "limit": 1})
            if accounts:
                sample = period, accounts[0]
                break
    if not sample:
        pytest.skip("当前公司近期期间没有已登账的凭证分录")

    period, account = sample
    account_id = account["id"]
    source_lines = execute("account.move.line", "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]], ["account_id", "=", account_id],
        ["move_id.state", "=", "posted"], ["move_id.equal", "=", True],
    ]], {"fields": ["date", "name", "debit", "credit"], "order": "date, id"})
    if not source_lines:
        pytest.skip("选定科目期间没有可核对的已登账分录")

    wizard_model = "books.printed.report"
    wizard_id = execute(wizard_model, "create", [{
        "company_id": company_id,
        "period_from_id": period["id"],
        "period_to_id": period["id"],
        "account_from_id": account_id,
        "account_to_id": account_id,
        "print_type": "general_journals",
        "input_type": "excel",
        "include_unposted": False,
        "range_of_display": "journal_items_with_accrual_amount",
    }], {})
    file_id = None
    try:
        action = execute(wizard_model, "open_report", [[wizard_id]], {})
        url = action.get("url", "") if isinstance(action, dict) else ""
        query = parse_qs(urlsplit(url).query)
        file_id = int(query["id"][0]) if query.get("id") else None
        assert (action.get("type") == "ir.actions.act_url" and action.get("target") == "new"
                and query.get("model") == [wizard_model] and query.get("field") == ["file"]
                and file_id is not None), "账簿打印未生成 Excel 文件"
        page = odoo_page(e2e_case.role)
        response = page.request.get(f"{e2e_context.base_url}{url}")
        assert response is not None and response.ok, "三栏账 Excel 下载失败"
        workbook = load_workbook(BytesIO(response.body()), data_only=True, read_only=True)
        sheet = workbook["财务科目明细账"]
        rows = list(sheet.iter_rows(values_only=True))
        title_matches = (
            sheet["A1"].value == "财务科目明细账"
            and str(sheet["A2"].value).endswith(company_name)
            and str(sheet["E2"].value).endswith(f"{period['name']}-{period['name']}")
            and str(sheet["A3"].value).endswith(f"{account['code']} {account['name']}")
        )
        header_index = next((index for index, row in enumerate(rows)
                             if len(row) >= 7 and row[3] == "凭证编号" and row[5] == "借方" and row[6] == "贷方"), None)
        report_rows = []
        if header_index is not None:
            for row in rows[header_index + 2:]:
                if len(row) < 7 or (row[0] is None and row[3] is None and row[4] is None):
                    continue
                if row[4] in {"期初余额", "调整期初余额", "本期合计", "本月合计", "本年累计"}:
                    continue
                report_rows.append((str(row[0]), str(row[1]).zfill(2), str(row[2]).zfill(2), str(row[4]),
                                    Decimal(str(row[5] or 0).replace(",", "")).quantize(Decimal("0.01")),
                                    Decimal(str(row[6] or 0).replace(",", "")).quantize(Decimal("0.01"))))

        expected_rows = Counter(
            (line["date"][:4], line["date"][5:7], line["date"][8:10],
             str(line["name"]) if line["name"] else "None",
             Decimal(str(line["debit"] or 0)).quantize(Decimal("0.01")),
             Decimal(str(line["credit"] or 0)).quantize(Decimal("0.01")))
            for line in source_lines
        )
        entries_match = Counter(report_rows) == expected_rows
        record_assertion("ledger_export_matches_voucher_entries", entries_match)
        record_assertion("ledger_export_respects_company_period_account", title_matches)
        assert entries_match, "三栏账明细的日期、摘要或借贷发生额与来源凭证不一致"
        assert title_matches, "三栏账标题、公司、期间或科目范围不正确"
    finally:
        if file_id is not None:
            assert execute(wizard_model, "unlink", [[file_id]], {}), "三栏账临时导出文件未清理"
        assert execute(wizard_model, "unlink", [[wizard_id]], {}), "三栏账临时打印向导未清理"


@pytest.mark.parametrize(
    "case_id,expected_new_interface",
    [
        pytest.param("GL-036-N", True, marks=pytest.mark.case("GL-036-N")),
        pytest.param("GL-036-O", False, marks=pytest.mark.case("GL-036-O")),
    ],
)
def test_financial_voucher_print_document_matches_source(
    case_id, expected_new_interface, e2e_case, feature_gate, voucher_interface,
    odoo_rpc, odoo_page, e2e_context, record_assertion,
):
    """按凭证界面类型打印现有已登账凭证，并核对生成的 Word 文件及清理结果。"""
    assert e2e_case.id == case_id
    voucher_interface.require(expected_new_interface, role=e2e_case.role)
    feature_gate.require(
        "dy_fin_acc.dy_account_move_acc_print_tmp",
        lambda execute: execute("dy.base.word.report.config", "search_count", [[
            ["code", "=", "dy_account_move_acc_print_tmp"], ["report_file", "!=", False],
        ]], {}) > 0,
        "当前项目没有可用的财务凭证打印模板",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id, company_name = user["company_id"]
    moves = execute("account.move", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "posted"], ["equal", "=", True],
    ]], {"fields": ["date", "new_number", "number"], "order": "date desc, id desc", "limit": 30})
    selected = None
    for move in moves:
        lines = execute("account.move.line", "search_read", [["move_id", "=", move["id"]]], {
            "fields": ["name", "account_id", "debit", "credit", "line_number"],
            "order": "line_number, id",
        })
        debit = sum((Decimal(str(line["debit"] or 0)) for line in lines), Decimal(0))
        credit = sum((Decimal(str(line["credit"] or 0)) for line in lines), Decimal(0))
        if lines and debit == credit and debit > 0:
            selected = move, lines, debit, credit
            break
    if not selected:
        pytest.skip("当前公司没有可用于打印核对的已登账平衡凭证")

    move, source_lines, debit_total, credit_total = selected
    voucher_number = move.get("new_number") or move.get("number") or "/"
    report_model = "dy.fin.report.print"
    reports_before = set(execute(report_model, "search", [[]], {}))
    wizard_model = "dy.fin.account.move.new.form.print"
    wizards_before = set(execute(wizard_model, "search", [[]], {}))
    wizard_id = None
    generated_report_ids = set()
    cleanup_ok = False
    try:
        if expected_new_interface:
            wizard_action = execute("dy.fin.account.move.new.form", "print_reports", [{
                "financial_move_id": move["id"],
            }], {"context": {"enter_type": "financial"}})
            assert wizard_action.get("res_model") == wizard_model, "新版凭证打印未打开正确的打印向导"
            context = wizard_action.get("context", {})
            wizard_id = execute(wizard_model, "create", [{
                "report_item": "detail_report", "print_rel_flag": True,
            }], {"context": context})
            action = execute(wizard_model, "print_report", [[wizard_id]], {"context": context})
        else:
            action = execute("account.move", "detail_print", [[move["id"]]], {
                "context": {"enter_type": "financial"},
            })
        action_url = action.get("url", "") if isinstance(action, dict) else ""
        encoded_url = parse_qs(urlsplit(action_url).query).get("url", [""])[0]
        assert action.get("type") == "ir.actions.act_url" and encoded_url, "凭证打印未返回文档预览链接"
        document_url = base64.b64decode(encoded_url).decode("utf-8")
        document_parts = urlsplit(document_url)
        path_parts = document_parts.path.strip("/").split("/")
        assert len(path_parts) >= 5 and path_parts[0:2] == ["web", "content"]
        assert path_parts[2] == report_model and path_parts[4] == "file", "预览链接未指向凭证打印文件"
        generated_report_ids.add(int(path_parts[3]))
        download_url = f"{e2e_context.base_url}{document_parts.path}?{document_parts.query}"
        response = odoo_page(e2e_case.role).request.get(download_url)
        assert response.ok, "凭证打印 Word 文件下载失败"
        document = Document(BytesIO(response.body()))
        document_text = "\n".join(
            [paragraph.text for paragraph in document.paragraphs]
            + [cell.text for table in document.tables for row in table.rows for cell in row.cells]
        )
        table_rows = [[cell.text for cell in row.cells] for table in document.tables for row in table.rows]
        selected_move_matches = (
            company_name in document_text
            and str(voucher_number) in document_text
            and (str(move["date"]) in document_text or str(move["date"]).replace("-", "年", 1).replace("-", "月") + "日" in document_text)
            and "{{" not in document_text and "}}" not in document_text
        )
        record_assertion("voucher_print_document_contains_selected_move", selected_move_matches)
        def line_matches_source(line):
            debit = f"{Decimal(str(line['debit'] or 0)):,.2f}" if line["debit"] else ""
            credit = f"{Decimal(str(line['credit'] or 0)):,.2f}" if line["credit"] else ""
            abstract = str(line["name"])[:50] if line.get("name") else ""
            account = line["account_id"][1] if line.get("account_id") else ""
            return any(
                len(row) > 10 and abstract in row[0] and account in row[3]
                and (not debit or debit in row[7]) and (not credit or credit in row[10])
                for row in table_rows
            )

        debit_text = f"{debit_total:,.2f}"
        credit_text = f"{credit_total:,.2f}"
        amount_matches = (
            all(line_matches_source(line) for line in source_lines)
            and any(len(row) > 10 and debit_text in row[7] and credit_text in row[10] for row in table_rows)
        )
        record_assertion("voucher_print_document_matches_source_amounts", amount_matches)
        page_count = max(1, (len(source_lines) + 6) // 7)
        page_matches = all(any(f"{page_number}/{page_count}" in " ".join(row) for row in table_rows)
                           for page_number in range(1, page_count + 1))
        record_assertion("voucher_print_document_page_numbers_complete", page_matches)
        assert selected_move_matches, "打印文件中的公司、凭证号或日期与所选凭证不一致"
        assert amount_matches, "打印文件的分录、摘要或借贷金额与来源凭证不一致"
        assert page_matches, "凭证打印文件的页码或总页数不完整"
    finally:
        reports_after = set(execute(report_model, "search", [[]], {}))
        generated_report_ids.update(reports_after - reports_before)
        report_cleanup = [execute(report_model, "unlink", [[report_id]], {}) for report_id in generated_report_ids]
        wizards_after = set(execute(wizard_model, "search", [[]], {}))
        if wizard_id is not None:
            wizards_after.add(wizard_id)
        created_wizard_ids = wizards_after - wizards_before
        wizard_cleanup = [execute(wizard_model, "unlink", [[id_]], {}) for id_ in created_wizard_ids]
        reports_remaining = set(execute(report_model, "search", [[]], {}))
        wizards_remaining = set(execute(wizard_model, "search", [[]], {}))
        cleanup_ok = (all(report_cleanup) and all(wizard_cleanup)
                      and not (reports_remaining - reports_before)
                      and not (wizards_remaining - wizards_before))
        reports_remaining = set(execute(report_model, "search", [[]], {}))
        cleanup_ok = cleanup_ok and not (reports_remaining - reports_before)
        record_assertion("voucher_print_artifact_and_wizards_cleaned", cleanup_ok)
        assert cleanup_ok, "凭证打印临时文档或向导未清理"
