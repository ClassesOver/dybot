"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


@pytest.mark.case("GL-016-O")
def test_old_voucher_template_save_and_call(e2e_case, e2e_context, feature_gate,
                                            voucher_interface, odoo_rpc, record_assertion):
    """通过旧版凭证界面保存模板并生成草稿，核对分录后清理测试记录。"""
    import os
    import uuid

    assert e2e_case.id == "GL-016-O"
    # 模板为持久化主数据，只在登记的隔离账套执行写入型测试。
    isolated_ids = {value.strip() for value in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
                    if value.strip()}
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-016-O 仅允许在隔离测试账套执行")
    feature_gate.require(
        "dy_fin_acc",
        lambda execute: execute("ir.module.module", "search_count",
                                [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}) > 0,
        "当前账套未安装总账模块",
    )
    voucher_interface.require(False, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("制单账号未关联员工，无法创建和清理凭证样本")
    company_id = user["company_id"][0]
    context = {"show_code_and_name": True, "create": True, "finance": True}
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {
        "context": context,
    })
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司缺少旧版凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("默认分类账没有科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")
    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算或外币的有效明细科目")

    token = uuid.uuid4().hex[:12]
    reference = f"E2E-GL016O-{token}"
    template_name = f"E2E GL016O {token}"
    move_domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    template_domain = [["company_id", "=", company_id], ["templates_name", "=", template_name],
                       ["founder_id", "=", uid]]
    wizard_ids = []
    template_saved = False
    template_call_matches = False
    cleanup_ok = False
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    try:
        # 通过旧版凭证模型保存一张借贷平衡草稿，供模板向导读取。
        source_id = execute("account.move", "create", [{
            **defaults, "abstract": reference, "period_id": periods[0],
            "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
            "attachment_number": 1 if journal["check_attachment"] else 0,
            "line_ids": [
                [0, 0, {"name": reference, "account_id": accounts[0], "debit": 10.0, "credit": 0.0,
                       "line_number": 10, "update_number": 1}],
                [0, 0, {"name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 10.0,
                       "line_number": 20, "update_number": 2}],
            ],
        }], {"context": context})
        source, = execute("account.move", "read", [[source_id]], {
            "fields": ["state", "equal", "account_move_summary_ids"],
        })
        if source["state"] != "created" or source["equal"] is not True:
            raise AssertionError("旧版凭证接口未保存为借贷平衡草稿")
        source_lines = []
        summaries = execute("dy.fin.acc.account.move.summary", "read", [source["account_move_summary_ids"]], {
            "fields": ["move_line_ids"],
        })
        for summary in summaries:
            lines = execute("account.move.line", "read", [summary["move_line_ids"]], {
                "fields": ["account_id", "name", "debit", "credit"],
            })
            source_lines.extend((line["account_id"][0], line["name"], line["debit"], line["credit"])
                                for line in lines)
        if len(source_lines) != 2:
            raise AssertionError("旧版源凭证未生成两条可核验的分录")

        # 调用旧版保存模板动作和弹窗向导，核对持久化模板行与源凭证一致。
        save_action = execute("account.move", "save_template", [[source_id]], {"context": context})
        save_context = dict(save_action.get("context") or {})
        save_context.update({"active_model": "account.move", "active_id": source_id, "active_ids": [source_id]})
        save_wizard_model = save_action["res_model"]
        save_wizard_id = execute(save_wizard_model, "create", [{
            "template": template_name, "account_move_id": source_id,
        }], {"context": save_context})
        wizard_ids.append((save_wizard_model, save_wizard_id))
        execute(save_wizard_model, "create_periodicity_voucher", [[save_wizard_id]], {"context": save_context})
        template_ids = execute("dy.fin.acc.account.periodicity.voucher", "search", [template_domain], {})
        if len(template_ids) == 1:
            template_id = template_ids[0]
            template, = execute("dy.fin.acc.account.periodicity.voucher", "read", [[template_id]], {
                "fields": ["templates_name", "line_ids", "abstract", "journal_id"],
            })
            lines = execute("dy.fin.acc.account.periodicity.voucher.line", "read", [template["line_ids"]], {
                "fields": ["name", "account_id", "debit", "credit"],
            })
            template_lines = sorted((line["account_id"][0], line["name"], line["debit"], line["credit"])
                                    for line in lines)
            template_saved = (
                template["templates_name"] == template_name and template["abstract"] == reference
                and template["journal_id"][0] == journal_id and template_lines == sorted(source_lines)
            )

            # 调用旧版凭证模板入口生成第二张草稿，并核验其借贷分录。
            catch_action = execute("account.move", "call_template", [[source_id]], {"context": context})
            catch_context = dict(catch_action.get("context") or {})
            catch_context.update({"active_model": "account.move", "active_id": source_id, "active_ids": [source_id]})
            catch_model = catch_action["res_model"]
            catch_id = execute(catch_model, "create", [{
                "company_id": company_id, "template_id": template_id, "date": defaults["date"],
            }], {"context": catch_context})
            wizard_ids.append((catch_model, catch_id))
            execute(catch_model, "template_catch", [[catch_id]], {"context": catch_context})
            generated_ids = [move_id for move_id in execute("account.move", "search", [move_domain], {})
                             if move_id != source_id]
            if len(generated_ids) == 1:
                generated, = execute("account.move", "read", [generated_ids], {
                    "fields": ["state", "equal", "account_move_summary_ids"],
                })
                generated_lines = []
                summaries = execute("dy.fin.acc.account.move.summary", "read",
                                    [generated["account_move_summary_ids"]], {"fields": ["move_line_ids"]})
                for summary in summaries:
                    lines = execute("account.move.line", "read", [summary["move_line_ids"]], {
                        "fields": ["account_id", "name", "debit", "credit"],
                    })
                    generated_lines.extend((line["account_id"][0], line["name"], line["debit"], line["credit"])
                                           for line in lines)
                template_call_matches = (
                    generated["state"] == "created" and generated["equal"] is True
                    and sorted(generated_lines) == sorted(source_lines)
                )
    finally:
        # 只删除唯一摘要标识下的草稿和本用例模板，遇到已登账凭证时拒绝清理。
        owned_moves = execute("account.move", "search", [move_domain], {})
        if owned_moves:
            states = execute("account.move", "read", [owned_moves], {"fields": ["state"]})
            assert all(move["state"] == "created" for move in states), "旧版模板清理范围出现非草稿凭证"
            execute("account.move", "unlink", [owned_moves], {})
        owned_templates = execute("dy.fin.acc.account.periodicity.voucher", "search", [template_domain], {})
        if owned_templates:
            line_ids = execute("dy.fin.acc.account.periodicity.voucher.line", "search", [[
                ["voucher_id", "in", owned_templates],
            ]], {})
            if line_ids:
                execute("dy.fin.acc.account.periodicity.voucher.line", "unlink", [line_ids], {})
            execute("dy.fin.acc.account.periodicity.voucher", "unlink", [owned_templates], {})
        for model, wizard_id in wizard_ids:
            if execute(model, "search_count", [[['id', '=', wizard_id]]], {}) > 0:
                execute(model, "unlink", [[wizard_id]], {})
        cleanup_ok = (
            execute("account.move", "search_count", [move_domain], {}) == 0
            and execute("dy.fin.acc.account.periodicity.voucher", "search_count", [template_domain], {}) == 0
        )

    # 将旧版保存结果、模板调用结果和清理情况写入标准用例报告。
    for assertion_id, actual in (
        ("template_is_saved_with_source_voucher_lines", template_saved),
        ("calling_template_creates_matching_balanced_draft", template_call_matches),
        ("source_generated_vouchers_and_template_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.case("GL-018")
def test_periodic_voucher_template_generates_matching_draft(
    e2e_case, e2e_context, odoo_rpc, record_assertion
):
    """保存平衡的定期凭证模板，按开放期间生成草稿并核对分录后清理。"""
    import os
    import uuid

    assert e2e_case.id == "GL-018"
    # 定期凭证模板是持久化主数据，仅允许在登记的隔离账套中创建。
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-018 仅允许在隔离测试账套执行")

    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    company_id = user["company_id"][0]
    defaults = execute(
        "account.move", "default_get", [["date", "company_id", "journal_id"]],
        {"context": {"new_account": True, "type": "financial"}},
    )
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司缺少定期凭证测试所需的凭证默认日期或分类账")

    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("默认分类账没有关联科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"fields": ["date_from", "date_to"], "limit": 1})
    if not periods:
        pytest.skip("默认日期没有对应的开放常规期间")

    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False], ["currency_id", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算或外币的有效明细科目")

    token = uuid.uuid4().hex[:12]
    reference = f"E2E-GL018-{token}"
    template_name = f"E2E GL018 {token}"
    template_domain = [["company_id", "=", company_id], ["templates_name", "=", template_name],
                       ["founder_id", "=", uid]]
    move_domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    template_saved = False
    generated_in_period = False
    generated_lines_match = False
    cleanup_ok = False
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    try:
        # 两条模板分录借贷平衡，并使用唯一摘要限定生成凭证的清理范围。
        template_values = {
            "templates_name": template_name,
            "company_id": company_id,
            "founder_id": uid,
            "journal_id": journal_id,
            "voucher_type_id": journal["voucher_type_id"][0],
            "abstract": reference,
            "line_ids": [
                [0, 0, {"line_number": 1, "update_number": 1, "page_number": 1, "name": reference,
                       "account_id": accounts[0], "debit": 25.0, "credit": 0.0}],
                [0, 0, {"line_number": 2, "update_number": 2, "page_number": 1, "name": reference,
                       "account_id": accounts[1], "debit": 0.0, "credit": 25.0}],
            ],
        }
        template_fields = execute("dy.fin.acc.account.periodicity.voucher", "fields_get", [[]], {
            "attributes": ["type"],
        })
        # 新版总账扩展提供财务/预算模板类别时，明确创建财务模板。
        if "entry_type" in template_fields:
            template_values["entry_type"] = "account_entry"
        if "accounting_type" in template_fields:
            template_values["accounting_type"] = "financial_account"
        template_id = execute("dy.fin.acc.account.periodicity.voucher", "create", [template_values], {})
        template, = execute("dy.fin.acc.account.periodicity.voucher", "read", [[template_id]], {
            "fields": ["templates_name", "abstract", "journal_id", "voucher_type_id", "line_ids"],
        })
        template_lines = execute("dy.fin.acc.account.periodicity.voucher.line", "read", [template["line_ids"]], {
            "fields": ["name", "account_id", "debit", "credit"],
        })
        template_payload = sorted(
            (line["account_id"][0], line["name"], line["debit"], line["credit"]) for line in template_lines
        )
        expected_payload = sorted([
            (accounts[0], reference, 25.0, 0.0),
            (accounts[1], reference, 0.0, 25.0),
        ])
        template_saved = (
            template["templates_name"] == template_name and template["abstract"] == reference
            and template["journal_id"][0] == journal_id
            and template["voucher_type_id"][0] == journal["voucher_type_id"][0]
            and template_payload == expected_payload
        )

        # 调用产品批量生成方法，并从返回动作及账套记录确认目标凭证确已生成。
        action = execute("dy.fin.acc.account.periodicity.voucher", "multi_create_move", [
            [template_id], periods[0]["date_from"],
        ], {})
        generated_ids = execute("account.move", "search", [move_domain], {"order": "id"})
        action_domain = action.get("domain", [])
        action_ids = action_domain[0][2] if action_domain and action_domain[0][0] == "id" else []
        if len(generated_ids) == 1 and generated_ids == action_ids:
            move, = execute("account.move", "read", [generated_ids], {
                "fields": ["state", "equal", "date", "period_id", "account_move_summary_ids"],
            })
            generated_payload = []
            summaries = execute("dy.fin.acc.account.move.summary", "read", [move["account_move_summary_ids"]], {
                "fields": ["move_line_ids"],
            })
            for summary in summaries:
                lines = execute("account.move.line", "read", [summary["move_line_ids"]], {
                    "fields": ["account_id", "name", "debit", "credit"],
                })
                generated_payload.extend(
                    (line["account_id"][0], line["name"], line["debit"], line["credit"]) for line in lines
                )
            generated_lines_match = (
                move["state"] == "created" and move["equal"] is True
                and sorted(generated_payload) == expected_payload
            )
            generated_in_period = (
                generated_lines_match and move["period_id"][0] == periods[0]["id"]
                and move["date"] == periods[0]["date_from"]
            )
    finally:
        # 只清理本用例创建的草稿和模板，若发现已登账凭证则拒绝自动删除。
        owned_moves = execute("account.move", "search", [move_domain], {})
        if owned_moves:
            states = execute("account.move", "read", [owned_moves], {"fields": ["state"]})
            assert all(move["state"] == "created" for move in states), "清理范围内存在非草稿凭证"
            execute("account.move", "unlink", [owned_moves], {})
        owned_templates = execute("dy.fin.acc.account.periodicity.voucher", "search", [template_domain], {})
        if owned_templates:
            lines = execute("dy.fin.acc.account.periodicity.voucher.line", "search", [[
                ["voucher_id", "in", owned_templates],
            ]], {})
            if lines:
                execute("dy.fin.acc.account.periodicity.voucher.line", "unlink", [lines], {})
            execute("dy.fin.acc.account.periodicity.voucher", "unlink", [owned_templates], {})
        cleanup_ok = (
            execute("account.move", "search_count", [move_domain], {}) == 0
            and execute("dy.fin.acc.account.periodicity.voucher", "search_count", [template_domain], {}) == 0
        )

    # 将模板、期间生成、分录一致性及清理结果逐项写入标准用例报告。
    for assertion_id, actual in (
        ("periodic_template_saves_balanced_entries", template_saved),
        ("selected_date_generates_draft_in_open_period", generated_in_period),
        ("generated_draft_matches_template_entries", generated_lines_match),
        ("periodic_template_and_generated_draft_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.case("GL-026")
def test_bank_statement_import_matches_template_and_rejects_invalid_rows(
    e2e_case, feature_gate, odoo_rpc, record_assertion,
):
    """验证银行对账单 TXT 模板映射、异常数据拦截、重复行保护及测试数据清理。"""
    import base64
    import uuid
    from datetime import datetime

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-026"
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
        ["company_id", "=", company_id],
    ]], {"fields": ["account_period_id"], "limit": 100, "order": "id desc"})
    statement = None
    for candidate in statements:
        candidate_lines = execute("dy.fin.acc.reconciliation.area", "search", [[
            ["reconciliation_bank_id", "=", candidate["id"]], ["period_mark", "=", "current"],
        ]], {})
        if not candidate_lines:
            statement = candidate
            break
    if not statement:
        pytest.skip("当前公司没有当期银行对账行为空的对账单，不能安全验证导入")
    if not statement.get("account_period_id"):
        pytest.skip("所选银行对账单没有关联会计期间")

    statement_id = statement["id"]
    period_id = statement["account_period_id"][0]
    period, = execute("dy.fin.account.period", "read", [[period_id]], {"fields": ["date_from"]})
    templates = execute("dy.fin.bank.statement.template", "search_read", [[
        ["active_flag", "=", True], ["file_type", "=", "txt"], ["amount_identity", "=", "normal"],
    ]], {"fields": ["name", "head_number", "tail_number", "separation_code", "line_ids"],
         "order": "id"})
    required_columns = {"date", "number", "debit", "credit", "receiving and paying unit", "abstract"}
    selected = None
    for template in templates:
        lines = execute("dy.fin.bank.statement.template.line", "read", [template["line_ids"]], {
            "fields": ["chart_type", "txt_number", "date"],
        })
        mapped_types = [line["chart_type"] for line in lines]
        if required_columns.issubset(set(mapped_types)) and all(
            mapped_types.count(column) == 1 for column in required_columns
        ):
            selected = template, lines
            break
    if not selected:
        pytest.skip("当前账套没有字段映射完整的有效 TXT 银行对账单模板")

    template, template_lines = selected
    if any(type(line.get("txt_number")) is not int or line["txt_number"] <= 0 for line in template_lines):
        pytest.skip("所选银行对账单模板的列序号无效")
    delimiter = {"comma": ",", "semicolon": ";", "tab": "\t", "long string": "|"}.get(
        template.get("separation_code")
    )
    if delimiter is None:
        pytest.skip("所选银行对账单模板没有可识别的文本分隔符")
    date_format = {
        "yyyy/mm/dd": "%Y/%m/%d", "yyyymmdd": "%Y%m%d", "yyyy-mm-dd": "%Y-%m-%d",
        "mm/dd/yyyy": "%m/%d/%Y", "mm-dd-yyyy": "%m-%d-%Y",
    }
    date_line = next(line for line in template_lines if line["chart_type"] == "date")
    if date_line.get("date") not in date_format:
        pytest.skip("所选银行对账单模板没有受支持的日期格式")
    positions = {line["chart_type"]: line["txt_number"] - 1 for line in template_lines}
    if len(set(positions.values())) != len(positions):
        pytest.skip("所选银行对账单模板将多个字段映射到了同一列")
    if template["head_number"] < 0 or template["tail_number"] < 0:
        pytest.skip("所选银行对账单模板的头尾行数无效")
    date_value = datetime.strptime(period["date_from"], "%Y-%m-%d").strftime(date_format[date_line["date"]])
    token = uuid.uuid4().hex[:14]
    reference_numbers = {f"E2EGL026{token}{suffix}" for suffix in ("V", "C", "D", "A", "X")}
    line_domain = [["reconciliation_bank_id", "=", statement_id], ["period_mark", "=", "current"]]
    owned_line_domain = line_domain + [["create_uid", "=", uid], ["bank_receipt_number", "in", list(reference_numbers)]]
    if execute("dy.fin.acc.reconciliation.area", "search_count", [owned_line_domain], {}):
        pytest.skip("本次银行对账单测试流水编号已存在")
    template_id = template["id"]
    wizard_model = "dy.fin.bank.recon.file.wizard"
    created_line_ids = set()

    def make_row(receipt_number, row_date, debit, credit):
        """按当前启用模板中的字段位置生成一行逗号等分隔的 TXT 数据。"""
        row = [""] * (max(positions.values()) + 1)
        values = {
            "date": row_date, "number": receipt_number, "debit": debit, "credit": credit,
            "receiving and paying unit": "E2E 测试单位", "abstract": f"E2E 银行流水 {token}",
        }
        for chart_type, value in values.items():
            row[positions[chart_type]] = value
        return delimiter.join(row)

    def run_import(rows):
        """创建并清理一次性导入向导，返回产品拒绝时的业务异常。"""
        content = "\n".join(
            ["E2E 表头"] * template["head_number"]
            + rows
            + ["E2E 尾行"] * template["tail_number"]
        )
        wizard_id = execute(wizard_model, "create", [{
            "inventory_file": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "inventory_file_name": "e2e_bank_statement.txt",
            "template_type": "custom type",
            "template_id": template_id,
        }], {"context": {"record_head_id": statement_id}})
        try:
            execute(wizard_model, "action_file_import", [[wizard_id]], {"context": {"record_head_id": statement_id}})
        except OdooRPCError as error:
            return error
        finally:
            if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
                execute(wizard_model, "unlink", [[wizard_id]], {})
        return None

    def added_lines(before_ids):
        """记录当前执行新增的对账行编号，后续只清理本用例拥有的数据。"""
        current_ids = set(execute("dy.fin.acc.reconciliation.area", "search", [line_domain], {}))
        owned_ids = set(execute("dy.fin.acc.reconciliation.area", "search", [owned_line_domain], {}))
        new_ids = owned_ids - before_ids
        created_line_ids.update(new_ids)
        return current_ids, new_ids

    def no_import_mutation(current_ids, owned_ids):
        """确认本次导入未留下测试流水，也未删除测试前已有的对账行。"""
        return not owned_ids and initial_ids.issubset(current_ids)

    initial_ids = set(execute("dy.fin.acc.reconciliation.area", "search", [line_domain], {}))
    if initial_ids:
        pytest.skip("对账单当期行在测试开始后发生变化，不能安全导入测试流水")

    valid_import_matches = False
    missing_column_rejected = False
    invalid_date_rejected = False
    missing_amount_rejected = False
    duplicate_rows_rejected = False
    cleanup_ok = False
    try:
        valid_number = next(value for value in reference_numbers if value.endswith("V"))
        valid_error = run_import([make_row(valid_number, date_value, "12.50", "")])
        after_valid, valid_ids = added_lines(initial_ids)
        if valid_error is None and len(valid_ids) == 1:
            created, = execute("dy.fin.acc.reconciliation.area", "read", [list(valid_ids)], {
                "fields": ["bank_receipt_date", "bank_receipt_number", "debit", "credit",
                           "payer_or_receiver", "name", "period_mark"],
            })
            valid_import_matches = (
                created["bank_receipt_date"] == period["date_from"]
                and created["bank_receipt_number"] == valid_number
                and created["debit"] == 12.5 and created["credit"] == 0
                and created["payer_or_receiver"] == "E2E 测试单位"
                and created["name"] == f"E2E 银行流水 {token}"
                and created["period_mark"] == "current"
            )
        if valid_ids:
            execute("dy.fin.acc.reconciliation.area", "unlink", [list(valid_ids)], {})
            created_line_ids.difference_update(valid_ids)

        column_number = next(value for value in reference_numbers if value.endswith("C"))
        short_row = make_row(column_number, date_value, "2.00", "").split(delimiter)
        last_required_position = max(positions[column] for column in required_columns)
        short_row = delimiter.join(short_row[:last_required_position])
        column_error = run_import([short_row])
        after_column, column_ids = added_lines(initial_ids)
        missing_column_rejected = column_error is not None and not column_ids and after_column == initial_ids

        date_number = next(value for value in reference_numbers if value.endswith("D"))
        date_error = run_import([make_row(date_number, "31/31/invalid", "1.00", "")])
        after_date, date_ids = added_lines(initial_ids)
        invalid_date_rejected = date_error is not None and no_import_mutation(after_date, date_ids)

        amount_number = next(value for value in reference_numbers if value.endswith("A"))
        amount_error = run_import([make_row(amount_number, date_value, "", "")])
        after_amount, amount_ids = added_lines(initial_ids)
        missing_amount_rejected = amount_error is not None and no_import_mutation(after_amount, amount_ids)

        duplicate_number = next(value for value in reference_numbers if value.endswith("X"))
        duplicate_row = make_row(duplicate_number, date_value, "3.00", "")
        duplicate_error = run_import([duplicate_row, duplicate_row])
        after_duplicate, duplicate_ids = added_lines(initial_ids)
        duplicate_rows_rejected = (
            duplicate_error is not None and no_import_mutation(after_duplicate, duplicate_ids)
        )
        if duplicate_ids:
            execute("dy.fin.acc.reconciliation.area", "unlink", [list(duplicate_ids)], {})
            created_line_ids.difference_update(duplicate_ids)
    finally:
        remaining_owned_ids = set(execute("dy.fin.acc.reconciliation.area", "search", [owned_line_domain], {}))
        if remaining_owned_ids:
            execute("dy.fin.acc.reconciliation.area", "unlink", [list(remaining_owned_ids)], {})
        cleanup_ok = execute("dy.fin.acc.reconciliation.area", "search_count", [owned_line_domain], {}) == 0

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("valid_statement_row_matches_template_mapping", valid_import_matches),
        ("missing_column_is_rejected_without_changes", missing_column_rejected),
        ("invalid_date_is_rejected_without_changes", invalid_date_rejected),
        ("missing_amount_is_rejected_without_changes", missing_amount_rejected),
        ("duplicate_statement_rows_are_rejected_without_changes", duplicate_rows_rejected),
        ("statement_import_test_rows_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.case("GL-022")
def test_completed_monthly_carry_forward_rejects_duplicate_run(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """重放已完成的月结结转入口，验证重复执行被拒绝且既有结果不变。"""
    from decimal import Decimal, ROUND_HALF_UP

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-022"
    feature_gate.require(
        "dy_fin_acc.carry_forward",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    entry_model = "dy.fin.acc.carry.forward.entry"
    line_model = "dy.fin.acc.carry.forward.entry.line"
    entries = execute(entry_model, "search_read", [[
        ["company_id", "=", company_id], ["type", "=", "gl_monthly"], ["status", "=", "done"],
    ]], {"fields": ["status", "template_id", "carry_forward_period_id", "line_ids"],
         "order": "id desc", "limit": 20})
    if not entries:
        pytest.skip("当前公司没有已完成的月结结转记录可验证重复执行保护")

    entry = None
    lines_before = []
    for candidate in entries:
        candidate_lines = execute(line_model, "read", [candidate["line_ids"]], {
            "fields": ["carry_forward_account_move_id", "carry_forward_period_id", "debit_amont", "credit_amont"],
        }) if candidate["line_ids"] else []
        if any(line.get("carry_forward_account_move_id") for line in candidate_lines):
            entry = candidate
            lines_before = candidate_lines
            break
    if not entry:
        pytest.skip("当前公司没有关联已生成凭证的月结结转结果")

    move_ids_before = [line["carry_forward_account_move_id"][0]
                       for line in lines_before if line.get("carry_forward_account_move_id")]
    period_id = entry["carry_forward_period_id"][0]
    move_headers = execute("account.move", "read", [move_ids_before], {
        "fields": ["state", "equal", "company_id", "period_id", "line_ids"],
    })
    linked_vouchers_balanced = len(move_headers) == len(move_ids_before)
    for move in move_headers:
        move_lines = execute("account.move.line", "read", [move["line_ids"]], {
            "fields": ["debit", "credit"],
        })
        total_debit = sum((Decimal(str(line["debit"] or 0)) for line in move_lines), Decimal(0))
        total_credit = sum((Decimal(str(line["credit"] or 0)) for line in move_lines), Decimal(0))
        linked_vouchers_balanced = linked_vouchers_balanced and (
            move["state"] == "created"
            and move["equal"] is True
            and move["company_id"][0] == company_id
            and move["period_id"][0] == period_id
            and len(move_lines) >= 2
            and (total_debit - total_credit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == 0
        )
    entry_snapshot = {
        "status": entry["status"],
        "template_id": entry["template_id"],
        "carry_forward_period_id": entry["carry_forward_period_id"],
        "line_ids": entry["line_ids"],
        "lines": lines_before,
    }
    duplicate_rejected = False
    try:
        execute(entry_model, "run_financial_carry_forward", [[entry["id"]]], {})
    except OdooRPCError as error:
        duplicate_rejected = (
            error.odoo_name == "odoo.exceptions.ValidationError"
            and str(error.odoo_message).strip() in {
                "There already exist carry forward result in the period.",
                "本期已存在结转记录。",
            }
        )

    current_entry, = execute(entry_model, "read", [[entry["id"]]], {
        "fields": ["status", "template_id", "carry_forward_period_id", "line_ids"],
    })
    lines_after = execute(line_model, "read", [current_entry["line_ids"]], {
        "fields": ["carry_forward_account_move_id", "carry_forward_period_id", "debit_amont", "credit_amont"],
    }) if current_entry["line_ids"] else []
    move_ids_after = [line["carry_forward_account_move_id"][0]
                      for line in lines_after if line.get("carry_forward_account_move_id")]
    result_unchanged = (
        current_entry["status"] == entry_snapshot["status"]
        and current_entry["template_id"] == entry_snapshot["template_id"]
        and current_entry["carry_forward_period_id"] == entry_snapshot["carry_forward_period_id"]
        and current_entry["line_ids"] == entry_snapshot["line_ids"]
        and lines_after == entry_snapshot["lines"]
        and move_ids_after == move_ids_before
    )

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("completed_monthly_carry_forward_rejects_duplicate_run", duplicate_rejected),
        ("duplicate_run_preserves_completed_result", result_unchanged),
        ("linked_carry_forward_vouchers_are_balanced_in_selected_period", linked_vouchers_balanced),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    first_run_results = _test_first_monthly_carry_forward_in_isolated_environment(
        execute, company_id, e2e_context,
    )
    for assertion_id, actual in (
        ("first_monthly_carry_forward_run_creates_balanced_vouchers", first_run_results[0]),
        ("first_run_carry_forward_results_are_cancelled_and_cleaned", first_run_results[1]),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


def _test_first_monthly_carry_forward_in_isolated_environment(execute, company_id, e2e_context):
    """在隔离账套选择未结转期间运行现有月结模板，并通过产品撤销入口清理草稿。"""
    import os
    from decimal import Decimal, ROUND_HALF_UP

    # 月结计算会生成持久化凭证，只有登记的隔离账套才允许执行后再撤销结果。
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-022 首次月结只允许在登记的隔离账套执行")

    entry_model = "dy.fin.acc.carry.forward.entry"
    line_model = "dy.fin.acc.carry.forward.entry.line"
    template_model = "dy.fin.acc.carry.forward.template"
    templates = execute(template_model, "search_read", [[
        ["company_id", "=", company_id], ["active", "=", True], ["type", "=", "gl_monthly"],
    ]], {"fields": ["line_ids", "name"], "order": "name, id"})
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["fiscal_year_id", "name"], "order": "order_sequence desc, id desc", "limit": 30})
    candidate = None
    for template in templates:
        if not template["line_ids"]:
            continue
        template_lines = execute("dy.fin.acc.carry.forward.template.line", "read", [template["line_ids"]], {
            "fields": ["account_from_id", "account_to_id"],
        })
        for period in periods:
            if not period.get("fiscal_year_id"):
                continue
            if execute(entry_model, "search_count", [[
                ["company_id", "=", company_id], ["template_id", "=", template["id"]],
                ["carry_forward_period_id", "=", period["id"]],
            ]], {}):
                continue
            source_count = 0
            for line in template_lines:
                if not line.get("account_from_id") or not line.get("account_to_id"):
                    continue
                bound_accounts = execute("account.account", "read", [[
                    line["account_from_id"][0], line["account_to_id"][0],
                ]], {"fields": ["code"]})
                if len(bound_accounts) != 2:
                    continue
                bounds_by_id = {account["id"]: account["code"] for account in bound_accounts}
                account_ids = execute("account.account", "search", [[
                    ["company_id", "=", company_id],
                    ["code", ">=", bounds_by_id[line["account_from_id"][0]]],
                    ["code", "<=", bounds_by_id[line["account_to_id"][0]]],
                ]], {})
                if account_ids:
                    source_count += execute("account.move.line", "search_count", [[
                        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
                        ["account_id", "in", account_ids], ["move_id.equal", "=", True],
                    ]], {})
            if source_count >= 2:
                candidate = template, period
                break
        if candidate:
            break
    if not candidate:
        pytest.skip("隔离账套没有包含可结转余额且尚未运行的月结模板与期间")

    template, period = candidate
    move_domain = [["company_id", "=", company_id], ["period_id", "=", period["id"]]]
    moves_before = set(execute("account.move", "search", [move_domain], {}))
    entry_id = execute(entry_model, "create", [{
        "template_id": template["id"], "company_id": company_id, "type": "gl_monthly",
        "fiscalyear_id": period["fiscal_year_id"][0], "carry_forward_period_id": period["id"],
    }], {})
    run_created_balanced_vouchers = False
    cleanup_complete = False
    generated_move_ids = set()
    try:
        execute(entry_model, "run_financial_carry_forward", [[entry_id]], {})
        entry, = execute(entry_model, "read", [[entry_id]], {"fields": ["status", "line_ids"]})
        result_lines = execute(line_model, "read", [entry["line_ids"]], {
            "fields": ["carry_forward_account_move_id", "carry_forward_period_id"],
        }) if entry["line_ids"] else []
        generated_move_ids = {
            line["carry_forward_account_move_id"][0]
            for line in result_lines if line.get("carry_forward_account_move_id")
        }
        headers = execute("account.move", "read", [list(generated_move_ids)], {
            "fields": ["state", "equal", "company_id", "period_id", "line_ids"],
        }) if generated_move_ids else []
        balanced = bool(headers) and len(headers) == len(generated_move_ids)
        for move in headers:
            move_lines = execute("account.move.line", "read", [move["line_ids"]], {
                "fields": ["debit", "credit"],
            })
            debit = sum((Decimal(str(line["debit"] or 0)) for line in move_lines), Decimal(0))
            credit = sum((Decimal(str(line["credit"] or 0)) for line in move_lines), Decimal(0))
            balanced = balanced and (
                move["state"] == "created" and move["equal"] is True
                and move["company_id"][0] == company_id and move["period_id"][0] == period["id"]
                and len(move_lines) >= 2
                and (debit - credit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == 0
            )
        run_created_balanced_vouchers = entry["status"] == "done" and balanced
        if not generated_move_ids:
            pytest.skip("模板运行未产生凭证，无法验证首次结转结果")
    finally:
        if execute(entry_model, "search_count", [[['id', '=', entry_id]]], {}):
            execute(entry_model, "do_action_cancel", [entry_id], {})
            execute(entry_model, "unlink", [[entry_id]], {})
        remaining_moves = set(execute("account.move", "search", [move_domain], {}))
        cleanup_complete = (
            execute(entry_model, "search_count", [[['id', '=', entry_id]]], {}) == 0
            and not (remaining_moves - moves_before)
        )
    return run_created_balanced_vouchers, cleanup_complete


@pytest.mark.case("GL-024")
def test_unconfirmed_cash_register_blocks_month_close(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """验证未确认现金银行登记行阻止出纳月结，且期间状态保持未月结。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-024"
    feature_gate.require(
        "dy_fin_acc.cashier_month_close",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    cashier_model = "dy.fin.cashier.monthly.carry.forward"
    periods = execute(cashier_model, "search_read", [[
        ["company_id", "=", company_id], ["cashier_period_state", "=", "unaccount"],
    ]], {"fields": ["period_id", "date_from", "last_period_id", "last_period_cashier_state",
                    "next_period_id", "next_period_cashier_state", "cashier_period_state"],
         "order": "sequence", "limit": 100})

    selected = None
    unconfirmed_lines = []
    for period in periods:
        if not period.get("next_period_id") or period.get("next_period_cashier_state") != "unaccount":
            continue
        if period.get("last_period_id") and period.get("last_period_cashier_state") != "account":
            continue
        period_id = period["period_id"][0]
        period_dates, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["date_from", "date_to"],
        })
        lines = execute("dy.fin.bank.cash.journal.line", "search", [[
            ["state", "!=", False], ["state", "!=", "confirm"],
            ["head_id.company_id", "=", company_id],
            ["head_id.cashier_date_from", ">=", period_dates["date_from"]],
            ["head_id.cashier_date_to", "<=", period_dates["date_to"]],
        ]], {})
        if lines:
            selected = period
            unconfirmed_lines = lines
            break
    if not selected:
        pytest.skip("当前公司没有具备可恢复下一期间的未确认现金银行登记数据")

    period_id = selected["period_id"][0]
    period_before, = execute("dy.fin.account.period", "read", [[period_id]], {
        "fields": ["cashier_period_state"],
    })
    close_rejected = False
    try:
        execute(cashier_model, "monthly_carry_forward", [[selected["id"]]], {})
    except OdooRPCError as error:
        message = str(error.odoo_message).strip()
        close_rejected = (
            error.odoo_name == "odoo.exceptions.ValidationError"
            and ("不允许月结" in message or "monthly closing is not allowed" in message)
        )
    finally:
        current_period, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["cashier_period_state"],
        })
        if current_period["cashier_period_state"] == "account":
            # 若错误实现放行了月结，使用产品反结入口恢复原本的未月结状态。
            execute(cashier_model, "knot_carry_forward", [[selected["id"]]], {})

    period_after, = execute("dy.fin.account.period", "read", [[period_id]], {
        "fields": ["cashier_period_state"],
    })
    remaining_unconfirmed = execute("dy.fin.bank.cash.journal.line", "search", [[
        ["id", "in", unconfirmed_lines], ["state", "!=", False], ["state", "!=", "confirm"],
    ]], {})
    state_unchanged = (
        period_after["cashier_period_state"] == period_before["cashier_period_state"]
        and set(remaining_unconfirmed) == set(unconfirmed_lines)
    )

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("unconfirmed_cash_register_blocks_month_close", close_rejected),
        ("rejected_month_close_preserves_period_state", state_unchanged),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    positive_results = _test_confirmed_cash_register_month_close(
        execute, company_id, e2e_context,
    )
    for assertion_id, actual in (
        ("confirmed_cash_register_allows_month_close", positive_results[0]),
        ("repeated_month_close_does_not_change_closed_state", positive_results[1]),
        ("reversed_test_month_close_restores_original_state", positive_results[2]),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


def _test_confirmed_cash_register_month_close(execute, company_id, e2e_context):
    """在登记的隔离账套关闭并反结无异常期间，核对重复执行和状态恢复。"""
    import os

    # 月结会改写期间状态，只在明确登记的隔离环境中执行并通过产品入口反结恢复。
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-024 正向月结只允许在登记的隔离账套执行")

    cashier_model = "dy.fin.cashier.monthly.carry.forward"
    periods = execute(cashier_model, "search_read", [[
        ["company_id", "=", company_id], ["cashier_period_state", "=", "unaccount"],
    ]], {"fields": ["period_id", "date_from", "date_to", "last_period_id",
                    "last_period_cashier_state", "next_period_id", "next_period_cashier_state",
                    "cashier_period_state"], "order": "sequence", "limit": 100})
    selected = None
    for period in periods:
        if not period.get("next_period_id") or period.get("next_period_cashier_state") != "unaccount":
            continue
        if period.get("last_period_id") and period.get("last_period_cashier_state") != "account":
            continue
        period_id = period["period_id"][0]
        dates, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["date_from", "date_to", "cashier_period_state"],
        })
        unconfirmed = execute("dy.fin.bank.cash.journal.line", "search", [[
            ["state", "!=", False], ["state", "!=", "confirm"],
            ["head_id.company_id", "=", company_id],
            ["head_id.cashier_date_from", ">=", dates["date_from"]],
            ["head_id.cashier_date_to", "<=", dates["date_to"]],
        ]], {})
        if not unconfirmed:
            selected = period, dates
            break
    if not selected:
        pytest.skip("隔离账套没有具备可反结下一期间的已确认现金银行登记数据")

    period, dates = selected
    period_id = period["period_id"][0]
    next_period_id = period["next_period_id"][0]
    original_state = dates["cashier_period_state"]
    next_before, = execute("dy.fin.account.period", "read", [[next_period_id]], {
        "fields": ["cashier_period_state"],
    })
    closed_successfully = False
    repeated_state_preserved = False
    try:
        execute(cashier_model, "monthly_carry_forward", [[period["id"]]], {})
        after_close, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["cashier_period_state"],
        })
        closed_successfully = after_close["cashier_period_state"] == "account"
        if closed_successfully:
            # 源码规定已月结期间再次调用时不重复改变状态。
            execute(cashier_model, "monthly_carry_forward", [[period["id"]]], {})
            after_repeat, = execute("dy.fin.account.period", "read", [[period_id]], {
                "fields": ["cashier_period_state"],
            })
            repeated_state_preserved = after_repeat["cashier_period_state"] == "account"
    finally:
        current, = execute("dy.fin.account.period", "read", [[period_id]], {
            "fields": ["cashier_period_state"],
        })
        if current["cashier_period_state"] == "account":
            # 仅当下一期间仍未月结时，调用源码提供的反结入口恢复测试前状态。
            current_next, = execute("dy.fin.account.period", "read", [[next_period_id]], {
                "fields": ["cashier_period_state"],
            })
            if current_next["cashier_period_state"] == "unaccount":
                execute(cashier_model, "knot_carry_forward", [[period["id"]]], {})

    restored, = execute("dy.fin.account.period", "read", [[period_id]], {
        "fields": ["cashier_period_state"],
    })
    current_next, = execute("dy.fin.account.period", "read", [[next_period_id]], {
        "fields": ["cashier_period_state"],
    })
    restored_original_state = (
        restored["cashier_period_state"] == original_state
        and current_next["cashier_period_state"] == next_before["cashier_period_state"]
    )
    return closed_successfully, repeated_state_preserved, restored_original_state


@pytest.mark.case("GL-023")
def test_generic_carry_forward_rejects_empty_batch_selection(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """验证批量结转未勾选模板时拒绝提交，且不产生后台请求。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-023"
    feature_gate.require(
        "dy_fin_acc.generic_carry_forward",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    program_ids = execute("hrp.base.concurrent.request.program", "search", [[
        ["code", "=", "GENERICCARRYFORWARDPRO"],
    ]], {})
    if not program_ids:
        pytest.skip("当前账套没有配置通用结转后台程序")
    request_domain = [
        ["conc_program_id", "in", program_ids], ["company_id", "=", company_id],
        ["submitter_id", "=", uid],
    ]
    requests_before = execute("hrp.base.concurrent.request", "search_count", [request_domain], {})

    wizard_model = "dy.fin.generci.carry.move.batch.create"
    wizard_id = execute(wizard_model, "create", [{}], {})
    rejected = False
    try:
        execute(wizard_model, "create_move", [[wizard_id]], {"context": {"one2many_selected": []}})
    except OdooRPCError as error:
        rejected = (
            error.odoo_name == "odoo.exceptions.ValidationError"
            and str(error.odoo_message).strip() in {
                "请先选择要进行结转的模板",
                "Please select carry forward templates first.",
            }
        )
    finally:
        if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
            execute(wizard_model, "unlink", [[wizard_id]], {})

    requests_after = execute("hrp.base.concurrent.request", "search_count", [request_domain], {})
    wizard_cleaned = execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("empty_batch_selection_is_rejected", rejected),
        ("empty_selection_submits_no_background_request", requests_after == requests_before),
        ("empty_selection_wizard_is_cleaned", wizard_cleaned),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    batch_results = _test_generic_carry_forward_failure_and_retry(
        execute, uid, company_id, e2e_context,
    )
    for assertion_id, actual in (
        ("batch_failure_keeps_prior_success_and_exposes_reason", batch_results[0]),
        ("retry_processes_corrected_item_without_duplicate_success", batch_results[1]),
        ("batch_test_templates_results_and_wizard_are_cleaned", batch_results[2]),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


def _test_generic_carry_forward_failure_and_retry(execute, user_id, company_id, e2e_context):
    """在隔离账套提交成功与故障模板，修复故障模板后重试并核对成功项不重复。"""
    import os
    import time
    import uuid

    # 批量结转会创建后台请求和财务凭证，写入型验证仅允许在登记的隔离账套执行。
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-023 批量结转只允许在登记的隔离账套执行")

    program_model = "hrp.base.concurrent.request.program"
    programs = execute(program_model, "search_read", [[
        ["code", "=", "GENERICCARRYFORWARDPRO"], ["active_flag", "=", True],
    ]], {"fields": ["manager_id"], "limit": 1})
    internal_managers = execute("hrp.base.concurrent.manager", "search_read", [[
        ["code", "=", "HRPINTERNAL"], ["active_flag", "=", True],
    ]], {"fields": ["request_id"], "limit": 1})
    if not programs or not internal_managers:
        pytest.skip("当前账套未启用通用结转程序或并发调度管理器")
    if programs[0].get("manager_id"):
        manager, = execute("hrp.base.concurrent.manager", "read", [[programs[0]["manager_id"][0]]], {
            "fields": ["active_flag"],
        })
        if not manager["active_flag"]:
            pytest.skip("通用结转程序所属并发管理器未启用")

    template_model = "dy.fin.generic.carry.forward.template"
    line_model = "dy.fin.generic.carry.forward.template.line"
    result_model = "dy.fin.generic.carry.forward.result"
    period_model = "dy.fin.account.period"
    templates = execute(template_model, "search_read", [[
        ["company_id", "=", company_id], ["active_flag", "=", True],
        ["account_type", "=", "financial_account"], ["journal_id", "!=", False],
    ]], {"fields": ["name", "sequence", "journal_id", "journal_ids", "line_ids"],
         "order": "sequence, id", "limit": 100})
    periods = execute(period_model, "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["name"], "order": "order_sequence desc, id desc", "limit": 30})
    candidate = None
    for period in periods:
        for template in templates:
            if not template["journal_ids"] or not template["line_ids"]:
                continue
            if execute(result_model, "search_count", [[
                ["company_id", "=", company_id], ["period_id", "=", period["id"]],
                ["template_id", "=", template["id"]],
            ]], {}):
                continue
            template_lines = execute(line_model, "read", [template["line_ids"]], {
                "fields": ["account_id"],
            })
            account_ids = set()
            for template_line in template_lines:
                if template_line.get("account_id"):
                    account_ids.update(execute("account.account", "search", [[
                        ["id", "child_of", template_line["account_id"][0]], ["type", "=", "other"],
                        ["company_id", "=", company_id],
                    ]], {}))
            if not account_ids:
                continue
            source_lines = execute("account.move.line", "search_read", [[
                ["company_id", "=", company_id], ["period_id", "=", period["id"]],
                ["journal_id", "in", template["journal_ids"]], ["account_id", "in", sorted(account_ids)],
                ["move_id.equal", "=", True],
            ]], {"fields": ["debit", "credit"], "limit": 100})
            if len(source_lines) < 2 or not any(
                (line["debit"] or 0) or (line["credit"] or 0) for line in source_lines
            ):
                continue
            candidate = template, period
            break
        if candidate:
            break
    if not candidate:
        pytest.skip("隔离账套没有存在来源余额且尚无结转结果的有效财务模板")

    valid_template, period = candidate
    token = uuid.uuid4().hex[:10]
    invalid_template_id = False
    batch_wizard_id = False
    retry_wizard_id = False
    request_id = False
    retry_completed = False
    initial_failure_valid = False
    retry_no_duplicate = False
    cleanup_ok = False
    request_active = False
    result_domain = [
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ["template_id", "in", [valid_template["id"]]],
    ]
    result_ids_before = set(execute(result_model, "search", [result_domain], {}))
    period_move_domain = [["company_id", "=", company_id], ["period_id", "=", period["id"]]]
    move_ids_before = set(execute("account.move", "search", [period_move_domain], {}))
    request_domain = [
        ["conc_program_id", "=", programs[0]["id"]], ["submitter_id", "=", user_id],
        ["company_id", "=", company_id],
    ]
    request_ids_before = set(execute("hrp.base.concurrent.request", "search", [request_domain], {}))
    try:
        # 复制现有有效模板并暂时移除分类账，构造一个无需改动原模板的失败样本。
        invalid_template_id = execute(template_model, "copy", [[valid_template["id"]], {
            "name": f"E2E GL023 invalid {token}", "journal_id": False,
        }], {})
        invalid_template, = execute(template_model, "read", [[invalid_template_id]], {
            "fields": ["journal_id", "sequence"],
        })
        if invalid_template.get("journal_id"):
            execute(template_model, "write", [[invalid_template_id], {"journal_id": False}], {})
        invalid_template, = execute(template_model, "read", [[invalid_template_id]], {
            "fields": ["journal_id"],
        })
        if invalid_template.get("journal_id"):
            pytest.skip("当前模板配置不允许构造缺少分类账的隔离失败样本")

        wizard_model = "dy.fin.generci.carry.move.batch.create"
        batch_wizard_id = execute(wizard_model, "create", [{
            "company_id": company_id,
            "period_id": period["id"],
            "line_ids": [
                [0, 0, {"sequence": 1, "template_id": valid_template["id"]}],
                [0, 0, {"sequence": 2, "template_id": invalid_template_id}],
            ],
        }], {})
        batch_wizard, = execute(wizard_model, "read", [[batch_wizard_id]], {"fields": ["line_ids"]})
        execute(wizard_model, "create_move", [[batch_wizard_id]], {
            "context": {"one2many_selected": batch_wizard["line_ids"]},
        })
        request_ids = set(execute("hrp.base.concurrent.request", "search", [request_domain], {}))
        new_request_ids = request_ids - request_ids_before
        if len(new_request_ids) != 1:
            raise AssertionError("批量结转提交后没有创建唯一的后台请求")
        request_id = new_request_ids.pop()

        def wait_for_request(request_id, timeout_seconds):
            """轮询后台请求直到完成或达到本次测试等待上限。"""
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                request, = execute("hrp.base.concurrent.request", "read", [[request_id]], {
                    "fields": ["phase", "status", "log_msg"],
                })
                if request["phase"] == "completed":
                    return request
                time.sleep(2)
            return None

        failed_request = wait_for_request(request_id, 55)
        if failed_request is None:
            request_active = True
            raise AssertionError("通用结转后台请求在等待上限内没有完成")
        valid_results_after_failure = set(execute(result_model, "search", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["template_id", "=", valid_template["id"]],
        ]], {}))
        invalid_results_after_failure = execute(result_model, "search_count", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["template_id", "=", invalid_template_id],
        ]], {})
        initial_failure_valid = (
            failed_request["status"] == "error" and bool(failed_request.get("log_msg"))
            and len(valid_results_after_failure) == 1 and invalid_results_after_failure == 0
        )

        # 修复临时模板的分类账后重试原后台请求，验证已成功模板不会被重复生成。
        execute(template_model, "write", [[invalid_template_id], {
            "journal_id": valid_template["journal_id"][0],
        }], {})
        retry_context = {
            "active_model": "hrp.base.concurrent.request", "active_id": request_id,
            "active_ids": [request_id],
        }
        retry_wizard_model = "hrp.base.concurrent.request.retrywizard"
        retry_wizard_id = execute(retry_wizard_model, "create", [{}], {"context": retry_context})
        execute(retry_wizard_model, "do_retry_request", [[retry_wizard_id]], {"context": retry_context})
        retried_request = wait_for_request(request_id, 55)
        if retried_request is None:
            request_active = True
            raise AssertionError("修复后的后台重试请求在等待上限内没有完成")
        retry_completed = retried_request["status"] == "normal"
        valid_results_after_retry = execute(result_model, "search_count", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["template_id", "=", valid_template["id"]],
        ]], {})
        invalid_results_after_retry = execute(result_model, "search_count", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["template_id", "=", invalid_template_id],
        ]], {})
        retry_no_duplicate = (
            retry_completed and valid_results_after_retry == 1 and invalid_results_after_retry == 1
        )
    finally:
        if batch_wizard_id and execute("dy.fin.generci.carry.move.batch.create", "search_count", [[
            ["id", "=", batch_wizard_id],
        ]], {}):
            execute("dy.fin.generci.carry.move.batch.create", "unlink", [[batch_wizard_id]], {})
        if retry_wizard_id and execute("hrp.base.concurrent.request.retrywizard", "search_count", [[
            ["id", "=", retry_wizard_id],
        ]], {}):
            execute("hrp.base.concurrent.request.retrywizard", "unlink", [[retry_wizard_id]], {})

        if not request_active:
            result_ids_after = set(execute(result_model, "search", [[
                ["company_id", "=", company_id], ["period_id", "=", period["id"]],
                ["template_id", "in", [valid_template["id"], invalid_template_id]],
            ]], {}))
            created_result_ids = result_ids_after - result_ids_before
            if created_result_ids:
                execute(result_model, "unlink", [list(created_result_ids)], {})
            if invalid_template_id and execute(template_model, "search_count", [[
                ["id", "=", invalid_template_id],
            ]], {}):
                execute(template_model, "unlink", [[invalid_template_id]], {})
            result_ids_remaining = set(execute(result_model, "search", [[
                ["company_id", "=", company_id], ["period_id", "=", period["id"]],
                ["template_id", "in", [valid_template["id"]]],
            ]], {}))
            move_ids_remaining = set(execute("account.move", "search", [period_move_domain], {}))
            cleanup_ok = (
                result_ids_remaining == result_ids_before
                and move_ids_remaining == move_ids_before
                and (not invalid_template_id or execute(template_model, "search_count", [[
                    ["id", "=", invalid_template_id],
                ]], {}) == 0)
                and (not batch_wizard_id or execute("dy.fin.generci.carry.move.batch.create", "search_count", [[
                    ["id", "=", batch_wizard_id],
                ]], {}) == 0)
                and (not retry_wizard_id or execute("hrp.base.concurrent.request.retrywizard", "search_count", [[
                    ["id", "=", retry_wizard_id],
                ]], {}) == 0)
            )
        else:
            cleanup_ok = False

    return initial_failure_valid, retry_no_duplicate, cleanup_ok


@pytest.mark.case("GL-021")
def test_carry_forward_templates_match_company_and_account_ranges(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """只读核对当前公司期末结转模板的期间类型、科目范围和转入转出科目。"""
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP

    assert e2e_case.id == "GL-021"
    feature_gate.require(
        "dy_fin_acc.carry_forward_templates",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    templates = execute("dy.fin.acc.carry.forward.template", "search_read", [[
        ["company_id", "=", company_id], ["active", "=", True],
    ]], {"fields": ["company_id", "account_struct_id", "type", "line_ids", "name"],
         "order": "name, id"})
    if not templates:
        pytest.skip("当前公司没有启用的总账期末结转模板")

    structures = execute("dy.fin.account.structure.line", "search", [[
        ["company_id", "=", company_id],
    ]], {"limit": 1})
    if not structures:
        pytest.skip("当前公司没有关联会计科目结构")
    structure_line, = execute("dy.fin.account.structure.line", "read", [structures], {
        "fields": ["head_id"],
    })
    company_structure_id = structure_line["head_id"][0]

    template_types_match = True
    template_accounts_valid = True
    template_projects_ordered = True
    operation_ratios_valid = True
    project_model = "dy.fin.acc.carry.forward.project.definition"
    account_fields = ["company_id", "code", "active_flag", "type", "account_structure_id"]

    for template in templates:
        template_types_match = template_types_match and (
            template["company_id"][0] == company_id
            and template["account_struct_id"]
            and template["account_struct_id"][0] == company_structure_id
            and template["type"] in ("gl_monthly", "gl_annual")
        )
        if not template["line_ids"]:
            template_accounts_valid = False
            template_projects_ordered = False
            continue

        lines = execute("dy.fin.acc.carry.forward.template.line", "read", [template["line_ids"]], {
            "fields": ["carry_forward_project_id", "account_from_id", "account_to_id",
                       "carry_forward_in_account_id", "carry_forward_out_account_id",
                       "group_number", "operate_type", "ratio"],
        })
        ratios_by_operation = defaultdict(lambda: Decimal(0))
        for line in lines:
            if not line.get("operate_type") or type(line.get("group_number")) is not int:
                operation_ratios_valid = False
                continue
            ratios_by_operation[(line["group_number"], line["operate_type"])] += abs(
                Decimal(str(line.get("ratio") or 0))
            )
        operation_ratios_valid = operation_ratios_valid and bool(ratios_by_operation) and all(
            total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == Decimal("100.00")
            for total in ratios_by_operation.values()
        )
        project_ids = [line["carry_forward_project_id"][0]
                       for line in lines if line.get("carry_forward_project_id")]
        projects = execute(project_model, "read", [project_ids], {
            "fields": ["type", "account_structure_id", "carry_forward_order", "active"],
        }) if project_ids else []
        project_by_id = {project["id"]: project for project in projects}
        template_order = []

        for line in lines:
            project_ref = line.get("carry_forward_project_id")
            if not project_ref or project_ref[0] not in project_by_id:
                template_projects_ordered = False
                continue
            project = project_by_id[project_ref[0]]
            project_structure = project.get("account_structure_id")
            template_order.append(project.get("carry_forward_order"))
            template_projects_ordered = template_projects_ordered and (
                project.get("type") == template["type"]
                and project_structure
                and project_structure[0] == company_structure_id
                and project.get("active") is True
            )

            account_ids = list(dict.fromkeys(line[field][0] for field in (
                "account_from_id", "account_to_id", "carry_forward_in_account_id",
            ) if line.get(field)))
            if line.get("carry_forward_out_account_id"):
                account_ids.append(line["carry_forward_out_account_id"][0])
            accounts = execute("account.account", "read", [account_ids], {"fields": account_fields}) \
                if account_ids else []
            accounts_by_id = {account["id"]: account for account in accounts}
            if len(accounts_by_id) != len(account_ids):
                template_accounts_valid = False
                continue

            from_id = line["account_from_id"][0] if line.get("account_from_id") else False
            to_id = line["account_to_id"][0] if line.get("account_to_id") else False
            in_id = line["carry_forward_in_account_id"][0] if line.get("carry_forward_in_account_id") else False
            out_id = line["carry_forward_out_account_id"][0] if line.get("carry_forward_out_account_id") else False
            from_account = accounts_by_id.get(from_id)
            to_account = accounts_by_id.get(to_id)
            in_account = accounts_by_id.get(in_id)
            out_account = accounts_by_id.get(out_id) if out_id else None
            line_valid = all((from_account, to_account, in_account))
            if line_valid:
                from_structure = from_account.get("account_structure_id")
                to_structure = to_account.get("account_structure_id")
                line_valid = (
                    from_account["company_id"][0] == company_id
                    and to_account["company_id"][0] == company_id
                    and in_account["company_id"][0] == company_id
                    and from_account["active_flag"] is True
                    and to_account["active_flag"] is True
                    and in_account["active_flag"] is True
                    and in_account["type"] != "view"
                    and from_account["code"] <= to_account["code"]
                    and from_structure and from_structure[0] == company_structure_id
                    and to_structure and to_structure[0] == company_structure_id
                )
            if out_account:
                out_structure = out_account.get("account_structure_id")
                line_valid = line_valid and (
                    out_account["company_id"][0] == company_id
                    and out_account["active_flag"] is True
                    and out_account["type"] != "view"
                    and out_structure and out_structure[0] == company_structure_id
                )
            template_accounts_valid = template_accounts_valid and line_valid

        template_projects_ordered = template_projects_ordered and all(type(order) is int for order in template_order)

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("carry_forward_templates_match_company_and_period_type", template_types_match),
        ("carry_forward_template_ranges_use_valid_company_accounts", template_accounts_valid),
        ("carry_forward_projects_have_defined_execution_order", template_projects_ordered),
        ("carry_forward_operation_ratios_total_one_hundred_percent", operation_ratios_valid),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    run_results = _test_first_monthly_carry_forward_in_isolated_environment(
        execute, company_id, e2e_context,
    )
    for assertion_id, actual in (
        ("carry_forward_template_run_generates_balanced_vouchers", run_results[0]),
        ("carry_forward_template_run_is_cancelled_and_cleaned", run_results[1]),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    "case_id,new_interface",
    [
        pytest.param("GL-017-N", True, marks=pytest.mark.case("GL-017-N")),
        pytest.param("GL-017-O", False, marks=pytest.mark.case("GL-017-O")),
    ],
)
def test_voucher_template_import_rejects_missing_and_unreadable_files(
    case_id, new_interface, e2e_case, feature_gate, voucher_interface, odoo_rpc, record_assertion
):
    """确认新旧凭证界面的模板导入入口拒绝缺失或无法解析的文件。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    feature_gate.require(
        "dy_fin_acc",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    wizard_model = "dy.fin.acc.new.template.import.wizard"
    wizard_ids = []

    def reject_upload(file_content, expected_message=None):
        """创建一次性导入向导并确认无效文件在提交并发任务前被拒绝。"""
        values = {"import_details": file_content} if file_content is not None else {}
        wizard_id = execute(wizard_model, "create", [values], {})
        wizard_ids.append(wizard_id)
        try:
            execute(wizard_model, "action_import", [[wizard_id]], {})
        except OdooRPCError as error:
            return (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and bool(str(error.odoo_message).strip())
                and (expected_message is None or expected_message in str(error.odoo_message))
            )
        return False

    missing_rejected = False
    empty_template_rejected = False
    unreadable_rejected = False
    voucher_domain = [["create_uid", "=", uid], ["company_id", "=", user["company_id"][0]]]
    vouchers_before = execute("account.move", "search_count", [voucher_domain], {})
    try:
        missing_rejected = reject_upload(None, "Please select the files") or reject_upload(
            None, "请选择需要导入"
        )
        # 使用产品导出的标准模板作为空数据文件，解析器应拒绝空白示例区且不提交后台任务。
        empty_template = execute(wizard_model, "generate_excel", [[]], {})
        empty_template_rejected = reject_upload(empty_template)
        # 非 Excel 内容应在解析阶段报错，不能进入后台凭证导入任务。
        unreadable_rejected = (
            reject_upload("bm90LWEtdmFsaWQtZXhjZWwtZmlsZQ==", "Please select the files")
            or reject_upload("bm90LWEtdmFsaWQtZXhjZWwtZmlsZQ==", "请选择需要导入")
        )
        vouchers_after = execute("account.move", "search_count", [voucher_domain], {})
        no_vouchers_created = vouchers_after == vouchers_before
    finally:
        for wizard_id in wizard_ids:
            if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) > 0:
                execute(wizard_model, "unlink", [[wizard_id]], {})

    # 每项结果都回写到冻结用例断言，便于报告明确展示负向验证结果。
    for assertion_id, actual in (
        ("missing_upload_is_rejected", missing_rejected),
        ("empty_template_upload_is_rejected", empty_template_rejected),
        ("unreadable_upload_is_rejected", unreadable_rejected),
        ("rejected_upload_creates_no_voucher", no_vouchers_created),
    ):
        record_assertion(assertion_id, actual)
        assert actual is True, assertion_id


@pytest.mark.case("GL-025")
def test_foreign_currency_revaluation_rejects_dates_outside_period(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """验证外币重估日期校验、预览金额方向及不落库行为。"""
    from collections import defaultdict
    from decimal import Decimal, ROUND_HALF_UP
    from datetime import datetime, timedelta

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-025"
    feature_gate.require(
        "dy_fin_acc.foreign_currency_revaluation",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    company_id = user["company_id"][0]
    wizard_model = "dy.fin.acc.revalue.rule.move.gene"
    defaults = execute(wizard_model, "default_get", [[
        "rule_define_id", "revalue_company_id", "temp_rule_define_ids",
    ]], {})
    if not defaults.get("rule_define_id"):
        pytest.skip("当前公司没有已配置的外币重估规则")

    rule_id = defaults["rule_define_id"]
    rule, = execute("dy.fin.acc.foreign.currency.rule.define", "read", [[rule_id]], {
        "fields": ["account_structure_id", "rate_type_id", "rule_define_line_ids", "journal_id",
                   "earn_account_id", "loss_account_id"],
    })
    structure_id = rule.get("account_structure_id", [False])[0]
    if not all(rule.get(field) for field in ("rate_type_id", "rule_define_line_ids", "journal_id",
                                             "earn_account_id", "loss_account_id")):
        pytest.skip("当前外币重估规则缺少汇率类型、分类账、损益科目或重估科目范围")
    mapped_gain_loss_accounts = execute("account.account", "search_count", [[
        ["company_id", "=", company_id],
        ["distribution_id", "in", [rule["earn_account_id"][0], rule["loss_account_id"][0]]],
    ]], {})
    if mapped_gain_loss_accounts < 2:
        pytest.skip("当前公司没有完整分配外币重估未实现收益和损失科目")
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", structure_id],
        ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["name", "date_from", "date_to"], "order": "order_sequence desc", "limit": 1})
    if not periods:
        pytest.skip("当前公司没有开放的常规外币重估期间")

    period = periods[0]
    rate_type, = execute("dy.base.lookup.value", "read", [[rule["rate_type_id"][0]]], {"fields": ["code"]})
    if rate_type["code"] != "revaluation_rate":
        pytest.skip("当前重估规则使用非标准汇率类型，需由项目确认其换算口径")
    rate_model = "dy.currency.line"
    if not execute("ir.model", "search_count", [[['model', '=', rate_model]]], {}):
        pytest.skip("当前账套没有注册产品重估使用的汇率模型")
    rate_fields = execute(rate_model, "fields_get", [[]], {"attributes": ["type"]})
    required_rate_fields = {"date", "rate", "rate_type", "line_currency_id", "head_id"}
    if not required_rate_fields.issubset(rate_fields):
        pytest.skip("当前汇率模型字段与产品重估实现不一致")

    rule_lines = execute("dy.fin.acc.foreign.currency.rule.define.line", "read", [rule["rule_define_line_ids"]], {
        "fields": ["from_account_id", "to_account_id"],
    })
    if not rule_lines:
        pytest.skip("当前重估规则没有维护科目范围")
    distributions = execute("dy.fin.account.distribution", "read", [[
        line[field][0] for line in rule_lines for field in ("from_account_id", "to_account_id")
    ]], {"fields": ["code"]})
    distribution_codes = {row["id"]: row["code"] for row in distributions}
    account_ids = set()
    for line in rule_lines:
        account_ids.update(execute("account.account", "search", [[
            ["company_id", "=", company_id],
            ["code", ">=", distribution_codes[line["from_account_id"][0]]],
            ["code", "<=", distribution_codes[line["to_account_id"][0]]],
            ["type", "!=", "view"], ["account_attribute", "in", ["assets", "liabilities"]],
        ]], {}))
    if not account_ids:
        pytest.skip("重估规则范围内没有可重估的资产或负债科目")
    balance_rows = execute("dy.fin.account.balance.sheet", "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ["account_id", "in", list(account_ids)],
    ]], {"fields": ["account_id", "original_currency_id", "standard_currency_id",
                    "original_open_debit", "original_debit", "original_open_credit", "original_credit",
                    "standard_open_debit", "standard_debit", "standard_open_credit", "standard_credit"]})
    balance_groups = defaultdict(lambda: {"original": Decimal(0), "standard": Decimal(0)})
    for row in balance_rows:
        original_currency_id = row["original_currency_id"][0]
        standard_currency_id = row["standard_currency_id"][0]
        if original_currency_id == standard_currency_id:
            continue
        key = (row["account_id"][0], original_currency_id, standard_currency_id)
        balance_groups[key]["original"] += (
            Decimal(str(row["original_open_debit"] or 0)) + Decimal(str(row["original_debit"] or 0))
            - Decimal(str(row["original_open_credit"] or 0)) - Decimal(str(row["original_credit"] or 0))
        )
        balance_groups[key]["standard"] += (
            Decimal(str(row["standard_open_debit"] or 0)) + Decimal(str(row["standard_debit"] or 0))
            - Decimal(str(row["standard_open_credit"] or 0)) - Decimal(str(row["standard_credit"] or 0))
        )

    expected_amounts = {}
    for key, amounts in balance_groups.items():
        account_id, original_currency_id, standard_currency_id = key
        rates = execute(rate_model, "search_read", [[
            ["head_id", "=", original_currency_id], ["line_currency_id", "=", standard_currency_id],
            ["rate_type", "=", rate_type["code"]], ["date", ">=", period["date_from"]],
            ["date", "<=", period["date_to"]],
        ]], {"fields": ["rate", "date"], "order": "date desc", "limit": 1})
        if not rates:
            continue
        difference = amounts["original"] * Decimal(str(rates[0]["rate"])) - amounts["standard"]
        if difference:
            expected_amounts[key] = difference
    if not expected_amounts:
        pytest.skip("当前重估期间没有同时具备外币余额、汇率和非零重估差额的样本")

    first_day = datetime.strptime(period["date_from"], "%Y-%m-%d").date()
    invalid_date = (first_day - timedelta(days=1)).isoformat()
    base_values = {
        "rule_define_id": rule_id,
        "revalue_company_id": company_id,
        "revalue_period_id": period["id"],
    }
    created_wizard_ids = set()
    rate_date_rejected = False
    effective_date_rejected = False
    preview_matches = False
    preview_balanced = False
    generated_once = False
    duplicate_prevented = False
    reversal_matches_source = False
    reversal_cleanup_and_source_retained = False
    move_domain = None
    reversal_domain = None
    reversals_before = set()
    generated_move_id = False
    reversal_move_id = False
    reverse_wizard_ids = set()
    posted_origin = False

    try:
        try:
            wizard_id = execute(wizard_model, "create", [{**base_values, "rate_date": invalid_date}], {})
        except OdooRPCError as error:
            rate_date_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and str(error.odoo_message).strip() in {
                    "The date needs to be within the range of revaluation!",
                    "汇率日期需在重估期间范围内。",
                }
            )
        else:
            created_wizard_ids.add(wizard_id)
            execute(wizard_model, "unlink", [[wizard_id]], {})
            created_wizard_ids.discard(wizard_id)

        wizard_id = execute(wizard_model, "create", [{
            **base_values,
            "effective_date": invalid_date,
        }], {})
        created_wizard_ids.add(wizard_id)
        try:
            execute(wizard_model, "do_preview", [[wizard_id]], {})
        except OdooRPCError as error:
            effective_date_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and str(error.odoo_message).strip() == "有效日期和重估期间不匹配。"
            )

        preview_wizard_id = execute(wizard_model, "create", [{
            **base_values,
            "effective_date": period["date_to"],
            "rate_date": period["date_to"],
        }], {})
        created_wizard_ids.add(preview_wizard_id)
        company, = execute("res.company", "read", [[company_id]], {"fields": ["currency_id"]})
        currency, = execute("res.currency", "read", [[company["currency_id"][0]]], {"fields": ["name"]})
        move_abstract = f"{currency['name']} 重估 {period['name']}"
        move_domain = [
            ["company_id", "=", company_id], ["create_uid", "=", uid], ["period_id", "=", period["id"]],
            ["is_revaluation", "=", True],
            ["abstract", "=", move_abstract],
        ]
        revaluation_moves_before = set(execute("account.move", "search", [move_domain], {}))
        preview_action = execute(wizard_model, "do_preview", [[preview_wizard_id]], {})
        preview_header = preview_action["context"]["preview_am"]
        preview_lines = [command[2] for command in preview_header["line_ids"] if command[0] == 0]
        actual_amounts = defaultdict(lambda: {"debit": Decimal(0), "credit": Decimal(0)})
        for line in preview_lines:
            account_id = line["account_id"]
            currency_id = line.get("currency_id") or False
            key = (account_id, currency_id)
            actual_amounts[key]["debit"] += Decimal(str(line.get("debit") or 0))
            actual_amounts[key]["credit"] += Decimal(str(line.get("credit") or 0))
        preview_matches = all(
            (actual_amounts[(account_id, original_currency_id)]["debit"]
             - actual_amounts[(account_id, original_currency_id)]["credit"]).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            ) == difference.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            for (account_id, original_currency_id, _standard_currency_id), difference in expected_amounts.items()
        )
        total_debit = sum((Decimal(str(line.get("debit") or 0)) for line in preview_lines), Decimal(0))
        total_credit = sum((Decimal(str(line.get("credit") or 0)) for line in preview_lines), Decimal(0))
        revaluation_moves_after = set(execute("account.move", "search", [move_domain], {}))
        preview_balanced = (
            len(preview_lines) >= 2
            and (total_debit - total_credit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == 0
            and revaluation_moves_after == revaluation_moves_before
        )

        journal, = execute("account.journal", "read", [[rule["journal_id"][0]]], {
            "fields": ["default_originator_id", "allow_edit_not_originator"],
        })
        originator_id = journal.get("default_originator_id", [False])[0]
        if not originator_id or not user["employee_ids"]:
            pytest.skip("重估分类账未配置可用的制单员工")
        originator, = execute("res.users", "read", [[originator_id]], {
            "fields": ["employee_ids"],
        })
        if not originator["employee_ids"] or (
            originator_id != uid and not journal.get("allow_edit_not_originator")
        ):
            pytest.skip("当前账号不能维护重估规则默认制单人创建的测试草稿")

        generated_action = execute(wizard_model, "do_generate", [[preview_wizard_id]], {})
        generated_move_id = generated_action.get("res_id") if isinstance(generated_action, dict) else False
        new_move_ids = set(execute("account.move", "search", [move_domain], {})) - revaluation_moves_before
        if generated_move_id:
            new_move_ids.add(generated_move_id)
        if len(new_move_ids) == 1:
            generated_move_id = next(iter(new_move_ids))
            generated_move, = execute("account.move", "read", [[generated_move_id]], {
                "fields": ["state", "equal", "company_id", "period_id", "is_revaluation", "line_ids"],
            })
            generated_lines = execute("account.move.line", "read", [generated_move["line_ids"]], {
                "fields": ["debit", "credit"],
            })
            generated_debit = sum(
                (Decimal(str(line["debit"] or 0)) for line in generated_lines), Decimal(0)
            )
            generated_credit = sum(
                (Decimal(str(line["credit"] or 0)) for line in generated_lines), Decimal(0)
            )
            generated_once = (
                generated_move["state"] == "created" and generated_move["equal"] is True
                and generated_move["company_id"][0] == company_id
                and generated_move["period_id"][0] == period["id"]
                and generated_move["is_revaluation"] is True
                and (generated_debit - generated_credit).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ) == 0
            )

            second_run_error_valid = True
            try:
                second_action = execute(wizard_model, "do_generate", [[preview_wizard_id]], {})
            except OdooRPCError as error:
                second_action = {}
                second_run_error_valid = error.odoo_name == "odoo.exceptions.ValidationError"
            second_move_id = second_action.get("res_id") if isinstance(second_action, dict) else False
            current_move_ids = set(execute("account.move", "search", [move_domain], {}))
            if second_move_id:
                current_move_ids.add(second_move_id)
            duplicate_prevented = (
                len(current_move_ids - revaluation_moves_before) == 1
                and second_run_error_valid
            )

            # 冲销会把重估草稿登账并留下凭证审计记录，因此只在登记的隔离账套执行。
            import os

            isolated_ids = {
                item.strip()
                for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
                if item.strip()
            }
            if e2e_context.environment_id not in isolated_ids:
                pytest.skip("environment_not_isolated: GL-025 登账冲回仅允许在登记的隔离账套执行")

            journal, = execute("account.journal", "read", [[rule["journal_id"][0]]], {
                "fields": ["to_check", "to_sign"],
            })
            if journal.get("to_check") or journal.get("to_sign"):
                pytest.skip("重估分类账需要审核或签字，须提供经确认的流转角色后才能验证冲回")
            if not user["employee_ids"]:
                pytest.skip("当前操作账号未关联员工，无法登账冲回测试凭证")

            try:
                execute("account.move", "action_post", [[generated_move_id]], {
                    "context": {"new_account": True, "type": "financial"},
                })
            except OdooRPCError:
                pytest.skip("当前账号或重估凭证数据不满足登账前置条件，未继续冲回")
            posted_move, = execute("account.move", "read", [[generated_move_id]], {
                "fields": ["state", "reversal", "reversal_ref_id", "line_ids"],
            })
            if posted_move["state"] != "posted":
                pytest.skip("重估凭证没有完成登账，未继续冲回")
            posted_origin = True

            source_lines = execute("account.move.line", "read", [posted_move["line_ids"]], {
                "fields": ["account_id", "currency_id", "debit", "credit"],
            })
            reversal_abstract = f"冲销-{move_abstract}"
            reversal_domain = [
                ["company_id", "=", company_id], ["create_uid", "=", uid],
                ["period_id", "=", period["id"]], ["abstract", "=", reversal_abstract],
            ]
            reversals_before = set(execute("account.move", "search", [reversal_domain], {}))
            reverse_context = {
                "active_model": "account.move", "active_id": generated_move_id,
                "active_ids": [generated_move_id], "new_account_form": True,
                "new_account": True, "type": "financial",
            }
            reverse_wizard_model = "dy.account.move.reverse.wizard"
            reverse_wizard_id = execute(reverse_wizard_model, "create", [{
                "date": period["date_to"], "period_id": period["id"],
                "reversal_method": "switch_dr_cr",
            }], {"context": reverse_context})
            reverse_wizard_ids.add(reverse_wizard_id)
            reverse_action = execute(reverse_wizard_model, "action_reverse", [[reverse_wizard_id]], {
                "context": reverse_context,
            })
            reversal_move_id = reverse_action.get("res_id") if isinstance(reverse_action, dict) else False
            reversal_ids = set(execute("account.move", "search", [reversal_domain], {})) - reversals_before
            if reversal_move_id:
                reversal_ids.add(reversal_move_id)
            if len(reversal_ids) == 1:
                reversal_move_id = next(iter(reversal_ids))
                reversal_move, = execute("account.move", "read", [[reversal_move_id]], {
                    "fields": ["state", "equal", "company_id", "period_id", "is_revaluation",
                               "reversal_ref_id", "line_ids"],
                })
                reversal_lines = execute("account.move.line", "read", [reversal_move["line_ids"]], {
                    "fields": ["account_id", "currency_id", "debit", "credit"],
                })
                expected_reversal_lines = sorted(
                    (line["account_id"][0], line["currency_id"][0] if line.get("currency_id") else False,
                     line["credit"], line["debit"])
                    for line in source_lines
                )
                actual_reversal_lines = sorted(
                    (line["account_id"][0], line["currency_id"][0] if line.get("currency_id") else False,
                     line["debit"], line["credit"])
                    for line in reversal_lines
                )
                original_after_reverse, = execute("account.move", "read", [[generated_move_id]], {
                    "fields": ["state", "reversal", "reversal_ref_id"],
                })
                reversal_matches_source = (
                    reversal_move["state"] == "created" and reversal_move["equal"] is True
                    and reversal_move["company_id"][0] == company_id
                    and reversal_move["period_id"][0] == period["id"]
                    and reversal_move["is_revaluation"] is True
                    and actual_reversal_lines == expected_reversal_lines
                    and original_after_reverse["state"] == "posted"
                    and original_after_reverse["reversal"] is True
                    and original_after_reverse["reversal_ref_id"]
                    and original_after_reverse["reversal_ref_id"][0] == reversal_move_id
                )
    finally:
        if move_domain:
            new_move_ids = set(execute("account.move", "search", [move_domain], {})) - revaluation_moves_before
            if new_move_ids:
                moves_to_delete = execute("account.move", "read", [list(new_move_ids)], {
                    "fields": ["state"],
                })
                removable_ids = []
                for move in moves_to_delete:
                    if move["state"] == "created":
                        removable_ids.append(move["id"])
                    elif move["id"] == generated_move_id and move["state"] == "posted":
                        # 已登账的原凭证只留在隔离账套作为冲回审计证据。
                        posted_origin = True
                    else:
                        raise AssertionError("自动重估用例发现非草稿凭证，拒绝自动删除")
                if removable_ids:
                    execute("account.move", "unlink", [removable_ids], {})
        if reversal_domain:
            new_reversal_ids = set(execute("account.move", "search", [reversal_domain], {})) - reversals_before
            if new_reversal_ids:
                reversal_states = execute("account.move", "read", [list(new_reversal_ids)], {
                    "fields": ["state"],
                })
                if not all(move["state"] == "created" for move in reversal_states):
                    raise AssertionError("冲回用例发现非草稿冲销凭证，拒绝自动删除")
                execute("account.move", "unlink", [list(new_reversal_ids)], {})
        for wizard_id in created_wizard_ids:
            if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
                execute(wizard_model, "unlink", [[wizard_id]], {})
        for wizard_id in reverse_wizard_ids:
            if execute("dy.account.move.reverse.wizard", "search_count", [[['id', '=', wizard_id]]], {}):
                execute("dy.account.move.reverse.wizard", "unlink", [[wizard_id]], {})

    cleanup_ok = all(
        execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
        for wizard_id in created_wizard_ids
    )
    cleanup_ok = cleanup_ok and all(
        execute("dy.account.move.reverse.wizard", "search_count", [[['id', '=', wizard_id]]], {}) == 0
        for wizard_id in reverse_wizard_ids
    )
    if move_domain:
        remaining_moves = set(execute("account.move", "search", [move_domain], {}))
        expected_remaining_moves = revaluation_moves_before | ({generated_move_id} if posted_origin else set())
        cleanup_ok = cleanup_ok and remaining_moves == expected_remaining_moves
    if reversal_domain:
        remaining_reversals = set(execute("account.move", "search", [reversal_domain], {}))
        reversal_cleanup_and_source_retained = (
            remaining_reversals == reversals_before
            and posted_origin
            and generated_move_id in set(execute("account.move", "search", [move_domain], {}))
        )
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("rate_date_outside_period_is_rejected", rate_date_rejected),
        ("effective_date_outside_period_is_rejected", effective_date_rejected),
        ("preview_matches_selected_rate_and_balance", preview_matches),
        ("preview_is_balanced_and_creates_no_voucher", preview_balanced),
        ("revaluation_generation_creates_balanced_draft_once", generated_once),
        ("repeated_revaluation_does_not_create_duplicate", duplicate_prevented),
        ("posted_revaluation_has_balanced_opposite_reversal", reversal_matches_source),
        ("revaluation_reversal_draft_is_cleaned_and_source_retained", reversal_cleanup_and_source_retained),
        ("revaluation_validation_wizards_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id

