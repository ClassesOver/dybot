"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import re
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from dybot.runtime.runner import OdooRPCError


def _read_one(execute, model, record_id, fields):
    rows = execute(model, "read", [[record_id]], {"fields": fields})
    assert len(rows) == 1 and rows[0]["id"] == record_id
    return rows[0]


def _many2one_id(value):
    return value[0] if isinstance(value, (list, tuple)) else value


def _open_draft(page, base_url, action_id, new_interface, move_id, reference):
    """通过各版本实际使用的入口打开唯一测试凭证。"""
    url = f"{base_url}/web#action={action_id}&model=account.move"
    if not new_interface:
        # 旧版使用标准表单，可按凭证 ID 打开。
        page.goto(f"{url}&view_type=form&id={move_id}")
        expect(page.locator('.o_form_view [name="abstract"]')).to_have_text(reference)
        return
    # 新版从列表进入自定义页面，用唯一摘要定位本次创建的凭证。
    page.goto(f"{url}&view_type=list")
    search = page.locator(".o_searchview_input")
    search.fill(reference)
    # Odoo 12 在抬键事件中触发搜索建议，单独填值不会打开建议菜单。
    search.press("End")
    page.locator(".o_searchview_autocomplete").get_by_text(re.compile(r"Abstract|摘要", re.I)).click()
    page.locator("tr.o_data_row").filter(has_text=reference).click()
    expect(page.locator("#financial_account").get_by_text(reference, exact=True).first).to_be_visible()


def _discard_attachment_edit(page, base_url, action_id, new_interface, move_id, reference):
    """在对应界面修改附件张数，取消编辑并重新打开同一张凭证。"""
    _open_draft(page, base_url, action_id, new_interface, move_id, reference)
    edit = page.locator("button#edit" if new_interface else ".o_form_button_edit")
    discard = page.locator("button#cancel" if new_interface else ".o_form_button_cancel")
    edit.click()
    attachment = page.locator('#attm_num' if new_interface else '.o_form_view input[name="attachment_number"]')
    expect(attachment).to_have_value("1")
    attachment.fill("2")
    attachment.press("Tab")
    expect(attachment).to_have_value("2")
    discard.click()
    expect(edit).to_be_visible()
    # 退出后再打开，确保浏览器从 Odoo 重新读取该凭证。
    page.goto(f"{base_url}/web")
    _open_draft(page, base_url, action_id, new_interface, move_id, reference)
    if new_interface:
        expect(attachment).to_have_value("1")
    else:
        expect(page.locator('.o_form_view [name="attachment_number"]')).to_have_text("1")


@pytest.fixture
def financial_setup(new_interface, e2e_case, feature_gate, voucher_interface, odoo_rpc):
    """按界面和当前公司准备可安全创建、清理的凭证数据。"""
    action_name = "action_account_move_new_form" if new_interface else "action_account_move_create"
    # 凭证岗位可读取菜单动作的外部 ID，无需访问仅管理员可读的模块表。
    feature_gate.require(
        f"dy_fin_acc.{action_name}",
        lambda execute: execute(
            "ir.model.data", "search_count",
            [[["module", "=", "dy_fin_acc"], ["name", "=", action_name]]], {},
        ) > 0,
        "当前数据库没有启用对应的财务凭证入口",
    )
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    action_context = (
        {"new_account": True, "type": "financial"}
        if new_interface else {"show_code_and_name": True, "create": True, "finance": True}
    )

    user = _read_one(execute, "res.users", uid, ["company_id", "employee_ids"])
    if not user["employee_ids"]:
        pytest.skip("制单账号须关联员工，才能创建和清理测试凭证")
    company_id = _many2one_id(user["company_id"])
    if not execute("dy.fin.account.period", "search_count", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {}):
        pytest.skip("当前公司须有开放的常规会计期间")

    # 用当前公司配置的默认日期和分类账准备凭证，避免硬编码项目数据。
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]],
                       {"context": action_context})
    assert defaults.get("company_id") == company_id
    assert defaults.get("date"), "Odoo 未返回默认凭证日期"
    if not defaults.get("journal_id"):
        pytest.skip("当前公司须配置默认分类账")
    journal = _read_one(execute, "account.journal", defaults["journal_id"],
                        ["account_structure_id", "voucher_type_id", "default_originator_id", "allow_edit_not_originator",
                         "allow_total_amount_be_zero", "allow_self_approve", "to_check", "to_sign"])
    voucher_type = _many2one_id(journal["voucher_type_id"])
    if not voucher_type:
        pytest.skip("默认分类账须配置凭证类别")
    default_originator = _many2one_id(journal["default_originator_id"])
    if new_interface and default_originator and default_originator != uid and not journal["allow_edit_not_originator"]:
        pytest.skip("默认分类账须允许测试账号编辑和删除本次创建的新版凭证")

    accounts = execute("account.account", "search", [[
        ["account_structure_id", "=", _many2one_id(journal["account_structure_id"])],
        ["company_id", "=", company_id], ["type", "=", "other"], ["active_flag", "=", True],
        ["analytic_plan_id", "=", False], ["partner_unit_ids", "=", False],
        ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"limit": 2, "order": "id"})
    if len(accounts) != 2:
        pytest.skip("须有两个无需填写辅助信息的有效明细科目")
    return SimpleNamespace(execute=execute, uid=uid, company_id=company_id, defaults=defaults, journal=journal,
                           voucher_type=voucher_type, accounts=accounts, originator=user["employee_ids"][0],
                           action_name=action_name, context=action_context, new_interface=new_interface)


def _reference(run_reference, case_id):
    # 摘要同时用于界面定位和写入响应丢失后的清理，仅保留安全字符。
    run_label = re.sub(r"[^A-Za-z0-9_-]", "-", run_reference)[:32]
    return f"{run_label}-{case_id}-{uuid4().hex[:12]}"


def _create_voucher(setup, reference, amounts):
    entries = [{"account_id": account, "debit": debit, "credit": credit, "name": reference,
                "line_number": number * 10, "update_number": number}
               for number, (account, (debit, credit)) in enumerate(zip(setup.accounts, amounts), 1)]
    if setup.new_interface:
        # 新版保存经过专用方法，同时生成汇总行和明细行。
        saved = setup.execute("account.move.new.form", "create_move_new_form", [{
            "save_mode": "create", "company_id": setup.company_id, "current_time": setup.defaults["date"],
            "gl_journal_id": setup.defaults["journal_id"], "voucher_type_id": setup.voucher_type,
            "originator_id": setup.originator, "attm_num": 1, "financial_datas": entries,
        }], {"context": setup.context})
        assert saved["state"] == "success" and saved["financial_move_id"]
        return saved["financial_move_id"]
    return setup.execute("account.move", "create", [{
        **setup.defaults, "abstract": reference, "attachment_number": 1,
        "originator_id": setup.originator, "voucher_type_id": setup.voucher_type,
        "line_ids": [[0, 0, entry] for entry in entries],
    }], {"context": setup.context})


@contextmanager
def _owned_vouchers(setup, reference):
    """只查找当前账号在本公司以本次唯一摘要创建的凭证。"""
    execute = setup.execute
    domain = [["company_id", "=", setup.company_id], ["abstract", "=", reference],
              ["create_uid", "=", setup.uid]]
    try:
        yield domain
    finally:
        ids = execute("account.move", "search", [domain], {})
        for move_id in ids:
            # 按业务动作撤回已发生的状态变更，再删除草稿；避免直接写状态绕过账簿更新。
            for state, method in (("posted", "action_cancel_post"), ("signed", "action_cancel_sign"),
                                  ("checked", "action_cancel_checkout")):
                if _read_one(execute, "account.move", move_id, ["state"])["state"] == state:
                    execute("account.move", method, [[move_id]], {"context": setup.context})
            assert _read_one(execute, "account.move", move_id, ["state"])["state"] == "created"
        if ids:
            assert execute("account.move", "unlink", [ids], {})
            assert not execute("account.move", "search_count", [domain], {})


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-002-N")),
        pytest.param(False, marks=pytest.mark.case("GL-002-O")),
    ],
)
def test_save_financial_draft(new_interface, e2e_case, e2e_context, financial_setup, odoo_page, record_assertion):
    """验证草稿保存结果及取消编辑后的持久化状态。"""
    setup = financial_setup
    execute = setup.execute
    reference = _reference(e2e_context.reference, e2e_case.id)
    amounts = [(10.0, 0.0), (0.0, 10.0)]
    expected_lines = sorted((account, debit, credit, reference)
                            for account, (debit, credit) in zip(setup.accounts, amounts))
    action_model, action_id = execute("ir.model.data", "xmlid_to_res_model_res_id",
                                     [f"dy_fin_acc.{setup.action_name}"], {})
    assert action_model == "ir.actions.act_window" and action_id
    page = odoo_page(e2e_case.role)
    with _owned_vouchers(setup, reference):
        move_id = _create_voucher(setup, reference, amounts)
        fields = ["date", "company_id", "journal_id", "voucher_type_id", "state", "abstract",
                  "attachment_number", "line_ids"]
        move = _read_one(execute, "account.move", move_id, fields)
        line_fields = {"fields": ["account_id", "debit", "credit", "name", "move_id"]}
        lines = execute("account.move.line", "read", [move["line_ids"]], line_fields)
        header_matches = (
            move["date"] == setup.defaults["date"] and _many2one_id(move["company_id"]) == setup.company_id
            and _many2one_id(move["journal_id"]) == setup.defaults["journal_id"]
            and _many2one_id(move["voucher_type_id"]) == setup.voucher_type and move["abstract"] == reference
        )
        actual_lines = sorted((_many2one_id(line["account_id"]), line["debit"], line["credit"], line["name"])
                              for line in lines)
        lines_match = actual_lines == expected_lines and all(_many2one_id(line["move_id"]) == move_id for line in lines)
        actuals = {"draft_state": move["state"], "saved_header_matches": header_matches,
                   "saved_lines_match": lines_match}
        expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
        for assertion_id, actual in actuals.items():
            record_assertion(assertion_id, actual)
        assert actuals == {assertion_id: expected[assertion_id] for assertion_id in actuals}
        _discard_attachment_edit(page, e2e_context.base_url, action_id, new_interface, move_id, reference)
        reopened = _read_one(execute, "account.move", move_id, fields)
        reopened_lines = execute("account.move.line", "read", [reopened["line_ids"]], line_fields)
        unchanged = reopened == move and reopened_lines == lines
    record_assertion("discard_preserves_draft", unchanged)
    assert unchanged == expected["discard_preserves_draft"]


def _voucher_action(setup, move_id, method):
    # 新版按钮通过专用方法转发，旧版表单直接调用凭证模型的方法。
    if setup.new_interface:
        return setup.execute("account.move.new.form", "button_functions", [
            {"financial_move_id": move_id, "function": method},
        ], {"context": setup.context})
    return setup.execute("account.move", method, [[move_id]], {"context": setup.context})


def _matches_validation(error, messages):
    # 只有明确的业务校验算作拦截；网络、权限和其他业务错误继续报告失败。
    if error.odoo_name != "odoo.exceptions.ValidationError" or not isinstance(error.odoo_message, str):
        return False
    return any(message in error.odoo_message for message in messages)


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-003-N")),
        pytest.param(False, marks=pytest.mark.case("GL-003-O")),
    ],
)
def test_financial_amount_validation(e2e_case, e2e_context, financial_setup, record_assertion):
    """逐个保存金额样本，检查分类账规则、审核拦截和登账结果。"""
    setup = financial_setup
    execute = setup.execute
    journal = setup.journal
    # 未配置独立审核人时，只在项目允许自审的分类账验证审核步骤。
    if journal["to_check"] and setup.uid != 1 and not journal["allow_self_approve"]:
        pytest.skip("默认分类账要求审核且禁止自审，须提供可用于本用例的审核配置")
    company = _read_one(execute, "res.company", setup.company_id, ["currency_id"])
    currency = _read_one(execute, "res.currency", _many2one_id(company["currency_id"]), ["decimal_places"])
    if currency["decimal_places"] != 2:
        pytest.skip("本用例的一分边界样本需要两位小数的记账本位币")

    samples = (
        ("balanced", [(10.0, 0.0), (0.0, 10.0)], True),
        ("unbalanced", [(10.0, 0.0), (0.0, 8.0)], False),
        ("one_sided", [(10.0, 0.0), (5.0, 0.0)], False),
        ("zero", [(0.0, 0.0), (0.0, 0.0)], False),
        ("precision_boundary", [(10.01, 0.0), (0.0, 10.0)], False),
    )
    refusals = {
        "action_checkout": ("The amount of the certificate borrowing party is not equal",
                            "Unbalanced credentials are not allowed to be audited", "借贷方的金额不相等", "不平衡凭证不允许审核"),
        "action_post": ("Unbalanced credentials are not allowed to be posted",
                        "can not validate a non-balanced entry", "不平衡凭证不允许登账"),
    }
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for sample, amounts, balanced in samples:
        reference = _reference(e2e_context.reference, f"{e2e_case.id}-{sample}")
        must_reject_zero = sample == "zero" and not journal["allow_total_amount_be_zero"]
        with _owned_vouchers(setup, reference) as domain:
            try:
                move_id = _create_voucher(setup, reference, amounts)
            except OdooRPCError as error:
                zero_messages = ("The amount of the voucher line is 0 and cannot be saved",
                                 "凭证行金额为0", "凭证金额为0")
                if sample != "zero" or not _matches_validation(error, zero_messages):
                    raise
                actual = must_reject_zero and execute("account.move", "search_count", [domain], {}) == 0
            else:
                move = _read_one(execute, "account.move", move_id, ["state", "equal", "line_ids"])
                lines = execute("account.move.line", "read", [move["line_ids"]], {"fields": ["debit", "credit"]})
                actual = (not must_reject_zero and move["state"] == "created" and move["equal"] is balanced
                          and sorted((line["debit"], line["credit"]) for line in lines) == sorted(amounts))
                # 零金额允许保存时仍是不平衡草稿。审核按分类账流程执行，另验证违规凭证无法直接登账。
                steps = []
                if journal["to_check"]:
                    steps.append(("action_checkout", "checked"))
                if balanced and journal["to_sign"]:
                    steps.append(("action_sign", "signed"))
                steps.append(("action_post", "posted"))
                if actual:
                    for method, next_state in steps:
                        try:
                            _voucher_action(setup, move_id, method)
                        except OdooRPCError as error:
                            if balanced or not _matches_validation(error, refusals[method]):
                                raise
                        else:
                            # 弹窗也可能返回成功的 RPC 响应，禁止将意外执行成功视为规则验证通过。
                            if not balanced:
                                actual = False
                        state = _read_one(execute, "account.move", move_id, ["state"])["state"]
                        if state != (next_state if balanced else "created"):
                            actual = False
                            break
        record_assertion(sample, actual)
        assert actual == expected[sample], f"金额样本 {sample} 的保存或流转结果不符合预期"


def _account_picker_results(page, account_input, code):
    # 等待当前搜索词对应的真实 RPC 响应，避免读取上一次搜索的候选项。
    def account_search(response):
        request = response.request
        if request.method != "POST" or "/web/dataset/call_kw" not in request.url:
            return False
        params = request.post_data_json.get("params", {})
        return (params.get("model") == "account.account" and params.get("method") == "name_search"
                and params.get("kwargs", {}).get("name") == code)

    with page.expect_response(account_search) as search:
        account_input.fill(code)
        account_input.press("End")
    payload = search.value.json()
    assert search.value.ok and "error" not in payload, "科目检索没有返回有效结果"
    kwargs = search.value.request.post_data_json["params"]["kwargs"]
    return payload["result"], kwargs


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-004-N")),
        pytest.param(False, marks=pytest.mark.case("GL-004-O")),
    ],
)
def test_financial_required_fields_and_account_picker(
    new_interface, e2e_case, e2e_context, financial_setup, odoo_page, record_assertion,
):
    """通过实际表单验证必填字段及制单账号可用的科目范围。"""
    setup = financial_setup
    execute = setup.execute
    _, action_id = execute("ir.model.data", "xmlid_to_res_model_res_id", [f"dy_fin_acc.{setup.action_name}"], {})
    reference = _reference(e2e_context.reference, e2e_case.id)
    valid = _read_one(execute, "account.account", setup.accounts[0], ["code"])
    # 只读取现有科目作为样本，不修改科目状态或公司归属。
    candidates = (
        ("inactive_account_excluded", [["active_flag", "=", False], ["type", "!=", "view"],
                                       ["company_id", "=", setup.company_id]]),
        ("parent_account_excluded", [["type", "=", "view"], ["active_flag", "=", True],
                                     ["company_id", "=", setup.company_id]]),
        ("other_company_account_excluded", [["company_id", "!=", setup.company_id],
                                             ["type", "=", "other"], ["active_flag", "=", True],
                                             ["analytic_plan_id", "=", False], ["partner_unit_ids", "=", False],
                                             ["cash_flow_st_required", "=", False], ["currency_id", "=", False]]),
    )
    page = odoo_page(e2e_case.role)
    actuals = {}
    missing_samples = []
    other_company_account = None
    with _owned_vouchers(setup, reference):
        move_id = _create_voucher(setup, reference, [(10.0, 0.0), (0.0, 10.0)])
        _open_draft(page, e2e_context.base_url, action_id, new_interface, move_id, reference)
        edit = page.locator("button#edit" if new_interface else ".o_form_button_edit")
        edit.click()
        if new_interface:
            row = page.locator("#financial_account tbody tr.financial").first
            required_field = row.locator('[data-field_name="name"]')
            required_field.locator("input").fill("")
            page.locator("button#save").click()
            expect(required_field).to_have_class(re.compile(r"\bo_field_invalid\b"))
        else:
            required_field = page.locator('.o_form_view [name="voucher_type_id"]')
            category_input = required_field.locator("input")
            category_input.fill("")
            # 旧版多对一控件在抬键时清除绑定值，单纯改输入框文本不会清除凭证类别。
            category_input.press("Backspace")
            page.locator(".o_form_button_save").click()
            expect(required_field).to_have_class(re.compile(r"\bo_field_invalid\b"))
        draft = _read_one(execute, "account.move", move_id, ["state", "line_ids", "voucher_type_id"])
        current_lines = execute("account.move.line", "read", [draft["line_ids"]], {"fields": ["name"]})
        actuals["required_field_rejected"] = (draft["state"] == "created" and bool(current_lines)
                                              and all(line["name"] == reference for line in current_lines)
                                              and _many2one_id(draft["voucher_type_id"]) == setup.voucher_type)

        # 取消无效编辑再打开，确保科目搜索在一份完整草稿上进行。
        page.locator("button#cancel" if new_interface else ".o_form_button_cancel").click()
        expect(edit).to_be_visible()
        edit.click()
        if new_interface:
            account_input = page.locator('#financial_account tbody tr.financial [data-field_name="account_id"] input').first
        else:
            row = page.locator('.o_form_view [name="line_ids"] tr.o_data_row').first
            row.locator("td.tip").click()
            account_input = row.locator('[name="account_id"] input, input[name="account_id"]')
        # 新版在科目输入框被点击时才绑定自动补全。
        account_input.click()

        # 先验证正确科目可以搜到，防止空响应或权限问题被误判为全部无效样本均受限。
        valid_results, valid_search = _account_picker_results(page, account_input, valid["code"])
        actuals["valid_account_selectable"] = setup.accounts[0] in {item[0] for item in valid_results}
        searches = {valid["code"]: (valid_results, valid_search)}
        for assertion_id, domain in candidates:
            samples = execute("account.account", "search_read", [domain], {"fields": ["code"], "limit": 1})
            if not samples or not samples[0]["code"]:
                missing_samples.append(assertion_id)
                continue
            sample = samples[0]
            if assertion_id == "other_company_account_excluded":
                other_company_account = sample["id"]
            code = sample["code"]
            if code not in searches:
                searches[code] = _account_picker_results(page, account_input, code)
            results, kwargs = searches[code]
            # 用界面发送的 domain 按样本 ID 复核，避免把超出候选项数量上限误当成过滤成功。
            targeted = {**kwargs, "args": [*kwargs["args"], ["id", "=", sample["id"]]], "limit": 1}
            offered = execute("account.account", "name_search", [], targeted)
            actuals[assertion_id] = not offered and sample["id"] not in {item[0] for item in results}

        # 除了界面候选域，还通过各版本的真实保存入口提交跨公司科目，验证服务端拒绝。
        if other_company_account:
            invalid_reference = f"{reference}-INVALID"
            invalid_entries = [
                {"account_id": other_company_account, "debit": 10.0, "credit": 0.0,
                 "name": invalid_reference, "line_number": 10, "update_number": 1},
                {"account_id": setup.accounts[1], "debit": 0.0, "credit": 10.0,
                 "name": invalid_reference, "line_number": 20, "update_number": 2},
            ]
            invalid_blocked = False
            with _owned_vouchers(setup, invalid_reference):
                try:
                    if new_interface:
                        result = execute("account.move.new.form", "create_move_new_form", [{
                            "save_mode": "create", "company_id": setup.company_id,
                            "current_time": setup.defaults["date"],
                            "gl_journal_id": setup.defaults["journal_id"],
                            "voucher_type_id": setup.voucher_type,
                            "originator_id": setup.originator, "attm_num": 1,
                            "financial_datas": invalid_entries,
                        }], {"context": setup.context})
                        saved_move_id = result.get("financial_move_id")
                        if saved_move_id:
                            invalid_blocked = False
                    else:
                        execute("account.move", "create", [{
                            **setup.defaults, "abstract": invalid_reference, "attachment_number": 1,
                            "originator_id": setup.originator, "voucher_type_id": setup.voucher_type,
                            "line_ids": [[0, 0, line] for line in invalid_entries],
                        }], {"context": setup.context})
                except OdooRPCError as error:
                    if error.odoo_name != "odoo.exceptions.ValidationError":
                        raise
                    invalid_blocked = bool(str(error.odoo_message).strip())
            actuals["invalid_account_submission_blocked"] = invalid_blocked
        else:
            missing_samples.append("invalid_account_submission_blocked")

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in actuals.items():
        record_assertion(assertion_id, actual)
    assert actuals == {assertion_id: expected[assertion_id] for assertion_id in actuals}
    if missing_samples:
        pytest.skip(f"当前测试账号缺少可检索的科目样本：{', '.join(missing_samples)}")


def _action_was_rejected(action, messages):
    # 只有对应业务提示才算正确拒绝，权限、网络、其他校验异常由 pytest 报告。
    try:
        action()
    except OdooRPCError as error:
        if not _matches_validation(error, messages):
            raise
        return True
    return False


def _click_workflow_action(page, new_interface, method, button, move_id):
    """等待属于本次点击的服务端结果，再由调用方回读凭证状态。"""
    def is_workflow_response(response):
        request = response.request
        if request.method != "POST" or "/web/dataset/call_" not in request.url:
            return False
        params = request.post_data_json.get("params", {})
        args = params.get("args") or []
        if new_interface:
            return (params.get("model") == "account.move.new.form" and params.get("method") == "button_functions"
                    and bool(args) and isinstance(args[0], dict) and args[0].get("function") == method
                    and str(args[0].get("financial_move_id")) == str(move_id))
        return params.get("model") == "account.move" and params.get("method") == method and args[:1] == [[move_id]]

    with page.expect_response(is_workflow_response) as response:
        button.click()
    result = response.value.json()
    assert response.value.ok and "error" not in result, f"界面操作 {method} 未成功"


def _posted_log_lines(execute, move_id):
    """以凭证 ID 定位实际写入的登账日志及涉及的分录。"""
    log_model = "dy.fin.acc.move.post.log"
    logs = execute(log_model, "search_read", [[
        ["finance_type", "=", "fin"], ["post_type", "=", "post"], ["move_id", "=", str(move_id)],
    ]], {"fields": ["add_line_ids"], "order": "id"})
    line_ids = [line_id for log in logs for line_id in log["add_line_ids"]]
    lines = execute(f"{log_model}.add.line", "read", [line_ids], {
        "fields": ["balance_id", "standard_debit", "standard_credit"],
    }) if line_ids else []
    return logs, lines


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-005-N")),
        pytest.param(False, marks=pytest.mark.case("GL-005-O")),
    ],
)
def test_financial_voucher_workflow(
    new_interface, e2e_case, e2e_context, financial_setup, odoo_page, record_assertion,
):
    """按分类账流程验证按钮、经办人、登账日志和重复提交。"""
    setup = financial_setup
    execute = setup.execute
    journal = setup.journal
    rights = _read_one(execute, "account.journal", journal["id"], [
        "audit_employee_ids", "sign_employee_ids", "post_employee_ids", "allow_cancel_post", "cancel_post_ids",
    ])
    audit = ("action_checkout", "checked", "auditor_id", "audit_employee_ids", "audited",
             "action_account_move_checked", ("does not meet the audit criteria", "凭证已完成审核"))
    sign = ("action_sign", "signed", "signatory_id", "sign_employee_ids", "signed",
            "action_account_move_sign", ("does not meet the conditions of signature", "凭证已完成签字"))
    post = ("action_post", "posted", "post_employee_id", "post_employee_ids", "posted",
            "action_account_move_post", ("The voucher has been booked", "凭证已完成登账"))
    configured_steps = [(journal["to_check"], audit), (journal["to_sign"], sign), (True, post)]
    steps = [step for enabled, step in configured_steps if enabled]
    disabled_steps = [step for enabled, step in configured_steps if not enabled]

    def allowed(field):
        return not rights[field] or setup.uid in rights[field]

    def read_state(move_id):
        return _read_one(execute, "account.move", move_id, [
            "state", "originator_id", "auditor_id", "signatory_id", "post_employee_id", "line_ids",
        ])

    def checked_button(page, method, button_id):
        return page.locator(f"button#{button_id}" if new_interface else f'.o_form_view button[name="{method}"]')

    reference = _reference(e2e_context.reference, e2e_case.id)
    amounts = [(10.0, 0.0), (0.0, 10.0)]
    actuals = {}
    pending = None
    with _owned_vouchers(setup, reference):
        move_id = _create_voucher(setup, reference, amounts)
        draft = read_state(move_id)
        own_voucher = _many2one_id(draft["originator_id"]) == setup.originator
        block_self_audit = journal["to_check"] and setup.uid != 1 and own_voucher and not journal["allow_self_approve"]
        if block_self_audit:
            rejected = _action_was_rejected(lambda: _voucher_action(setup, move_id, "action_checkout"),
                                            ("Cannot audit self-created credentials", "无法审核自创建的凭据"))
            actuals["self_audit_respects_journal"] = rejected and read_state(move_id) == draft
            pending = "分类账禁止自审，正向流程须由已登记的独立审核岗位执行"
        elif not all(allowed(step[3]) for step in steps):
            pending = "当前测试账号未获分类账配置的全部流转岗位权限"
        elif not rights["allow_cancel_post"] or not allowed("cancel_post_ids"):
            pending = "当前分类账或账号不允许取消登账，无法清理本次测试的账务影响"
        else:
            page = odoo_page(e2e_case.role)
            repeated_rejected = True
            posted = None
            before = draft
            actuals["states_and_operators_match"] = True
            for index, (method, state, operator, _, button_id, legacy_action, messages) in enumerate(steps):
                action = setup.action_name if new_interface else legacy_action
                action_model, action_id = execute("ir.model.data", "xmlid_to_res_model_res_id", [f"dy_fin_acc.{action}"], {})
                assert action_model == "ir.actions.act_window" and action_id
                _open_draft(page, e2e_context.base_url, action_id, new_interface, move_id, reference)
                # 未配置的环节及尚未到达的后续环节必须置灰或隐藏。
                for later_method, _, _, _, later_button, _, _ in [*disabled_steps, *steps[index + 1:]]:
                    locator = checked_button(page, later_method, later_button)
                    if new_interface:
                        expect(locator).to_be_disabled()
                    else:
                        expect(locator).to_be_hidden()
                _click_workflow_action(page, new_interface, method, checked_button(page, method, button_id), move_id)
                after = read_state(move_id)
                # 比较完整流程字段，确认仅本次步骤的状态和经办人发生变化。
                expected_state = {**before, "state": state, operator: after[operator]}
                step_ok = after == expected_state and _many2one_id(after[operator]) == setup.originator
                actuals["states_and_operators_match"] &= step_ok
                if method == "action_checkout" and own_voucher and setup.uid != 1:
                    actuals["self_audit_respects_journal"] = journal["allow_self_approve"] and step_ok
                if not step_ok:
                    break
                if state == "posted":
                    posted = _posted_log_lines(execute, move_id)
                    logs, lines = posted
                    actuals["posting_log_matches_lines"] = (
                        len(logs) == 1 and {line["balance_id"] for line in lines} == set(map(str, after["line_ids"]))
                        and sorted((line["standard_debit"], line["standard_credit"]) for line in lines) == sorted(amounts)
                    )
                rejected = _action_was_rejected(lambda: _voucher_action(setup, move_id, method), messages)
                repeated_rejected &= rejected and read_state(move_id) == after
                before = after

            if posted is not None:
                actuals["required_steps_enforced_in_ui"] = True
                actuals["duplicate_actions_rejected"] = repeated_rejected and _posted_log_lines(execute, move_id) == posted
                # 批量入口若对当前账号开放，使用原生向导验证已登账与草稿混选时不会重复登记。
                bindings = execute("ir.actions.actions", "get_bindings", ["account.move"], {})
                wizard_model = "dy.account.move.post.wizard"
                if any(action.get("res_model") == wizard_model for action in bindings.get("action", [])):
                    second_ref = _reference(e2e_context.reference, e2e_case.id)
                    with _owned_vouchers(setup, second_ref):
                        second_id = _create_voucher(setup, second_ref, amounts)
                        second = read_state(second_id)
                        options = {"context": {**setup.context, "active_model": "account.move",
                                               "active_ids": [move_id, second_id]}}
                        wizard_id = execute(wizard_model, "create", [{}], options)
                        try:
                            rejected = _action_was_rejected(lambda: execute(wizard_model, "move_post", [[wizard_id]], options),
                                                            ("has been registered", "凭证已完成登账"))
                            actuals["mixed_batch_respects_status"] = (rejected and read_state(second_id) == second
                                                                      and read_state(move_id) == before
                                                                      and _posted_log_lines(execute, move_id) == posted)
                        finally:
                            execute(wizard_model, "unlink", [[wizard_id]], {})
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in actuals.items():
        record_assertion(assertion_id, actual)
    assert actuals == {assertion_id: expected[assertion_id] for assertion_id in actuals}
    if expected.keys() - actuals.keys():
        pytest.skip(pending or f"当前项目或账号无法验证：{', '.join(sorted(expected.keys() - actuals.keys()))}")


@pytest.mark.parametrize(
    "new_interface",
    [
        pytest.param(True, marks=pytest.mark.case("GL-006-N")),
        pytest.param(False, marks=pytest.mark.case("GL-006-O")),
    ],
)
def test_financial_voucher_withdrawal(
    new_interface, e2e_case, e2e_context, financial_setup, odoo_page, record_assertion, odoo_rpc,
):
    """验证撤回顺序、经办人清空及修改后重新流转；全程不登账。"""
    setup = financial_setup
    execute = setup.execute
    journal = setup.journal
    audit, sign = journal["to_check"], journal["to_sign"]
    if not (audit or sign):
        pytest.skip("该分类账没有审核或签字环节，无对应撤回操作")
    rights = _read_one(execute, "account.journal", journal["id"], ["audit_employee_ids", "sign_employee_ids"])
    if any(enabled and rights[field] and setup.uid not in rights[field] for enabled, field in (
        (audit, "audit_employee_ids"), (sign, "sign_employee_ids"),
    )):
        pytest.skip("当前测试账号未获审核或签字权限，须使用项目登记的对应岗位")
    if audit and setup.uid != 1 and not journal["allow_self_approve"]:
        pytest.skip("该分类账禁止自审，须使用独立审核岗位准备已审核凭证")

    reference = _reference(e2e_context.reference, e2e_case.id)
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def verify(assertion_id, actual):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

    def read_state(move_id):
        return _read_one(execute, "account.move", move_id, [
            "state", "auditor_id", "signatory_id", "attachment_number", "line_ids",
        ])

    def open_form(action_name, move_id, target_page=None):
        model, action_id = execute("ir.model.data", "xmlid_to_res_model_res_id", [f"dy_fin_acc.{action_name}"], {})
        assert model == "ir.actions.act_window" and action_id
        _open_draft(target_page or page, e2e_context.base_url, action_id, new_interface, move_id, reference)

    def button(method, button_id):
        return page.locator(f"button#{button_id}" if new_interface else f'.o_form_view button[name="{method}"]')

    audit_form = setup.action_name if new_interface else "action_account_move_checked"
    sign_form = setup.action_name if new_interface else "action_account_move_sign"
    cancel_check = "action_cancel_checkout"
    cancel_sign = "action_cancel_sign"
    cancel_check_messages = ("The certificate has been cancelled", "凭证已取消审核")
    cancel_sign_messages = ("The voucher has been cancelled and signed", "凭证已取消签字")
    page = odoo_page(e2e_case.role)
    with _owned_vouchers(setup, reference):
        move_id = _create_voucher(setup, reference, [(10.0, 0.0), (0.0, 10.0)])
        draft = read_state(move_id)
        assert draft["state"] == "created" and not draft["auditor_id"] and not draft["signatory_id"]
        if audit:
            _voucher_action(setup, move_id, "action_checkout")
        before_sign = read_state(move_id)
        if sign:
            _voucher_action(setup, move_id, "action_sign")
        before_withdrawal = read_state(move_id)
        assert before_withdrawal["state"] == ("signed" if sign else "checked")

        # 用未列入当前审核或签字人员名单的已登记岗位，只读核对界面不显示撤回按钮。
        role_field = "sign_employee_ids" if sign else "audit_employee_ids"
        authorized_users = set(rights[role_field])
        if not authorized_users:
            pytest.skip("当前分类账未配置审核或签字人员名单，无法区分无权撤回岗位")
        unauthorized_role = None
        for role_name in e2e_context.roles:
            role_uid, role_execute = odoo_rpc(role_name, retry=False)
            if role_uid == setup.uid or role_uid in authorized_users:
                continue
            try:
                can_read_voucher = role_execute("account.move", "search_count", [[
                    ["id", "=", move_id], ["company_id", "=", setup.company_id],
                ]], {}) == 1
            except OdooRPCError as error:
                if error.odoo_name not in {"odoo.exceptions.AccessError", "odoo.exceptions.AccessDenied"}:
                    raise
                can_read_voucher = False
            if can_read_voucher:
                unauthorized_role = role_name
                break
        if not unauthorized_role:
            pytest.skip("待项目确认并配置未列入审核或签字名单且可读取凭证的测试岗位")
        unauthorized_page = odoo_page(unauthorized_role)
        open_form(sign_form if sign else audit_form, move_id, target_page=unauthorized_page)
        unauthorized_button = (
            unauthorized_page.locator("button#cancle_signed" if sign else "button#cancle_audited")
            if new_interface else unauthorized_page.locator(
                '.o_form_view button[name="action_cancel_sign"]'
                if sign else '.o_form_view button[name="action_cancel_checkout"]'
            )
        )
        expect(unauthorized_button).to_be_hidden()
        withdrawal_method = cancel_sign if sign else cancel_check
        unauthorized_rpc_blocked = False
        try:
            role_execute("account.move", withdrawal_method, [[move_id]], {})
        except OdooRPCError as error:
            if error.odoo_name in {
                "odoo.exceptions.AccessError", "odoo.exceptions.AccessDenied",
                "odoo.exceptions.ValidationError",
            } and str(error.odoo_message).strip():
                unauthorized_rpc_blocked = True
            else:
                raise
        if not unauthorized_rpc_blocked:
            # 若服务端越权放行，授权账号立即恢复原状态，保证后续撤回步骤和清理边界可验证。
            after_unauthorized, = execute("account.move", "read", [[move_id]], {"fields": ["state"]})
            if sign and after_unauthorized["state"] in {"checked", "created"}:
                _voucher_action(setup, move_id, "action_sign")
            elif audit and not sign and after_unauthorized["state"] == "created":
                _voucher_action(setup, move_id, "action_checkout")
            assert read_state(move_id)["state"] == before_withdrawal["state"]
        verify("unauthorized_withdrawal_blocked", unauthorized_rpc_blocked)

        # 双环节从已签字尝试越级，其余配置从草稿尝试错误撤回；同时观察记录未被改变。
        if audit and sign:
            open_form(sign_form, move_id)
            cancel_audit = button(cancel_check, "cancle_audited")
            if new_interface:
                expect(cancel_audit).to_be_disabled()
            else:
                expect(cancel_audit).to_be_hidden()
            rejected = _action_was_rejected(
                lambda: _voucher_action(setup, move_id, cancel_check), cancel_check_messages,
            )
            verify("invalid_withdrawal_preserves_state", rejected and read_state(move_id) == before_withdrawal)

        if sign:
            open_form(sign_form, move_id)
            _click_workflow_action(page, new_interface, cancel_sign, button(cancel_sign, "cancle_signed"), move_id)
            # 启用审核就返回已审核，保留原审核人；否则直接返回草稿。
            assert _many2one_id(before_withdrawal["signatory_id"]) == setup.originator
            assert read_state(move_id) == before_sign
        if audit:
            open_form(audit_form, move_id)
            _click_workflow_action(page, new_interface, cancel_check, button(cancel_check, "cancle_audited"), move_id)
            assert _many2one_id(before_sign["auditor_id"]) == setup.originator
        returned = read_state(move_id)
        verify("withdrawal_restores_prior_state", returned == draft)
        if not (audit and sign):
            method, messages = (cancel_sign, cancel_sign_messages) if sign else (cancel_check, cancel_check_messages)
            rejected = _action_was_rejected(lambda: _voucher_action(setup, move_id, method), messages)
            verify("invalid_withdrawal_preserves_state", rejected and read_state(move_id) == draft)

        # 使用原生表单保存附件张数，重新处理同一凭证，不通过写 state 构造结果。
        open_form(setup.action_name, move_id)
        edit = page.locator("button#edit" if new_interface else ".o_form_button_edit")
        edit.click()
        attachment = page.locator('#attm_num' if new_interface else '.o_form_view input[name="attachment_number"]')
        attachment.fill("2")
        attachment.press("Tab")
        page.locator("button#save" if new_interface else ".o_form_button_save").click()
        expect(edit).to_be_visible()
        modified = read_state(move_id)
        assert modified == {**draft, "attachment_number": 2}
        if audit:
            _voucher_action(setup, move_id, "action_checkout")
        if sign:
            _voucher_action(setup, move_id, "action_sign")
        processed = read_state(move_id)
        verify("edited_voucher_can_be_reprocessed", processed == {**before_withdrawal, "attachment_number": 2})

