"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import base64
import os
import time
from collections import Counter
from decimal import Decimal
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from openpyxl import load_workbook
from docx import Document


@pytest.mark.case("GL-045")
def test_gl045_ledger_query_performance_and_pagination(
    e2e_case, feature_gate, odoo_rpc, odoo_page, e2e_context, record_assertion,
):
    """按项目配置的样本量和时限执行财务明细账查询及分页完整性检查。"""
    assert e2e_case.id == "GL-045"
    raw_settings = {
        "min_rows": os.getenv("DYBOT_GL045_MIN_ROWS"),
        "max_seconds": os.getenv("DYBOT_GL045_MAX_SECONDS"),
        "page_size": os.getenv("DYBOT_GL045_PAGE_SIZE"),
    }
    if any(value is None or not value.strip() for value in raw_settings.values()):
        pytest.skip("needs_project_threshold: 请配置 DYBOT_GL045_MIN_ROWS、DYBOT_GL045_MAX_SECONDS 和 DYBOT_GL045_PAGE_SIZE")

    min_rows = int(raw_settings["min_rows"])
    max_seconds = float(raw_settings["max_seconds"])
    page_size = int(raw_settings["page_size"])
    assert min_rows > 0 and max_seconds > 0 and page_size > 0, "GL-045 项目阈值必须为正数"

    feature_gate.require(
        "dy_fin_acc.general_and_detail_ledger",
        lambda execute: execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_acc"],
            ["name", "in", ["dy_fin_acc_account_general_ledger_report_action",
                             "dy_fin_acc_account_detail_report_action"]],
        ]], {}) == 2,
        "当前账套未同时启用财务总账和明细账",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "lang"]})
    company_id = user["company_id"][0]
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["special", "=", False],
        ["state", "in", ["open", "done"]],
    ]], {"order": "order_sequence desc", "limit": 12})
    scope = [["company_id", "=", company_id], ["move_id.state", "=", "posted"],
             ["move_id.equal", "=", True], ["period_id", "in", periods]]
    selected = None
    for period_id in periods:
        counts = execute("account.move.line", "read_group", [[*scope, ["period_id", "=", period_id]],
                                                                  ["account_id"], ["account_id"]],
                         {"lazy": False, "limit": 200, "orderby": "account_id"})
        selected = next((row for row in counts if row.get("account_id")
                         and row.get("account_id_count", row.get("__count", 0)) >= min_rows), None)
        if selected:
            selected["_period_id"] = period_id
            break
    if not selected:
        pytest.skip("当前公司没有达到项目指定最小行数的已登账科目样本")

    account_id = selected["account_id"][0]
    period_id = selected["_period_id"]
    query_scope = [
        ["company_id", "=", company_id], ["period_id", "=", period_id],
        ["account_id", "=", account_id], ["move_id.state", "=", "posted"],
        ["move_id.equal", "=", True],
    ]
    all_ids = execute("account.move.line", "search", [query_scope], {"order": "id asc"})
    if len(all_ids) < min_rows:
        pytest.skip("选定会计期间内的凭证明细未达到项目指定最小行数")

    paged_ids = []
    for offset in range(0, len(all_ids), page_size):
        paged_ids.extend(execute("account.move.line", "search", [query_scope], {
            "order": "id asc", "offset": offset, "limit": page_size,
        }))
    pages_complete = paged_ids == all_ids and len(paged_ids) == len(set(paged_ids))

    wizard_model = "dy.account.gl.detail.report"
    options = {"context": {"lang": user.get("lang") or "zh_CN", "no_range_of_display": True}}
    wizard_id = execute(wizard_model, "create", [{
        "company_id": company_id,
        "start_period_id": period_id,
        "end_period_id": period_id,
        "currency_id": False,
        "account_from_id": account_id,
        "account_to_id": account_id,
        "detail_account": True,
        "include_inactive_account": False,
        "include_unposted_journal_items": False,
    }], options)
    started = time.perf_counter()
    try:
        action = execute(wizard_model, "open_report", [[wizard_id]], options)
        elapsed_seconds = time.perf_counter() - started
    finally:
        assert execute(wizard_model, "unlink", [[wizard_id]], options), "GL-045 临时账簿查询向导未清理"

    report_rows = action.get("context", {}).get("lines", []) if isinstance(action, dict) else []
    report_ids = [row["account_move_id"] for row in report_rows if row.get("account_move_id")]
    detail_complete = sorted(report_ids) == sorted(all_ids) and len(report_ids) == len(set(report_ids))
    within_threshold = (
        action.get("type") == "ir.actions.dy.report"
        and len(report_ids) == len(all_ids)
        and elapsed_seconds <= max_seconds
    )
    record_assertion("ledger_query_within_project_response_threshold", within_threshold)
    record_assertion("ledger_query_pages_are_complete", pages_complete and detail_complete)
    assert within_threshold, f"财务明细账耗时 {elapsed_seconds:.3f}s，超过项目阈值 {max_seconds:.3f}s"
    assert pages_complete and detail_complete, "账簿分页或明细账穿透结果存在遗漏或重复"

    def run_balance_report(model, report_account_id, report_period_id):
        """通过财务或预算余额表原生向导执行一次限定科目查询并计时。"""
        balance_options = {"context": {"lang": user.get("lang") or "zh_CN"}}
        balance_wizard_id = execute(model, "create", [{
            "company_id": company_id,
            "period_from_id": report_period_id,
            "period_to_id": report_period_id,
            "currency_id": False,
            "account_from_id": report_account_id,
            "account_to_id": report_account_id,
            "detail_account": True,
            "include_inactive_account": False,
            "include_unposted_entries": False,
            "display_partner": False,
            "display_analytics_account": False,
            "show_beginning_balance": False,
            "show_year_accumulation": False,
            "range_of_display": "journal_with_accrual_amount_cumulative",
        }], balance_options)
        query_started = time.perf_counter()
        try:
            balance_action = execute(model, "open_report", [[balance_wizard_id]], balance_options)
            query_seconds = time.perf_counter() - query_started
        finally:
            assert execute(model, "unlink", [[balance_wizard_id]], balance_options), \
                "GL-045 临时余额表查询向导未清理"
        balance_lines = balance_action.get("context", {}).get("lines", []) \
            if isinstance(balance_action, dict) else []
        has_selected_account = any(row.get("account_id") == report_account_id for row in balance_lines)
        return balance_action, query_seconds, has_selected_account

    balance_action, balance_seconds, balance_has_account = run_balance_report(
        "dy.fin.account.balance.report", account_id, period_id,
    )
    balance_within_threshold = (
        isinstance(balance_action, dict)
        and balance_action.get("type") == "ir.actions.dy.report"
        and balance_has_account
        and balance_seconds <= max_seconds
    )
    record_assertion("financial_balance_query_meets_project_response_threshold", balance_within_threshold)
    assert balance_within_threshold, f"财务科目余额表耗时 {balance_seconds:.3f}s 或结果范围不正确"

    export_model = "books.printed.report"
    export_page = odoo_page(e2e_case.role)
    export_wizard_id = execute(export_model, "create", [{
        "company_id": company_id,
        "period_from_id": period_id,
        "period_to_id": period_id,
        "account_from_id": account_id,
        "account_to_id": account_id,
        "print_type": "general_journals",
        "input_type": "excel",
        "include_unposted": False,
        "range_of_display": "journal_items_with_accrual_amount",
    }], {})
    export_file_id = None
    try:
        export_started = time.perf_counter()
        export_action = execute(export_model, "open_report", [[export_wizard_id]], {})
        export_url = export_action.get("url", "") if isinstance(export_action, dict) else ""
        export_query = parse_qs(urlsplit(export_url).query)
        export_file_id = int(export_query["id"][0]) if export_query.get("id") else None
        export_response = export_page.request.get(f"{e2e_context.base_url}{export_url}") \
            if export_file_id else None
        export_body = export_response.body() if export_response is not None and export_response.ok else b""
        export_seconds = time.perf_counter() - export_started
        export_content_complete = False
        source_lines = []
        if export_body:
            workbook = load_workbook(BytesIO(export_body), data_only=True, read_only=True)
            worksheet = workbook["财务科目明细账"]
            export_rows = list(worksheet.iter_rows(values_only=True))
            heading_index = next((index for index, row in enumerate(export_rows)
                                  if len(row) >= 7 and row[3] == "凭证编号"
                                  and row[5] == "借方" and row[6] == "贷方"), None)
            exported_entries = []
            if heading_index is not None:
                for row in export_rows[heading_index + 2:]:
                    if len(row) < 7 or (row[0] is None and row[3] is None and row[4] is None):
                        continue
                    if row[4] in {"期初余额", "调整期初余额", "本期合计", "本月合计", "本年累计"}:
                        continue
                    exported_entries.append((str(row[0]), str(row[1]).zfill(2), str(row[2]).zfill(2),
                                             str(row[4]),
                                             Decimal(str(row[5] or 0).replace(",", "")).quantize(Decimal("0.01")),
                                             Decimal(str(row[6] or 0).replace(",", "")).quantize(Decimal("0.01"))))
            source_lines = execute("account.move.line", "search_read", [query_scope], {
                "fields": ["date", "name", "debit", "credit"], "order": "date, id",
            })
            source_entries = Counter(
                (line["date"][:4], line["date"][5:7], line["date"][8:10],
                 str(line["name"]) if line["name"] else "None",
                 Decimal(str(line["debit"] or 0)).quantize(Decimal("0.01")),
                 Decimal(str(line["credit"] or 0)).quantize(Decimal("0.01")))
                for line in source_lines
            )
            export_content_complete = Counter(exported_entries) == source_entries
            workbook.close()
        export_within_threshold = (
            isinstance(export_action, dict)
            and export_action.get("type") == "ir.actions.act_url"
            and export_action.get("target") == "new"
            and export_query.get("model") == [export_model]
            and export_query.get("field") == ["file"]
            and export_file_id is not None
            and export_response is not None
            and export_response.ok
            and len(export_body) > 0
            and len(source_lines) >= min_rows
            and export_seconds <= max_seconds
        )
    finally:
        if export_file_id is not None:
            assert execute(export_model, "unlink", [[export_file_id]], {}), "GL-045 临时导出文件未清理"
        assert execute(export_model, "unlink", [[export_wizard_id]], {}), "GL-045 临时导出向导未清理"
    record_assertion("financial_batch_export_meets_project_response_threshold", export_within_threshold)
    record_assertion("financial_batch_export_matches_selected_source_rows", export_content_complete)
    assert export_within_threshold, f"财务账簿批量导出耗时 {export_seconds:.3f}s 或文件生成失败"
    assert export_content_complete, "财务账簿批量导出明细与来源凭证行不一致"

    budget_enabled = execute("ir.module.module", "search_count", [[
        ["name", "=", "dy_fin_gaap"], ["state", "=", "installed"],
    ]], {}) > 0
    budget_within_threshold = True
    budget_pages_complete = True
    budget_balance_within_threshold = True
    budget_export_within_threshold = True
    budget_export_content_complete = True
    if budget_enabled:
        budget_feature = execute("ir.model.data", "search_count", [[
            ["module", "=", "dy_fin_gaap"], ["name", "=", "dy_fin_budget_account_detail_report_action"],
        ]], {}) > 0
        if budget_feature:
            budget_sample = None
            budget_period_id = None
            for candidate_period_id in periods:
                candidate_scope = [
                    ["company_id", "=", company_id], ["period_id", "=", candidate_period_id],
                    ["move_id.state", "=", "posted"],
                ]
                budget_groups = execute("budget.account.move.line", "read_group", [
                    candidate_scope, ["account_id"], ["account_id"],
                ], {"lazy": False, "limit": 200, "orderby": "account_id"})
                budget_sample = next((row for row in budget_groups if row.get("account_id")
                                      and row.get("account_id_count", row.get("__count", 0)) >= min_rows), None)
                if budget_sample:
                    budget_period_id = candidate_period_id
                    break
            if budget_sample:
                budget_scope = [
                    ["company_id", "=", company_id], ["period_id", "=", budget_period_id],
                    ["move_id.state", "=", "posted"],
                ]
                budget_account_id = budget_sample["account_id"][0]
                budget_line_domain = [*budget_scope, ["account_id", "=", budget_account_id]]
                budget_ids = execute("budget.account.move.line", "search", [budget_line_domain], {
                    "order": "id asc",
                })
                if len(budget_ids) < min_rows:
                    pytest.skip("预算凭证明细未达到项目指定最小行数")
                budget_page_ids = []
                for offset in range(0, len(budget_ids), page_size):
                    budget_page_ids.extend(execute("budget.account.move.line", "search", [budget_line_domain], {
                        "order": "id asc", "offset": offset, "limit": page_size,
                    }))
                budget_pages_complete = (
                    budget_page_ids == budget_ids and len(budget_page_ids) == len(set(budget_page_ids))
                )
                budget_model = "dy.budget.account.detail.and.summary.report"
                budget_options = {"context": {
                    "lang": user.get("lang") or "zh_CN",
                    "no_range_of_display": True,
                    "no_detail_account": True,
                }}
                budget_wizard_id = execute(budget_model, "create", [{
                    "company_id": company_id,
                    "start_period_id": budget_period_id,
                    "end_period_id": budget_period_id,
                    "currency_id": False,
                    "account_from_id": budget_account_id,
                    "account_to_id": budget_account_id,
                    "account_ids": [[6, 0, [budget_account_id]]],
                    "detail_account": True,
                    "include_inactive_account": False,
                    "include_unposted_journal_items": False,
                }], budget_options)
                budget_started = time.perf_counter()
                try:
                    budget_action = execute(budget_model, "open_report", [[budget_wizard_id]], budget_options)
                    budget_elapsed = time.perf_counter() - budget_started
                finally:
                    assert execute(budget_model, "unlink", [[budget_wizard_id]], budget_options), \
                        "GL-045 预算账簿临时查询向导未清理"
                budget_report_lines = budget_action.get("context", {}).get("lines", []) \
                    if isinstance(budget_action, dict) else []
                budget_report_ids = [row["account_move_id"] for row in budget_report_lines
                                     if row.get("account_move_id")]
                budget_within_threshold = (
                    budget_action.get("type") == "ir.actions.dy.report"
                    and budget_action.get("tag") == "dy_budget_account_detail_report"
                    and len(budget_report_ids) == len(budget_ids)
                    and budget_elapsed <= max_seconds
                )
                budget_pages_complete &= (
                    sorted(budget_report_ids) == sorted(budget_ids)
                    and len(budget_report_ids) == len(set(budget_report_ids))
                )
                budget_balance_action, budget_balance_seconds, budget_balance_has_account = run_balance_report(
                    "dy.fin.budget.account.balance.report", budget_account_id, budget_period_id,
                )
                budget_balance_within_threshold = (
                    isinstance(budget_balance_action, dict)
                    and budget_balance_action.get("type") == "ir.actions.dy.report"
                    and budget_balance_has_account
                    and budget_balance_seconds <= max_seconds
                )

                budget_export_model = "budget.books.printed.report"
                budget_export_action = execute("ir.model.data", "search_count", [[
                    ["module", "=", "dy_fin_gaap"], ["name", "=", "budget_books_printed_report_action"],
                ]], {})
                if not budget_export_action:
                    pytest.skip("预算模块已启用，但预算账簿导出入口未启用")
                budget_export_page = odoo_page(e2e_case.role)
                budget_export_wizard_id = execute(budget_export_model, "create", [{
                    "company_id": company_id,
                    "period_from_id": budget_period_id,
                    "period_to_id": budget_period_id,
                    "account_from_id": budget_account_id,
                    "account_to_id": budget_account_id,
                    "print_type": "general_journals",
                    "input_type": "excel",
                    "include_unposted": False,
                    "range_of_display": "journal_items_with_accrual_amount",
                }], {})
                budget_export_file_id = None
                try:
                    budget_export_started = time.perf_counter()
                    budget_export_action_result = execute(
                        budget_export_model, "open_report", [[budget_export_wizard_id]], {},
                    )
                    budget_export_url = budget_export_action_result.get("url", "") \
                        if isinstance(budget_export_action_result, dict) else ""
                    budget_export_query = parse_qs(urlsplit(budget_export_url).query)
                    budget_export_file_id = int(budget_export_query["id"][0]) \
                        if budget_export_query.get("id") else None
                    budget_export_response = budget_export_page.request.get(
                        f"{e2e_context.base_url}{budget_export_url}"
                    ) if budget_export_file_id else None
                    budget_export_body = (
                        budget_export_response.body()
                        if budget_export_response is not None and budget_export_response.ok else b""
                    )
                    budget_export_seconds = time.perf_counter() - budget_export_started
                    budget_export_content_complete = False
                    budget_source_lines = []
                    if budget_export_body:
                        budget_workbook = load_workbook(
                            BytesIO(budget_export_body), data_only=True, read_only=True,
                        )
                        budget_sheet = budget_workbook["预算科目明细账"]
                        budget_rows = list(budget_sheet.iter_rows(values_only=True))
                        budget_header_index = next((index for index, row in enumerate(budget_rows)
                                                     if len(row) >= 7 and row[0] == "期间"
                                                     and row[3] == "凭证编号" and row[5] == "借方"
                                                     and row[6] == "贷方"), None)
                        budget_exported_entries = []
                        if budget_header_index is not None:
                            for row in budget_rows[budget_header_index + 2:]:
                                if len(row) < 7 or (row[0] is None and row[3] is None and row[4] is None):
                                    continue
                                if row[4] in {"期初余额", "调整期初余额", "本期合计", "本月合计", "本年累计"}:
                                    continue
                                budget_exported_entries.append((
                                    str(row[0]), str(row[1]).zfill(2), str(row[2]).zfill(2), str(row[4]),
                                    Decimal(str(row[5] or 0).replace(",", "")).quantize(Decimal("0.01")),
                                    Decimal(str(row[6] or 0).replace(",", "")).quantize(Decimal("0.01")),
                                ))
                        budget_source_lines = execute("budget.account.move.line", "search_read", [
                            budget_line_domain,
                        ], {"fields": ["date", "name", "debit", "credit"], "order": "date, id"})
                        budget_source_entries = Counter(
                            (line["date"][:4], line["date"][5:7], line["date"][8:10],
                             str(line["name"]) if line["name"] else "None",
                             Decimal(str(line["debit"] or 0)).quantize(Decimal("0.01")),
                             Decimal(str(line["credit"] or 0)).quantize(Decimal("0.01")))
                            for line in budget_source_lines
                        )
                        budget_export_content_complete = (
                            budget_sheet.title == "预算科目明细账"
                            and Counter(budget_exported_entries) == budget_source_entries
                        )
                        budget_workbook.close()
                    budget_export_within_threshold = (
                        isinstance(budget_export_action_result, dict)
                        and budget_export_action_result.get("type") == "ir.actions.act_url"
                        and budget_export_action_result.get("target") == "new"
                        and budget_export_query.get("model") == [budget_export_model]
                        and budget_export_query.get("field") == ["file"]
                        and budget_export_file_id is not None
                        and budget_export_response is not None
                        and budget_export_response.ok
                        and len(budget_export_body) > 0
                        and len(budget_source_lines) >= min_rows
                        and budget_export_seconds <= max_seconds
                    )
                finally:
                    if budget_export_file_id is not None:
                        assert execute(budget_export_model, "unlink", [[budget_export_file_id]], {}), \
                            "GL-045 预算账簿临时导出文件未清理"
                    assert execute(budget_export_model, "unlink", [[budget_export_wizard_id]], {}), \
                        "GL-045 预算账簿临时导出向导未清理"
            else:
                pytest.skip("预算模块已启用，但当前期间没有达到项目最小行数的预算科目样本")
        else:
            pytest.skip("预算模块已启用，但预算科目明细账入口未启用")

    record_assertion("budget_ledger_query_when_enabled_meets_project_threshold", budget_within_threshold)
    record_assertion("budget_ledger_pages_when_enabled_are_complete", budget_pages_complete)
    record_assertion("budget_balance_query_when_enabled_meets_project_threshold", budget_balance_within_threshold)
    record_assertion("budget_batch_export_when_enabled_meets_project_threshold", budget_export_within_threshold)
    record_assertion("budget_batch_export_when_enabled_matches_source_rows", budget_export_content_complete)
    assert budget_within_threshold, "预算明细账未在项目响应时限内返回完整结果"
    assert budget_pages_complete, "预算明细账分页或穿透结果存在遗漏或重复"
    assert budget_balance_within_threshold, "预算科目余额表未在项目响应时限内返回所选科目结果"
    assert budget_export_within_threshold, "预算账簿批量导出未在项目响应时限内生成完整文件"
    assert budget_export_content_complete, "预算账簿批量导出明细与来源预算凭证行不一致"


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
