"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


@pytest.mark.parametrize(
    "case_id",
    [
        pytest.param("GL-001-N", marks=pytest.mark.case("GL-001-N")),
        pytest.param("GL-001-O", marks=pytest.mark.case("GL-001-O")),
    ],
)
def test_voucher_roles_respect_company_read_scope(
    case_id, e2e_case, e2e_context, voucher_interface, feature_gate, odoo_rpc, record_assertion,
):
    """先验证授权公司可读，再按环境实际岗位验证跨公司隔离。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    feature_gate.require(
        "dy_fin_acc",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    if case_id.endswith("-N"):
        voucher_interface.require(True, role=e2e_case.role)
    else:
        voucher_interface.require(False, role=e2e_case.role)

    if not e2e_context.roles:
        pytest.skip("环境没有登记可用于总账访问验证的岗位")

    role_users = []
    for role_name in e2e_context.roles:
        role_uid, execute = odoo_rpc(role_name, retry=False)
        role_user, = execute("res.users", "read", [[role_uid]], {
            "fields": ["company_id", "company_ids"],
        })
        role_users.append((role_name, role_uid, execute, role_user))

    source_moves = []
    for role in role_users:
        role_company_id = role[3]["company_id"][0]
        role_companies = set(role[3].get("company_ids", []))
        if role_company_id not in role_companies:
            pytest.skip(f"岗位 {role[0]} 的当前公司不在其授权公司范围内")
        posted_moves = role[2]("account.move", "search", [[
            ["company_id", "=", role_company_id], ["state", "=", "posted"],
        ]], {"order": "id desc", "limit": 1})
        if not posted_moves:
            pytest.skip(f"岗位 {role[0]} 所在公司没有可用于访问矩阵验证的已登账凭证")
        source_moves.append((role, posted_moves[0], role_company_id))

    authorized_company_can_read = all(
        role[2]("account.move", "search_count", [[['id', '=', move_id]]], {}) == 1
        for role, move_id, _company_id in source_moves
    )
    record_assertion("authorized_company_role_can_read_posted_voucher", authorized_company_can_read)
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    assert authorized_company_can_read == expected["authorized_company_role_can_read_posted_voucher"]

    denied_reads = []
    for source, move_id, source_company_id in source_moves:
        for target in role_users:
            if target[0] == source[0] or source_company_id in set(target[3].get("company_ids", [])):
                continue
            try:
                out_of_scope_count = target[2]("account.move", "search_count", [[['id', '=', move_id]]], {})
            except OdooRPCError as error:
                if error.odoo_name not in {"odoo.exceptions.AccessError", "odoo.exceptions.AccessDenied"}:
                    raise
                out_of_scope_count = 0
            denied_reads.append(out_of_scope_count == 0)

    if not denied_reads:
        pytest.skip("当前账套没有已登记且未获源公司授权的岗位，跨公司隔离断言不适用")

    actuals = {
        "out_of_scope_company_role_cannot_read_voucher": all(denied_reads),
    }
    for assertion_id, actual in actuals.items():
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-009-N", True, marks=pytest.mark.case("GL-009-N")),
        pytest.param("GL-009-O", False, marks=pytest.mark.case("GL-009-O")),
    ],
)
def test_voucher_interface_row_editing_and_cancel(
    case_id, new_interface, e2e_case, e2e_context, voucher_interface, feature_gate,
    odoo_rpc, odoo_page, record_assertion,
):
    """验证新旧凭证界面的分录行编辑操作和取消持久化，并清理测试草稿。"""
    import re
    import uuid

    from playwright.sync_api import expect

    assert e2e_case.id == case_id
    feature_gate.require(
        "dy_fin_acc.voucher_action",
        lambda execute: execute(
            "ir.module.data", "search_count", [[
                ["module", "=", "dy_fin_acc"],
                ["name", "=", "action_account_move_new_form" if new_interface else "action_account_move_create"],
            ]], {},
        ) > 0,
        "当前账套没有启用对应版本的凭证入口",
    )
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号没有关联员工，无法创建测试凭证")
    company_id = user["company_id"][0]
    context = (
        {"new_account": True, "type": "financial"}
        if new_interface else {"show_code_and_name": True, "create": True, "finance": True}
    )
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {
        "context": context,
    })
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司缺少可用的凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("默认分类账没有关联科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")
    account_ids = execute("account.account", "search", [[
        ["company_id", "=", company_id],
        ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(account_ids) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算的有效明细科目")

    token = uuid.uuid4().hex[:12]
    reference = f"E2E-GL009-{token}"
    next_reference = f"{reference}-NEXT"
    references = [reference, next_reference] if new_interface else [reference]
    move_domain = [["company_id", "=", company_id], ["create_uid", "=", uid], ["abstract", "in", references]]
    move_ids_before = set(execute("account.move", "search", [move_domain], {}))
    action_name = "action_account_move_new_form" if new_interface else "action_account_move_create"
    action_model, action_id = execute("ir.model.data", "xmlid_to_res_model_res_id", [
        f"dy_fin_acc.{action_name}",
    ], {})
    assert action_model == "ir.actions.act_window" and action_id

    line_values = [
        {"name": reference, "account_id": account_ids[0], "debit": 18.0, "credit": 0.0,
         "line_number": 1, "update_number": 1},
        {"name": reference, "account_id": account_ids[1], "debit": 0.0, "credit": 18.0,
         "line_number": 2, "update_number": 2},
    ]
    move_id = False
    created_move_ids = []
    rows_operated = False
    cancelled_state_preserved = False
    cleaned = False
    navigation_operated = False
    toolbar_state_correct = False
    old_list_reopen_ok = False

    def open_test_voucher(page, current_move_id, current_reference):
        """通过新旧界面的真实列表和表单入口重新打开本次测试凭证。"""
        nonlocal old_list_reopen_ok
        url = f"{e2e_context.base_url}/web#action={action_id}&model=account.move"
        if not new_interface:
            page.goto(f"{url}&view_type=list")
            search = page.locator(".o_searchview_input")
            search.fill(current_reference)
            search.press("End")
            page.locator(".o_searchview_autocomplete").get_by_text(
                re.compile(r"Abstract|摘要", re.I)
            ).click()
            row = page.locator("tr.o_data_row").filter(has_text=current_reference)
            expect(row).to_have_count(1)
            row.click()
            expect(page.locator('.o_form_view [name="abstract"]')).to_have_text(current_reference)
            old_list_reopen_ok = True
            return
        page.goto(f"{url}&view_type=list")
        search = page.locator(".o_searchview_input")
        search.fill(reference)
        search.press("End")
        page.locator(".o_searchview_autocomplete").get_by_text(re.compile(r"Abstract|摘要", re.I)).click()
        page.locator("tr.o_data_row").filter(has_text=current_reference).click()
        expect(page.locator("#financial_account").get_by_text(current_reference, exact=True).first).to_be_visible()

    try:
        if new_interface:
            for current_reference in references:
                current_lines = [
                    {**line, "name": current_reference,
                     "move_lines": [{
                         "line_number": line["line_number"], "update_number": line["update_number"],
                         "debit": line["debit"], "credit": line["credit"],
                     }]}
                    for line in line_values
                ]
                result = execute("account.move.new.form", "create_move_new_form", [{
                    "save_mode": "create",
                    "company_id": company_id,
                    "current_time": defaults["date"],
                    "gl_journal_id": journal_id,
                    "voucher_type_id": journal["voucher_type_id"][0],
                    "originator_id": user["employee_ids"][0],
                    "attm_num": 1 if journal["check_attachment"] else 0,
                    "financial_datas": current_lines,
                }], {"context": context})
                created_id = result.get("financial_move_id")
                if not created_id:
                    raise AssertionError("新版凭证入口没有返回本次导航测试凭证编号")
                created_move_ids.append(created_id)
            move_id = created_move_ids[-1]
        else:
            move_id = execute("account.move", "create", [{
                **defaults,
                "period_id": periods[0],
                "abstract": reference,
                "voucher_type_id": journal["voucher_type_id"][0],
                "originator_id": user["employee_ids"][0],
                "attachment_number": 1 if journal["check_attachment"] else 0,
                "line_ids": [[0, 0, line] for line in line_values],
            }], {"context": context})
            created_move_ids.append(move_id)
        if not move_id:
            raise AssertionError("凭证保存入口没有返回测试凭证编号")

        page = odoo_page(e2e_case.role)
        current_reference = next_reference if new_interface else reference
        open_test_voucher(page, move_id, current_reference)
        if new_interface:
            expect(page.locator("button#edit")).to_be_visible()
            expect(page.locator("button#save")).to_be_hidden()
            expect(page.locator("button#cancel")).to_be_hidden()
            page.locator(".page-buttons button[data-type='next']").click()
            expect(page.locator("#financial_account").get_by_text(reference, exact=True).first).to_be_visible()
            page.locator(".page-buttons button[data-type='prev']").click()
            expect(page.locator("#financial_account").get_by_text(next_reference, exact=True).first).to_be_visible()
            navigation_operated = True
            page.locator("button#edit").click()
            expect(page.locator("button#edit")).to_be_hidden()
            expect(page.locator("button#save")).to_be_visible()
            expect(page.locator("button#cancel")).to_be_visible()
            toolbar_state_correct = True
            rows = page.locator("#financial_account tbody tr.row_tr")
            expect(rows).to_have_count(2)
            page.locator("#financial_account button.add_row").click()
            expect(rows).to_have_count(3)
            page.locator("#financial_account tbody tr.row_tr").first.locator(
                "button.copy_account_line"
            ).click()
            expect(rows).to_have_count(4)
            rows.last.locator("button.fa-trash-o").click()
            expect(rows).to_have_count(3)
            rows.last.locator("button.fa-trash-o").click()
            expect(rows).to_have_count(2)
            rows_operated = True
            page.locator("button#cancel").click()
        else:
            expect(page.locator(".o_form_button_edit")).to_be_visible()
            page.locator(".o_form_button_edit").click()
            rows = page.locator("#analytic1 tr.o_data_row")
            expect(rows).to_have_count(2)
            page.locator("#analytic1 .o_field_x2many_list_row_add a").click()
            expect(rows).to_have_count(3)
            rows.last.locator(".o_list_record_remove button").click()
            expect(rows).to_have_count(2)
            rows_operated = True
            page.locator(".o_form_button_cancel").click()

        page.goto(f"{e2e_context.base_url}/web")
        open_test_voucher(page, move_id, current_reference)
        current_move, = execute("account.move", "read", [[move_id]], {
            "fields": ["state", "abstract", "line_ids"],
        })
        current_lines = execute("account.move.line", "read", [current_move["line_ids"]], {
            "fields": ["name", "account_id", "debit", "credit"],
        })
        cancelled_state_preserved = (
            current_move["state"] == "created" and current_move["abstract"] == current_reference
            and len(current_lines) == 2
            and {(line["account_id"][0], line["debit"], line["credit"]) for line in current_lines}
            == {(account_ids[0], 18.0, 0.0), (account_ids[1], 0.0, 18.0)}
        )
    finally:
        owned_move_ids = set(execute("account.move", "search", [move_domain], {})) - move_ids_before
        if owned_move_ids:
            owned_moves = execute("account.move", "read", [list(owned_move_ids)], {"fields": ["state"]})
            assert all(move["state"] == "created" for move in owned_moves), \
                "凭证界面用例只清理本次创建的草稿"
            execute("account.move", "unlink", [list(owned_move_ids)], {})
        cleaned = set(execute("account.move", "search", [move_domain], {})) == move_ids_before

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    if new_interface:
        assertion_ids = (
            "new_interface_rows_can_be_added_copied_and_deleted",
            "cancelled_new_interface_edits_preserve_saved_voucher",
            "new_interface_test_voucher_is_cleaned",
            "new_interface_previous_next_navigates_between_vouchers",
            "new_interface_toolbar_tracks_edit_state",
        )
        assertion_values = (rows_operated, cancelled_state_preserved, cleaned,
                            navigation_operated, toolbar_state_correct)
    else:
        assertion_ids = (
            "old_interface_rows_can_be_added_and_deleted",
            "cancelled_old_interface_edits_preserve_saved_voucher",
            "old_interface_test_voucher_is_cleaned",
            "old_interface_list_filter_reopens_same_voucher",
        )
        assertion_values = (rows_operated, cancelled_state_preserved, cleaned, old_list_reopen_ok)
    for assertion_id, actual in zip(assertion_ids, assertion_values):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    "case_id,new_interface",
    [
        pytest.param("GL-008-N", True, marks=pytest.mark.case("GL-008-N")),
        pytest.param("GL-008-O", False, marks=pytest.mark.case("GL-008-O")),
    ],
)
def test_copy_posted_voucher_to_new_draft(case_id, new_interface, e2e_case, voucher_interface,
                                          odoo_rpc, record_assertion):
    """经新旧界面复制已登账凭证，核对新草稿分录且确保源凭证未变。"""
    from decimal import Decimal

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前操作账号未关联员工，无法由复制向导创建凭证")
    company_id = user["company_id"][0]
    moves = execute("account.move", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "posted"], ["equal", "=", True],
        ["budget_account_id", "=", False],
    ]], {"fields": ["date", "number", "new_number", "abstract", "attachment_number", "journal_id",
                   "voucher_type_id",
                   "period_id", "state", "equal", "line_ids", "budget_account_id"],
        "order": "date desc, id desc", "limit": 20})
    selected = None
    for candidate in moves:
        lines = execute("account.move.line", "read", [candidate["line_ids"]], {
            "fields": ["name", "account_id", "debit", "credit", "line_number", "update_number"],
        })
        debit = sum((Decimal(str(line["debit"] or 0)) for line in lines), Decimal(0))
        credit = sum((Decimal(str(line["credit"] or 0)) for line in lines), Decimal(0))
        if len(lines) >= 2 and debit == credit and debit > 0:
            selected = candidate, lines
            break
    if not selected:
        pytest.skip("当前公司没有可复制且未关联预算凭证的已登账平衡凭证")

    source, source_lines = selected
    source_id = source["id"]
    source_snapshot = {
        "date": source["date"], "number": source["number"], "new_number": source["new_number"],
        "abstract": source["abstract"], "attachment_number": source["attachment_number"],
        "state": source["state"], "equal": source["equal"], "line_ids": source["line_ids"],
    }
    expected_lines = sorted(
        (line["name"], line["account_id"][0], line["debit"], line["credit"])
        for line in source_lines
    )
    context = (
        {"new_account": True, "type": "financial", "active_id": source_id}
        if new_interface else {"show_code_and_name": True, "create": True, "finance": True, "active_id": source_id}
    )
    copy_wizard_model = "dy.fin.acc.account.move.copy.wizard"
    wizard_id = False
    copied_move_id = False
    copied_domain = [["id", "=", False]]
    previous_copy_ids = set()
    copy_created = False
    copied_entries_match = False
    source_unchanged = False
    cleanup_ok = False

    try:
        if new_interface:
            action = execute("account.move.new.form", "new_copy_data", [source_id, "financial"], {
                "context": context,
            })
        else:
            action = execute("account.move", "copy_button", [[source_id]], {"context": context})
        if action.get("res_model") != copy_wizard_model:
            raise AssertionError("凭证复制入口没有打开复制向导")
        wizard_context = dict(action.get("context") or {})
        wizard_context.update(context)
        period_id = source["period_id"][0]
        period, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["date_from", "date_to", "state"],
        })
        if period["state"] != "open":
            open_periods = execute("dy.fin.account.period", "search_read", [[
                ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
            ]], {"fields": ["date_from", "date_to"], "order": "order_sequence desc", "limit": 1})
            if not open_periods:
                pytest.skip("当前公司没有可供复制目标凭证使用的开放期间")
            copy_date = open_periods[0]["date_from"]
        else:
            copy_date = source["date"]
        copied_domain = [
            ["company_id", "=", company_id], ["abstract", "=", source["abstract"]],
            ["date", "=", copy_date],
        ]
        previous_copy_ids = set(execute("account.move", "search", [copied_domain], {}))
        wizard_id = execute(copy_wizard_model, "create", [{"date": copy_date}], {"context": wizard_context})
        result = execute(copy_wizard_model, "copy_move", [[wizard_id]], {"context": wizard_context})
        copied_move_id = result.get("res_id") if isinstance(result, dict) else False
        if not copied_move_id:
            new_copy_ids = set(execute("account.move", "search", [copied_domain], {})) - previous_copy_ids
            if len(new_copy_ids) == 1:
                copied_move_id = new_copy_ids.pop()
        if copied_move_id and copied_move_id != source_id:
            copied, = execute("account.move", "read", [[copied_move_id]], {
                "fields": ["state", "equal", "date", "number", "new_number", "abstract", "attachment_number",
                           "line_ids", "budget_account_id", "period_id", "journal_id", "voucher_type_id"],
            })
            copied_lines = execute("account.move.line", "read", [copied["line_ids"]], {
                "fields": ["name", "account_id", "debit", "credit"],
            })
            actual_lines = sorted(
                (line["name"], line["account_id"][0], line["debit"], line["credit"])
                for line in copied_lines
            )
            same_number_count = execute("account.move", "search_count", [[
                ["company_id", "=", company_id], ["period_id", "=", copied["period_id"][0]],
                ["journal_id", "=", copied["journal_id"][0]], ["number", "=", copied["number"]],
                ["id", "!=", copied_move_id],
            ]], {})
            copy_created = (
                copied["state"] == "created" and copied["equal"] is True
                and copied["date"] == copy_date and same_number_count == 0
                and copied["abstract"] == source["abstract"]
                and copied["voucher_type_id"][0] == source.get("voucher_type_id", [None])[0]
                and copied.get("budget_account_id") is False
            )
            copied_entries_match = actual_lines == expected_lines
        current_source, = execute("account.move", "read", [[source_id]], {
            "fields": ["date", "number", "new_number", "abstract", "attachment_number", "state", "equal", "line_ids"],
        })
        source_unchanged = all(current_source[key] == value for key, value in source_snapshot.items())
    finally:
        # 复制过程只会新增目标草稿；若状态异常则拒绝自动删除，保留人工排查证据。
        if copied_move_id:
            copied_exists = execute("account.move", "search_count", [[['id', '=', copied_move_id]]], {}) > 0
            if copied_exists:
                copied_state, = execute("account.move", "read", [[copied_move_id]], {"fields": ["state"]})
                assert copied_state["state"] == "created", "复制结果不是草稿，拒绝自动删除"
                execute("account.move", "unlink", [[copied_move_id]], {})
        if wizard_id and execute(copy_wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) > 0:
            execute(copy_wizard_model, "unlink", [[wizard_id]], {})
        cleanup_ok = (
            execute("account.move", "search_count", [[['id', '=', copied_move_id]]], {}) == 0
            if copied_move_id else not (set(execute("account.move", "search", [copied_domain], {})) - previous_copy_ids)
        )

    # 将复制状态、分录保真、来源不变及清理情况逐项写入结构化报告。
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("copy_creates_new_balanced_draft", copy_created),
        ("copied_entries_match_source_voucher", copied_entries_match),
        ("source_voucher_is_unchanged", source_unchanged),
        ("copied_draft_is_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    "case_id,new_interface",
    [
        pytest.param("GL-010-N", True, marks=pytest.mark.case("GL-010-N")),
        pytest.param("GL-010-O", False, marks=pytest.mark.case("GL-010-O")),
    ],
)
def test_new_drafts_receive_unique_period_numbers(case_id, new_interface, e2e_case, e2e_context,
                                                  voucher_interface, odoo_rpc, record_assertion):
    """并发通过新旧入口创建草稿，验证编号有效且在期间分类账内唯一。"""
    from concurrent.futures import ThreadPoolExecutor
    import uuid

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建和清理编号样本")
    company_id = user["company_id"][0]
    context = (
        {"new_account": True, "type": "financial"}
        if new_interface else {"show_code_and_name": True, "create": True, "finance": True}
    )
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {
        "context": context,
    })
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司缺少凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("默认分类账没有关联科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有开放常规期间")
    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算或外币的有效明细科目")

    period_id = periods[0]
    token = uuid.uuid4().hex[:12]
    references = [f"E2E-GL010-{token}-{index}" for index in (1, 2)]
    domains = [
        [["company_id", "=", company_id], ["create_uid", "=", uid], ["abstract", "=", reference]]
        for reference in references
    ]
    created_ids = []
    drafts_numbered = False
    numbers_unique = False
    cleanup_ok = False
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def create_draft(reference):
        """在线程内建立独立 RPC 连接并调用当前界面的真实保存入口。"""
        thread_uid, thread_execute = odoo_rpc(e2e_case.role, retry=False)
        if thread_uid != uid:
            raise AssertionError("并发建单连接解析到了不同的制单账号")
        if new_interface:
            result = thread_execute("account.move.new.form", "create_move_new_form", [{
                "save_mode": "create", "company_id": company_id, "current_time": defaults["date"],
                "gl_journal_id": journal_id, "voucher_type_id": journal["voucher_type_id"][0],
                "originator_id": user["employee_ids"][0],
                "attm_num": 1 if journal["check_attachment"] else 0,
                "financial_datas": [
                    {"name": reference, "account_id": accounts[0], "debit": 10.0, "credit": 0.0,
                     "line_number": 1, "update_number": 1,
                     "move_lines": [{"line_number": 1, "update_number": 1, "debit": 10.0, "credit": 0.0}]},
                    {"name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 10.0,
                     "line_number": 2, "update_number": 2,
                     "move_lines": [{"line_number": 2, "update_number": 2, "debit": 0.0, "credit": 10.0}]},
                ],
            }], {"context": context})
            return result.get("financial_move_id")
        return thread_execute("account.move", "create", [{
            **defaults, "period_id": period_id, "abstract": reference,
            "voucher_type_id": journal["voucher_type_id"][0],
            "originator_id": user["employee_ids"][0],
            "attachment_number": 1 if journal["check_attachment"] else 0,
            "line_ids": [
                [0, 0, {"name": reference, "account_id": accounts[0], "debit": 10.0, "credit": 0.0,
                       "line_number": 10, "update_number": 1}],
                [0, 0, {"name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 10.0,
                       "line_number": 20, "update_number": 2}],
            ],
        }], {"context": context})

    try:
        # 每个线程使用独立 RPC 会话，让两次编号分配确实发生并发竞争。
        with ThreadPoolExecutor(max_workers=len(references)) as executor:
            futures = [executor.submit(create_draft, reference) for reference in references]
            move_ids = [future.result() for future in futures]
        for move_id in move_ids:
            if not move_id:
                raise AssertionError("凭证保存入口未返回新凭证编号")
            created_ids.append(move_id)
        moves = execute("account.move", "read", [created_ids], {
            "fields": ["state", "equal", "company_id", "period_id", "journal_id", "number", "new_number"],
        })
        drafts_numbered = (
            len(moves) == 2
            and all(move["state"] == "created" and move["equal"] is True
                    and move["company_id"][0] == company_id and move["period_id"][0] == period_id
                    and move["journal_id"][0] == journal_id and move["number"] > 0
                    and move.get("new_number") not in (False, None, "") for move in moves)
        )
        numbers_unique = (
            len({(move["period_id"][0], move["journal_id"][0], move["number"]) for move in moves}) == 2
            and all(execute("account.move", "search_count", [[
                ["company_id", "=", company_id], ["period_id", "=", period_id],
                ["journal_id", "=", journal_id], ["number", "=", move["number"]],
            ]], {}) == 1 for move in moves)
        )
    finally:
        # 只删除带本次唯一摘要的草稿，避免改动任何既有凭证。
        for domain in domains:
            owned = execute("account.move", "search", [domain], {})
            if owned:
                states = execute("account.move", "read", [owned], {"fields": ["state"]})
                assert all(move["state"] == "created" for move in states), "编号样本出现非草稿凭证"
                execute("account.move", "unlink", [owned], {})
        cleanup_ok = all(execute("account.move", "search_count", [domain], {}) == 0 for domain in domains)

    # 编号期间归属、唯一性及记录清理均逐项回写标准用例报告。
    for assertion_id, actual in (
        ("drafts_receive_numbers_in_selected_period", drafts_numbered),
        ("numbers_are_unique_within_period_and_journal", numbers_unique),
        ("numbering_test_vouchers_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-007-N", True, marks=pytest.mark.case("GL-007-N")),
        pytest.param("GL-007-O", False, marks=pytest.mark.case("GL-007-O")),
    ],
)
def test_reposting_posted_voucher_is_rejected(case_id, new_interface, e2e_case, voucher_interface,
                                               odoo_rpc, record_assertion):
    """尝试对现有已登账凭证重复登账，确认拒绝且凭证及日志均不变。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]

    # 选择当前公司真实已登账样本，只读取核验状态所需字段。
    moves = execute("account.move", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "posted"],
    ]], {"fields": ["state", "line_ids"], "order": "id desc", "limit": 20})
    if not moves:
        pytest.skip("当前公司没有可验证重复登账保护的已登账凭证")
    move = moves[0]
    log_domain = [["finance_type", "=", "fin"], ["move_id", "=", str(move["id"])],
                  ["function_name", "=", "action_post"], ["post_type", "=", "post"]]
    logs_before = execute("dy.fin.acc.move.post.log", "search_count", [log_domain], {})
    if not logs_before:
        pytest.skip("所选已登账凭证没有原始登账日志，无法核对重复操作未新增日志")

    # action_post 对 posted 状态在任何写入和余额更新之前抛出校验错误。
    rejected = False
    try:
        execute("account.move", "action_post", [[move["id"]]], {})
    except OdooRPCError:
        rejected = True
    after, = execute("account.move", "read", [[move["id"]]], {"fields": ["state", "line_ids"]})
    logs_after = execute("dy.fin.acc.move.post.log", "search_count", [log_domain], {})
    unchanged = after["state"] == "posted" and after["line_ids"] == move["line_ids"] and logs_after == logs_before

    # 将拒绝结果与未发生任何凭证分录或登账日志变更分别记录。
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("repeat_post_is_rejected", rejected),
        ("posted_voucher_and_post_log_are_unchanged", unchanged),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
