"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


@pytest.mark.case("GL-011")
def test_closed_period_voucher_number_change_is_rejected(
    e2e_case, feature_gate, odoo_rpc, record_assertion,
):
    """验证关闭期间凭证拒绝改号，且凭证及分录编号保持不变。"""
    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == "GL-011"
    feature_gate.require(
        "dy_fin_acc.voucher_number_maintenance",
        lambda execute: execute(
            "ir.module.module", "search_count", [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {}
        ) > 0,
        "当前账套未安装总账模块",
    )
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    moves = execute("account.move", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "posted"], ["period_id.state", "=", "done"],
    ]], {"fields": ["number", "new_number", "period_id", "line_ids"], "order": "id desc", "limit": 20})
    if not moves:
        pytest.skip("当前公司没有已登账且期间已关闭的凭证样本")

    move = moves[0]
    line_fields = ["number", "new_number"]
    lines_before = execute("account.move.line", "read", [move["line_ids"]], {"fields": line_fields})
    move_snapshot = {key: move[key] for key in ("number", "new_number", "period_id", "line_ids")}
    wizard_model = "account.move.modify.number.wizard"
    context = {"active_model": "account.move", "active_id": move["id"], "active_ids": [move["id"]]}
    wizard_id = execute(wizard_model, "create", [{"new_number": move["number"] + 1}], {"context": context})
    rejected = False
    try:
        execute(wizard_model, "modify_number", [[wizard_id]], {"context": context})
    except OdooRPCError as error:
        rejected = (
            error.odoo_name == "odoo.exceptions.ValidationError"
            and str(error.odoo_message).strip() in {
                "The accounting period of the current voucher has been closed, and the number cannot be modified",
                "当修改的凭证所在的会计期间状态=关闭后，不允许修改编号",
            }
        )
    finally:
        if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
            execute(wizard_model, "unlink", [[wizard_id]], {})

    current_move, = execute("account.move", "read", [[move["id"]]], {
        "fields": ["number", "new_number", "period_id", "line_ids"],
    })
    lines_after = execute("account.move.line", "read", [current_move["line_ids"]], {"fields": line_fields})
    unchanged = (
        all(current_move[key] == value for key, value in move_snapshot.items())
        and lines_after == lines_before
    )
    cleaned = execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    for assertion_id, actual in (
        ("closed_period_voucher_number_change_is_rejected", rejected),
        ("closed_period_voucher_number_and_lines_are_unchanged", unchanged),
        ("number_change_test_wizard_is_cleaned", cleaned),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    _test_discrete_voucher_number_reset_in_isolated_environment(
        e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
    )


def _test_discrete_voucher_number_reset_in_isolated_environment(
    e2e_case, e2e_context, feature_gate, odoo_rpc, record_assertion,
):
    """仅在登记的隔离账套整理确有断号的期间，并核对编号、分录、计数器和审计日志。"""
    import os

    assert e2e_case.id == "GL-011"
    # 编号整理会直接改写凭证及分录并留下不可逆审计记录，只能在登记的隔离账套执行。
    isolated_ids = {
        item.strip()
        for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
        if item.strip()
    }
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-011 编号整理仅允许在登记的隔离账套执行")

    feature_gate.require(
        "dy_fin_acc.voucher_number_maintenance",
        lambda execute: execute(
            "ir.module.module", "search_count",
            [[['name', '=', 'dy_fin_acc'], ['state', '=', 'installed']]], {},
        ) > 0,
        "当前账套未安装总账模块",
    )
    user_id, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[user_id]], {"fields": ["company_id"]})
    company_id = user["company_id"][0]
    structures = execute("dy.fin.account.structure.line", "search_read", [[
        ["company_id", "=", company_id],
    ]], {"fields": ["head_id"], "limit": 1})
    if not structures or not structures[0].get("head_id"):
        pytest.skip("当前公司没有可用于凭证编号规则校验的科目结构")
    voucher_codes = execute("dy.fin.voucher.code", "search_read", [[
        ["account_structure_id", "=", structures[0]["head_id"][0]],
    ]], {"fields": ["voucher_code_rule"], "limit": 1})
    if not voucher_codes:
        pytest.skip("当前科目结构没有凭证编号规则")
    source_period_control = (
        voucher_codes[0]["voucher_code_rule"] == "voucher_source_period_number_control"
    )

    # 选择存在凭证断号记录且仍有凭证的开放期间，避免无断号时重写整期编号。
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["name", "date_from", "date_to"], "order": "order_sequence desc, id desc", "limit": 20})
    discrete_model = "dy.fin.acc.account.move.discrete.number"
    move_model = "account.move"
    selected = None
    has_entry_type = "entry_type" in execute(discrete_model, "fields_get", [[], ["type"]], {})
    for period in periods:
        domain = [
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["state", "=", "available"],
        ]
        if has_entry_type:
            domain.append(["entry_type", "=", "account_entry"])
        discrete = execute(discrete_model, "search_read", [domain], {
            "fields": ["name", "new_name", "state", "period_id", "journal_id"],
        })
        moves = execute(move_model, "search_read", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ]], {"fields": ["number", "new_number", "journal_id", "line_ids", "state"],
             "order": "number, id"})
        # 按源码的编号范围处理规则识别断号，按凭证来源独立编号时分别计算每个分类账。
        numbers_by_journal = {}
        for move in moves:
            journal_id = move["journal_id"][0] if move.get("journal_id") else False
            numbers_by_journal.setdefault(journal_id, []).append(move["number"])
        gap_journals = {
            journal_id for journal_id, numbers in numbers_by_journal.items()
            if numbers and (len(set(numbers)) != len(numbers) or max(numbers) != len(numbers))
        }
        has_number_gap = bool(gap_journals) if source_period_control else bool(
            moves and (
                len({move["number"] for move in moves}) != len(moves)
                or max(move["number"] for move in moves) != len(moves)
            )
        )
        has_matching_discrete = bool(discrete) and (
            not source_period_control
            or any(row.get("journal_id") and row["journal_id"][0] in gap_journals for row in discrete)
        )
        if has_number_gap and has_matching_discrete and moves and all(move["line_ids"] for move in moves):
            selected = period, moves, discrete
            break
    if not selected:
        pytest.skip("隔离账套没有同时存在凭证、断号记录和可验证编号缺口的开放期间")

    period, moves_before, discrete_before = selected
    line_ids = [line_id for move in moves_before for line_id in move["line_ids"]]
    outside_periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["id", "!=", period["id"]],
    ]], {"order": "order_sequence desc, id desc", "limit": 1})
    if not outside_periods:
        pytest.skip("隔离账套没有其他期间样本，无法核验选定期间之外的凭证未变化")
    outside_before = execute(move_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", outside_periods[0]],
    ]], {"fields": ["number", "new_number", "journal_id"], "order": "id", "limit": 20})

    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}
    wizard_model = "dy.fin.acc.discrete.number.resetting"
    log_model = "dy.fin.acc.number.resettle.log"
    log_ids_before = set(execute(log_model, "search", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
    ]], {}))
    counter_model = "dy.fin.acc.move.number"
    counter_domain = [
        ["period_id", "=", period["id"]], ["entry_type", "=", "account_entry"],
    ]
    counters_before = execute(counter_model, "search_read", [counter_domain], {
        "fields": ["number", "journal_id"],
    })
    wizard_id = execute(wizard_model, "create", [{"company_id": company_id, "period_id": period["id"]}], {})
    try:
        execute(wizard_model, "button_reset", [[wizard_id]], {})
    finally:
        if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
            execute(wizard_model, "unlink", [[wizard_id]], {})

    # 回读整理结果，逐张凭证核对分录编号与凭证头一致。
    moves_after = execute(move_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
    ]], {"fields": ["number", "new_number", "journal_id", "line_ids"], "order": "number, id"})
    numbers_after_by_journal = {}
    for move in moves_after:
        journal_id = move["journal_id"][0] if move.get("journal_id") else False
        numbers_after_by_journal.setdefault(journal_id, []).append(move["number"])
    if source_period_control:
        sequential = all(
            sorted(numbers) == list(range(1, len(numbers) + 1))
            for numbers in numbers_after_by_journal.values()
        )
    else:
        sequential = sorted(move["number"] for move in moves_after) == list(
            range(1, len(moves_after) + 1)
        )
    lines_after = execute("account.move.line", "read", [
        line_id for move in moves_after for line_id in move["line_ids"]
    ], {"fields": ["id", "move_id", "number", "new_number"]})
    line_coverage = sorted(line_ids) == sorted(line["id"] for line in lines_after)
    move_numbers = {
        move["id"]: (move["number"], move.get("new_number") or False)
        for move in moves_after
    }
    lines_match = all(
        line["number"] == move_numbers[line["move_id"][0]][0]
        and (line.get("new_number") or False) == move_numbers[line["move_id"][0]][1]
        for line in lines_after
    )
    outside_after = execute(move_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", outside_periods[0]],
    ]], {"fields": ["number", "new_number", "journal_id"], "order": "id", "limit": 20})
    outside_unchanged = outside_after == outside_before

    # 编号计数器须与重排后的最大凭证号一致，来源独立编号时按分类账分别核对。
    counters = execute(counter_model, "search_read", [counter_domain], {
        "fields": ["number", "journal_id"],
    })
    last_by_journal = {}
    for move in moves_after:
        journal_id = move["journal_id"][0] if move.get("journal_id") else False
        last_by_journal[journal_id] = max(last_by_journal.get(journal_id, 0), move["number"])
    if not source_period_control:
        counter_matches = len(counters) == 1 and counters[0]["number"] == len(moves_after)
    else:
        previous_by_journal = {
            counter["journal_id"][0]: counter["number"]
            for counter in counters_before if counter.get("journal_id")
        }
        counter_matches = bool(counters) and all(
            counter["number"] == last_by_journal[counter["journal_id"][0]]
            if counter.get("journal_id") and counter["journal_id"][0] in last_by_journal
            else counter.get("journal_id") and counter["number"] == previous_by_journal.get(counter["journal_id"][0])
            for counter in counters
        )

    log_ids_after = set(execute(log_model, "search", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
    ]], {}))
    created_log_ids = sorted(log_ids_after - log_ids_before)
    logs = execute(log_model, "read", [created_log_ids], {"fields": ["state", "operate_record", "detail_log"]})
    audit_written = len(logs) == 1 and logs[0]["state"] == "success" and bool(logs[0]["detail_log"])
    wizard_cleaned = execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
    actual_results = (
        ("isolated_number_reset_has_detectable_gap", bool(discrete_before)),
        ("number_reset_resequences_moves_and_lines", sequential and line_coverage and lines_match),
        ("number_reset_preserves_outside_period_sample", outside_unchanged),
        ("number_reset_updates_number_counter", counter_matches),
        ("number_reset_writes_success_audit_log", audit_written),
        ("number_reset_wizard_is_cleaned", wizard_cleaned),
    )
    for assertion_id, actual in actual_results:
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
    budget_results = _test_budget_number_reset_if_enabled(
        execute, company_id, source_period_control,
    )
    for assertion_id, actual in (
        ("enabled_budget_numbers_match_resequenced_budget_vouchers", budget_results[0]),
        ("budget_number_reset_writes_audit_and_cleans_wizard", budget_results[1]),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


def _test_budget_number_reset_if_enabled(execute, company_id, source_period_control):
    """预算采用独立编号时，在隔离账套验证预算凭证头、分录、计数器及审计记录。"""
    budget_model = "budget.account.move"
    if not execute("ir.model", "search_count", [[['model', '=', budget_model]]], {}):
        return True, True

    structures = execute("dy.fin.account.structure.line", "search_read", [[
        ["company_id", "=", company_id],
    ]], {"fields": ["head_id"], "limit": 1})
    if not structures or not structures[0].get("head_id"):
        pytest.skip("预算凭证启用时没有可核对的科目结构")
    voucher_codes = execute("dy.fin.voucher.code", "search_read", [[
        ["account_structure_id", "=", structures[0]["head_id"][0]],
    ]], {"fields": ["budget_number_role"], "limit": 1})
    if not voucher_codes or voucher_codes[0].get("budget_number_role") == "same":
        return True, True

    # 预算独立编号有专属断号类型，避免把财务凭证断号当成预算测试数据。
    discrete_model = "dy.fin.acc.account.move.discrete.number"
    if "entry_type" not in execute(discrete_model, "fields_get", [[], ["type"]], {}):
        pytest.skip("预算独立编号已启用，但当前账套缺少预算断号类型字段")
    periods = execute("dy.fin.account.period", "search_read", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
    ]], {"fields": ["name"], "order": "order_sequence desc, id desc", "limit": 20})
    selected = None
    for period in periods:
        moves = execute(budget_model, "search_read", [[
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ]], {"fields": ["budget_number", "new_budget_number", "account_journal_id", "line_ids"],
             "order": "budget_number, id"})
        numbers_by_journal = {}
        for move in moves:
            journal_id = move["account_journal_id"][0] if move.get("account_journal_id") else False
            numbers_by_journal.setdefault(journal_id, []).append(move["budget_number"])
        gap_journals = {
            journal_id for journal_id, numbers in numbers_by_journal.items()
            if numbers and (len(set(numbers)) != len(numbers) or max(numbers) != len(numbers))
        }
        has_gap = bool(gap_journals) if source_period_control else bool(
            moves and (
                len({move["budget_number"] for move in moves}) != len(moves)
                or max(move["budget_number"] for move in moves) != len(moves)
            )
        )
        discrete_domain = [
            ["company_id", "=", company_id], ["period_id", "=", period["id"]],
            ["state", "=", "available"], ["entry_type", "=", "budget_entry"],
        ]
        discrete = execute(discrete_model, "search_read", [discrete_domain], {
            "fields": ["name", "new_name", "state", "journal_id"],
        })
        matching_discrete = bool(discrete) and (
            not source_period_control
            or any(row.get("journal_id") and row["journal_id"][0] in gap_journals for row in discrete)
        )
        if has_gap and matching_discrete and moves and all(move["line_ids"] for move in moves):
            selected = period, moves
            break
    if not selected:
        pytest.skip("预算采用独立编号，但隔离账套没有可验证的预算断号期间")

    period, moves_before = selected
    line_ids = [line_id for move in moves_before for line_id in move["line_ids"]]
    other_periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["id", "!=", period["id"]],
    ]], {"order": "order_sequence desc, id desc", "limit": 1})
    if not other_periods:
        pytest.skip("预算断号期间之外没有对照期间，无法核验未选凭证保持不变")
    outside_before = execute(budget_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", other_periods[0]],
    ]], {"fields": ["budget_number", "new_budget_number", "account_journal_id"], "order": "id", "limit": 20})

    counter_model = "dy.fin.acc.move.number"
    counter_domain = [
        ["period_id", "=", period["id"]], ["entry_type", "=", "budget_entry"],
    ]
    counters_before = execute(counter_model, "search_read", [counter_domain], {
        "fields": ["budget_number", "journal_id"],
    })
    log_model = "dy.fin.acc.number.resettle.log"
    log_domain = [
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
        ["entry_type", "=", "budget_entry"],
    ]
    log_ids_before = set(execute(log_model, "search", [log_domain], {}))
    wizard_model = "dy.fin.acc.discrete.number.resetting"
    wizard_id = execute(wizard_model, "create", [{
        "company_id": company_id, "period_id": period["id"], "entry_type": "budget_entry",
    }], {})
    try:
        execute(wizard_model, "button_reset", [[wizard_id]], {})
    finally:
        if execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}):
            execute(wizard_model, "unlink", [[wizard_id]], {})

    # 重排后按预算凭证来源规则核对连续编号，并逐条核对凭证头与分录号一致。
    moves_after = execute(budget_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", period["id"]],
    ]], {"fields": ["budget_number", "new_budget_number", "account_journal_id", "line_ids"],
         "order": "budget_number, id"})
    numbers_after_by_journal = {}
    for move in moves_after:
        journal_id = move["account_journal_id"][0] if move.get("account_journal_id") else False
        numbers_after_by_journal.setdefault(journal_id, []).append(move["budget_number"])
    if source_period_control:
        sequential = all(
            sorted(numbers) == list(range(1, len(numbers) + 1))
            for numbers in numbers_after_by_journal.values()
        )
    else:
        sequential = sorted(move["budget_number"] for move in moves_after) == list(
            range(1, len(moves_after) + 1)
        )
    lines_after = execute("budget.account.move.line", "read", [
        line_id for move in moves_after for line_id in move["line_ids"]
    ], {"fields": ["id", "move_id", "budget_number", "new_budget_number"]})
    line_coverage = sorted(line_ids) == sorted(line["id"] for line in lines_after)
    move_numbers = {
        move["id"]: (move["budget_number"], move.get("new_budget_number") or False)
        for move in moves_after
    }
    lines_match = all(
        line["budget_number"] == move_numbers[line["move_id"][0]][0]
        and (line.get("new_budget_number") or False) == move_numbers[line["move_id"][0]][1]
        for line in lines_after
    )
    outside_after = execute(budget_model, "search_read", [[
        ["company_id", "=", company_id], ["period_id", "=", other_periods[0]],
    ]], {"fields": ["budget_number", "new_budget_number", "account_journal_id"], "order": "id", "limit": 20})
    counters_after = execute(counter_model, "search_read", [counter_domain], {
        "fields": ["budget_number", "journal_id"],
    })
    last_by_journal = {}
    for move in moves_after:
        journal_id = move["account_journal_id"][0] if move.get("account_journal_id") else False
        last_by_journal[journal_id] = max(last_by_journal.get(journal_id, 0), move["budget_number"])
    if not source_period_control:
        counter_matches = len(counters_after) == 1 and counters_after[0]["budget_number"] == len(moves_after)
    else:
        previous_by_journal = {
            counter["journal_id"][0]: counter["budget_number"]
            for counter in counters_before if counter.get("journal_id")
        }
        counter_matches = bool(counters_after) and all(
            counter["budget_number"] == last_by_journal[counter["journal_id"][0]]
            if counter.get("journal_id") and counter["journal_id"][0] in last_by_journal
            else counter.get("journal_id") and counter["budget_number"] == previous_by_journal.get(counter["journal_id"][0])
            for counter in counters_after
        )
    log_ids_after = set(execute(log_model, "search", [log_domain], {}))
    created_log_ids = sorted(log_ids_after - log_ids_before)
    logs = execute(log_model, "read", [created_log_ids], {"fields": ["state", "detail_log"]})
    audit_written = len(logs) == 1 and logs[0]["state"] == "success" and bool(logs[0]["detail_log"])
    wizard_cleaned = execute(wizard_model, "search_count", [[['id', '=', wizard_id]]], {}) == 0
    return (
        sequential and line_coverage and lines_match and outside_after == outside_before and counter_matches,
        audit_written and wizard_cleaned,
    )


@pytest.mark.parametrize(
    "case_id,new_interface",
    [
        pytest.param("GL-016-N", True, marks=pytest.mark.case("GL-016-N")),
    ],
)
def test_voucher_template_save_and_call(case_id, new_interface, e2e_case, e2e_context,
                                        voucher_interface, odoo_rpc, record_assertion):
    """通过新旧凭证入口保存模板并生成草稿，核对行数据后清理记录。"""
    import os
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    # 凭证模板是持久化主数据；只在登记过的隔离账套执行写入型模板测试。
    isolated_ids = {item.strip() for item in os.getenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "").split(",")
                    if item.strip()}
    if e2e_context.environment_id not in isolated_ids:
        pytest.skip("environment_not_isolated: GL-016 模板用例只允许在隔离测试账套执行")
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建及清理凭证模板样本")
    company_id = user["company_id"][0]
    context = (
        {"new_account": True, "type": "financial"}
        if new_interface else {"show_code_and_name": True, "create": True, "finance": True}
    )
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的新版凭证默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前分类账没有科目结构或凭证类别")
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

    # 唯一摘要和模板名用作故障恢复及清理范围，不触碰任何既有模板。
    token = uuid.uuid4().hex[:12]
    reference = f"E2E-GL016N-{token}"
    template_name = f"E2E GL016N {token}"
    move_domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    template_domain = [["company_id", "=", company_id], ["templates_name", "=", template_name],
                       ["founder_id", "=", uid]]
    template_line_ids = []
    wizard_ids = []
    template_move_ids = []
    source_move_id = False
    template_id = False
    template_saved = False
    template_call_matches = False
    cleanup_ok = False
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    try:
        # 使用新版 create_move_new_form 创建汇总行和明细行都完整的借贷平衡凭证。
        if new_interface:
            source = execute("account.move.new.form", "create_move_new_form", [{
                "save_mode": "create", "company_id": company_id, "current_time": defaults["date"],
                "gl_journal_id": journal_id, "voucher_type_id": journal["voucher_type_id"][0],
                "originator_id": user["employee_ids"][0], "attm_num": 1 if journal["check_attachment"] else 0,
                "financial_datas": [
                    {"name": reference, "account_id": accounts[0], "debit": 10.0, "credit": 0.0,
                     "line_number": 1, "update_number": 1,
                     "move_lines": [{"line_number": 1, "update_number": 1, "debit": 10.0, "credit": 0.0}]},
                    {"name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 10.0,
                     "line_number": 2, "update_number": 2,
                     "move_lines": [{"line_number": 2, "update_number": 2, "debit": 0.0, "credit": 10.0}]},
                ],
            }], {"context": context})
            source_move_id = source.get("financial_move_id")
        else:
            source_move_id = execute("account.move", "create", [{
                **defaults, "abstract": reference, "period_id": periods[0],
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
        if not source_move_id:
            raise AssertionError("新版凭证接口未返回源凭证编号")
        source_move, = execute("account.move", "read", [[source_move_id]], {
            "fields": ["state", "equal", "account_move_summary_ids"],
        })
        if source_move["state"] != "created" or source_move["equal"] is not True:
            raise AssertionError("模板源凭证不是借贷平衡草稿")
        source_summaries = execute("dy.fin.acc.account.move.summary", "read",
                                   [source_move["account_move_summary_ids"]],
                                   {"fields": ["name", "account_id", "debit", "credit", "move_line_ids"]})
        source_lines = []
        for summary in source_summaries:
            for line in execute("account.move.line", "read", [summary["move_line_ids"]], {
                "fields": ["debit", "credit", "account_id", "name"],
            }):
                source_lines.append((line["account_id"][0], line["name"], line["debit"], line["credit"]))
        if len(source_lines) != 2:
            pytest.skip("模板源凭证没有返回两条可核验的汇总分录")

        # 通过新版入口打开保存模板向导，再调用向导正式持久化模板及模板行。
        if new_interface:
            save_action = execute("account.move.new.form", "save_template", [source_move_id, "financial"], {
                "context": {"new_account": True, "type": "financial"},
            })
        else:
            save_action = execute("account.move", "save_template", [[source_move_id]], {"context": context})
        assert save_action.get("res_model") == "dy.fin.acc.account.periodicity.voucher.wizard"
        save_context = dict(save_action.get("context") or {})
        save_context.update({"active_model": "account.move", "active_id": source_move_id,
                             "active_ids": [source_move_id], "new_account_form": new_interface})
        save_wizard_id = execute(save_action["res_model"], "create", [{
            "template": template_name, "account_move_id": source_move_id,
        }], {"context": save_context})
        wizard_ids.append((save_action["res_model"], save_wizard_id))
        execute(save_action["res_model"], "create_periodicity_voucher", [[save_wizard_id]],
                {"context": save_context})
        templates = execute("dy.fin.acc.account.periodicity.voucher", "search", [template_domain], {})
        if len(templates) == 1:
            template_id = templates[0]
            template, = execute("dy.fin.acc.account.periodicity.voucher", "read", [[template_id]], {
                "fields": ["templates_name", "line_ids", "abstract", "voucher_type_id", "journal_id"],
            })
            template_line_ids = template["line_ids"]
            template_lines = execute("dy.fin.acc.account.periodicity.voucher.line", "read", [template_line_ids], {
                "fields": ["name", "account_id", "debit", "credit"],
            })
            template_payload = sorted((line["account_id"][0], line["name"], line["debit"], line["credit"])
                                      for line in template_lines)
            template_saved = (
                template["templates_name"] == template_name
                and template["abstract"] == reference
                and template["journal_id"][0] == journal_id
                and sorted(template_payload) == sorted(source_lines)
            )

            # 调用向导按模板和开放期间创建第二张草稿，再核对生成分录与模板一致。
            if new_interface:
                catch_action = execute("account.move.new.form", "get_template", [], {
                    "context": {"new_account": True, "type": "financial"},
                })
            else:
                catch_action = execute("account.move", "call_template", [[source_move_id]], {"context": context})
            assert catch_action.get("res_model") == "dy.fin.acc.account.move.catch.template.wizard"
            catch_context = dict(catch_action.get("context") or {})
            if new_interface:
                catch_context.update({"new_account_form": True, "active_context": {"new_account": True}})
            catch_wizard_id = execute(catch_action["res_model"], "create", [{
                "company_id": company_id, "template_id": template_id, "date": defaults["date"],
            }], {"context": catch_context})
            wizard_ids.append((catch_action["res_model"], catch_wizard_id))
            execute(catch_action["res_model"], "template_catch", [[catch_wizard_id]], {"context": catch_context})

            all_moves = execute("account.move", "search", [move_domain], {"order": "id"})
            template_move_ids = [move_id for move_id in all_moves if move_id != source_move_id]
            if len(template_move_ids) == 1:
                generated, = execute("account.move", "read", [template_move_ids], {
                    "fields": ["state", "equal", "account_move_summary_ids"],
                })
                generated_lines = []
                summaries = execute("dy.fin.acc.account.move.summary", "read",
                                    [generated["account_move_summary_ids"]],
                                    {"fields": ["move_line_ids"]})
                for summary in summaries:
                    for line in execute("account.move.line", "read", [summary["move_line_ids"]], {
                        "fields": ["debit", "credit", "account_id", "name"],
                    }):
                        generated_lines.append((line["account_id"][0], line["name"], line["debit"], line["credit"]))
                template_call_matches = (
                    generated["state"] == "created" and generated["equal"] is True
                    and sorted(generated_lines) == sorted(source_lines)
                )
    finally:
        # 凭证均为草稿，先删除本次摘要命中的凭证，再清理模板子行与模板头。
        owned_moves = execute("account.move", "search", [move_domain], {})
        if owned_moves:
            states = execute("account.move", "read", [owned_moves], {"fields": ["state"]})
            assert all(item["state"] == "created" for item in states), "模板测试清理范围出现非草稿凭证"
            assert execute("account.move", "unlink", [owned_moves], {}), "模板测试凭证未能清理"
        owned_templates = execute("dy.fin.acc.account.periodicity.voucher", "search", [template_domain], {})
        if owned_templates:
            owned_template_lines = execute("dy.fin.acc.account.periodicity.voucher.line", "search", [[
                ["voucher_id", "in", owned_templates],
            ]], {})
            if owned_template_lines:
                assert execute("dy.fin.acc.account.periodicity.voucher.line", "unlink", [owned_template_lines], {})
            assert execute("dy.fin.acc.account.periodicity.voucher", "unlink", [owned_templates], {})
        for wizard_model, wizard_id in wizard_ids:
            if execute(wizard_model, "search_count", [[["id", "=", wizard_id]]], {}) > 0:
                execute(wizard_model, "unlink", [[wizard_id]], {})
        cleanup_ok = (
            execute("account.move", "search_count", [move_domain], {}) == 0
            and execute("dy.fin.acc.account.periodicity.voucher", "search_count", [template_domain], {}) == 0
        )

    # 模板保存、调用生成结果及模板/凭证清理情况分别进入结构化报告。
    for assertion_id, actual in (
        ("template_is_saved_with_source_voucher_lines", template_saved),
        ("calling_template_creates_matching_balanced_draft", template_call_matches),
        ("source_generated_vouchers_and_template_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-015-N", True, marks=pytest.mark.case("GL-015-N")),
        pytest.param("GL-015-O", False, marks=pytest.mark.case("GL-015-O")),
    ],
)
def test_voucher_attachment_number_requirement(case_id, new_interface, e2e_case, voucher_interface,
                                               odoo_rpc, record_assertion):
    """验证分类账要求附件张数时的必填拦截及两种凭证入口的张数持久化。"""
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建及清理附件张数测试凭证")
    company_id = user["company_id"][0]
    context = ({"new_account": True, "type": "financial"} if new_interface else
               {"show_code_and_name": True, "create": True, "finance": True})
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前分类账没有科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")
    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算的有效明细科目")

    # 唯一摘要同时限定失败尝试、有效草稿与清理范围。
    reference = f"E2E-{case_id}-ATT-{uuid.uuid4().hex[:12]}"
    domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    expected_attachment_number = 2 if journal["check_attachment"] else 0
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def create_voucher(include_attachment_number):
        """通过目标界面的保存接口创建一张借贷平衡凭证。"""
        if new_interface:
            values = {
                "company_id": company_id, "current_time": defaults["date"], "gl_journal_id": journal_id,
                "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
                "financial_line_data": [
                    {"line_number": 1, "update_number": 1, "account_subject_id": accounts[0],
                     "account_abstract": reference, "debit_amount": 10.0, "credit_amount": 0.0, "analytic": {}},
                    {"line_number": 2, "update_number": 2, "account_subject_id": accounts[1],
                     "account_abstract": reference, "debit_amount": 0.0, "credit_amount": 10.0, "analytic": {}},
                ],
            }
            if include_attachment_number:
                values["attm_num"] = expected_attachment_number
            result = execute("account.move.new.form", "save_data", [[values]], {"context": context})
            return result.get("financial_move_id", False)

        values = {
            "company_id": company_id, "journal_id": journal_id,
            "voucher_type_id": journal["voucher_type_id"][0], "date": defaults["date"], "period_id": periods[0],
            "abstract": reference, "originator_id": user["employee_ids"][0],
            "line_ids": [[0, 0, {
                "name": reference, "account_id": accounts[0], "debit": 10.0, "credit": 0.0,
                "line_number": 10, "update_number": 1,
            }], [0, 0, {
                "name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 10.0,
                "line_number": 20, "update_number": 2,
            }]],
        }
        if include_attachment_number:
            values["attachment_number"] = expected_attachment_number
        return execute("account.move", "create", [values], {"context": context})

    required_number_rejected = not journal["check_attachment"]
    saved_number_matches = False
    cleanup_ok = False
    try:
        if journal["check_attachment"]:
            # 故意不发送附件张数字段，确认分类账必填设置在服务端拒绝保存。
            try:
                create_voucher(include_attachment_number=False)
            except OdooRPCError as error:
                message = str(error.odoo_message)
                required_number_rejected = (
                    error.odoo_name == "odoo.exceptions.ValidationError"
                    and any(text in message for text in (
                        "附件张数不能为空", "number of attached sheets cannot be empty",
                    ))
                )
            required_number_rejected = (
                required_number_rejected and execute("account.move", "search_count", [domain], {}) == 0
            )

        # 必填分类账使用非零张数；未启用必填时保存默认零张数，核对其实际持久化结果。
        move_id = create_voucher(include_attachment_number=True)
        if move_id:
            move, = execute("account.move", "read", [[move_id]], {"fields": ["state", "attachment_number"]})
            saved_number_matches = (
                move["state"] == "created" and move["attachment_number"] == expected_attachment_number
            )
    finally:
        # 本用例只创建草稿；若意外进入其他状态则拒绝直接删除。
        owned = execute("account.move", "search", [domain], {})
        if owned:
            states = execute("account.move", "read", [owned], {"fields": ["state"]})
            assert all(item["state"] == "created" for item in states), "清理范围中出现非草稿凭证，拒绝删除"
            assert execute("account.move", "unlink", [owned], {}), "附件张数测试凭证未能清理"
        cleanup_ok = execute("account.move", "search_count", [domain], {}) == 0

    # 缺失张数控制、保存回读及清理结果均写入结构化断言。
    for assertion_id, actual in (
        ("required_attachment_number_is_enforced_when_configured", required_number_rejected),
        ("attachment_number_is_saved_on_test_voucher", saved_number_matches),
        ("test_voucher_is_cleaned_up", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-014-N", True, marks=pytest.mark.case("GL-014-N")),
        pytest.param("GL-014-O", False, marks=pytest.mark.case("GL-014-O")),
    ],
)
def test_cash_flow_item_and_extra_information(case_id, new_interface, e2e_case, voucher_interface,
                                              odoo_rpc, record_assertion):
    """验证现金流必填科目的缺项拦截、现金流项持久化及分录扩展信息清理。"""
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建及清理测试凭证")
    company_id = user["company_id"][0]
    context = ({"new_account": True, "type": "financial"} if new_interface else
               {"show_code_and_name": True, "create": True, "finance": True})
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前分类账没有科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")

    # 只选已启用现金流必填的明细科目，并读取其科目结构下的有效明细现金流项。
    cash_accounts = execute("account.account", "search_read", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["cash_flow_st_required", "=", True],
        ["analytic_plan_id", "=", False], ["partner_unit_ids", "=", False],
    ]], {"fields": ["cash_flow_st_required", "account_structure_id"], "order": "id", "limit": 1})
    counterpart_accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["cash_flow_st_required", "=", False],
        ["analytic_plan_id", "=", False], ["partner_unit_ids", "=", False],
    ]], {"order": "id", "limit": 1})
    if not cash_accounts or not counterpart_accounts:
        pytest.skip("当前科目结构没有现金流必填科目及普通对方科目")
    cash_account = cash_accounts[0]
    entries = execute("dy.fin.account.cash.flow.statement.entry", "search", [[
        ["level", "=", "detail"], "|",
        ["account_structure_id", "=", cash_account["account_structure_id"][0]],
        ["account_structure_id", "=", False],
    ]], {"order": "entry_code", "limit": 1})
    if not entries:
        pytest.skip("现金流必填科目没有可选的有效明细现金流项目")
    entry_id = entries[0]

    # 失败凭证与成功凭证使用不同摘要，扩展信息记录也独立保存以便精准清理。
    token = uuid.uuid4().hex[:12]
    missing_reference = f"E2E-{case_id}-CF-MISSING-{token}"
    valid_reference = f"E2E-{case_id}-CF-VALID-{token}"
    references = (missing_reference, valid_reference)
    voucher_domain = [["company_id", "=", company_id], ["create_uid", "=", uid],
                      ["abstract", "in", list(references)]]
    extra_ids = []
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def create_voucher(reference, extra_id=False):
        """通过新版保存接口或旧版凭证模型创建借贷平衡草稿。"""
        if new_interface:
            cash_line = {
                "line_number": 1, "update_number": 1, "account_subject_id": cash_account["id"],
                "account_abstract": reference, "debit_amount": 10.0, "credit_amount": 0.0,
                "analytic": ({"extra_information_id": extra_id, "cash_flow_statement_entry_id": entry_id}
                             if extra_id else {}),
            }
            other_line = {
                "line_number": 2, "update_number": 2, "account_subject_id": counterpart_accounts[0],
                "account_abstract": reference, "debit_amount": 0.0, "credit_amount": 10.0, "analytic": {},
            }
            values = {
                "company_id": company_id, "current_time": defaults["date"], "gl_journal_id": journal_id,
                "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
                "attm_num": 1 if journal["check_attachment"] else 0,
                "financial_line_data": [cash_line, other_line],
            }
            result = execute("account.move.new.form", "save_data", [[values]], {"context": context})
            return result.get("financial_move_id", False)

        lines = [[0, 0, {
            "name": reference, "account_id": cash_account["id"], "debit": 10.0, "credit": 0.0,
            "extra_information_id": extra_id or False, "line_number": 10, "update_number": 1,
        }], [0, 0, {
            "name": reference, "account_id": counterpart_accounts[0], "debit": 0.0, "credit": 10.0,
            "line_number": 20, "update_number": 2,
        }]]
        return execute("account.move", "create", [{
            "company_id": company_id, "journal_id": journal_id, "voucher_type_id": journal["voucher_type_id"][0],
            "date": defaults["date"], "period_id": periods[0], "abstract": reference,
            "attachment_number": 1 if journal["check_attachment"] else 0,
            "originator_id": user["employee_ids"][0], "line_ids": lines,
        }], {"context": context})

    missing_item_blocked = False
    information_persisted = False
    cleanup_ok = False
    try:
        # 新版在保存阶段校验现金流项；旧版在登账前检查扩展信息中的现金流项目。
        try:
            invalid_move_id = create_voucher(missing_reference)
        except OdooRPCError as error:
            message = str(error.odoo_message)
            missing_item_blocked = (error.odoo_name == "odoo.exceptions.ValidationError" and any(
                text in message for text in ("请录入现金流量表项", "must provide cash flow statement item")))
        else:
            invalid_rows = execute("account.move", "search", [[
                ["company_id", "=", company_id], ["abstract", "=", missing_reference], ["create_uid", "=", uid],
            ]], {})
            if invalid_rows == [invalid_move_id]:
                try:
                    execute("account.move", "action_post", [[invalid_move_id]], {"context": context})
                except OdooRPCError as error:
                    message = str(error.odoo_message)
                    missing_item_blocked = (error.odoo_name == "odoo.exceptions.ValidationError" and any(
                        text in message for text in ("must provide cash flow statement item", "Please check!")))

        if missing_item_blocked:
            extra_id = execute("dy.account.move.line.extra.info", "create", [{
                "account_id": cash_account["id"], "company_id": company_id,
                "cash_flow_statement_entry_id": entry_id,
                "bank_receipt_number": f"E2E-{token}",
            }], {})
            extra_ids.append(extra_id)
            valid_move_id = create_voucher(valid_reference, extra_id)
            if valid_move_id:
                move, = execute("account.move", "read", [[valid_move_id]], {"fields": ["state", "equal", "line_ids"]})
                lines = execute("account.move.line", "read", [move["line_ids"]], {
                    "fields": ["account_id", "extra_information_id", "cash_flow_statement_entry_id", "debit", "credit"],
                })
                cash_lines = [line for line in lines if line["account_id"][0] == cash_account["id"]]
                information_persisted = (
                    move["state"] == "created" and move["equal"] is True and len(lines) == 2
                    and len(cash_lines) == 1
                    and cash_lines[0]["extra_information_id"]
                    and cash_lines[0]["extra_information_id"][0] == extra_id
                    and cash_lines[0]["cash_flow_statement_entry_id"]
                    and cash_lines[0]["cash_flow_statement_entry_id"][0] == entry_id
                )
    finally:
        # 仅回收唯一摘要的草稿，再删除本测试创建且未被凭证引用的扩展信息记录。
        owned = execute("account.move", "search", [voucher_domain], {})
        if owned:
            states = execute("account.move", "read", [owned], {"fields": ["state"]})
            posted_ids = [item["id"] for item in states if item["state"] == "posted"]
            if posted_ids:
                execute("account.move", "action_cancel_post", [posted_ids], {"context": context})
            remaining = execute("account.move", "read", [owned], {"fields": ["state"]})
            assert all(item["state"] == "created" for item in remaining), "清理范围中出现不可安全撤回的凭证状态"
            assert execute("account.move", "unlink", [owned], {}), "现金流测试凭证未能清理"
        if extra_ids:
            assert execute("dy.account.move.line.extra.info", "unlink", [extra_ids], {}), "现金流扩展信息未能清理"
        cleanup_ok = (execute("account.move", "search_count", [voucher_domain], {}) == 0
                      and execute("dy.account.move.line.extra.info", "search_count", [["id", "in", extra_ids]], {}) == 0)

    # 分别记录缺项拦截、现金流信息持久化和测试数据清理结果。
    for assertion_id, actual in (
        ("cash_flow_item_is_required_for_configured_account", missing_item_blocked),
        ("cash_flow_item_and_extra_info_are_persisted", information_persisted),
        ("test_voucher_and_extra_info_are_cleaned", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-013-N", True, marks=pytest.mark.case("GL-013-N")),
        pytest.param("GL-013-O", False, marks=pytest.mark.case("GL-013-O")),
    ],
)
def test_required_analytic_validation(case_id, new_interface, e2e_case, voucher_interface,
                                      odoo_rpc, record_assertion):
    """验证启用强制辅助核算的科目在缺少和补齐辅助项时的保存及登账规则。"""
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建及清理辅助核算测试凭证")
    company_id = user["company_id"][0]
    context = ({"new_account": True, "type": "financial"} if new_interface else
               {"show_code_and_name": True, "create": True, "finance": True})
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前分类账没有科目结构或凭证类别")
    periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")

    # 仅选取当前结构中已启用强制辅助核算且无需其他辅助字段的科目。
    analytic_accounts = execute("account.account", "search_read", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "!=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False],
    ]], {"fields": ["analytic_plan_id"], "order": "id", "limit": 1})
    counterpart_accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False],
    ]], {"order": "id", "limit": 1})
    if not analytic_accounts or not counterpart_accounts:
        pytest.skip("当前科目结构没有一组满足条件的强制核算科目及普通科目")
    analytic_account = analytic_accounts[0]
    plan_id = analytic_account["analytic_plan_id"][0]
    instances = execute("dy.fin.account.analytic.plan.instance", "search", [[
        ["company_id", "=", company_id], ["analytic_plan_id", "=", plan_id],
    ]], {"order": "id", "limit": 1})
    if not instances:
        pytest.skip("强制核算方案没有可复用的当前公司辅助核算实例")
    analytic_instance_id = instances[0]

    # 无效样本和修正样本使用不同摘要，保证只清理本次创建的凭证。
    token = uuid.uuid4().hex[:12]
    invalid_reference = f"E2E-{case_id}-MISSING-{token}"
    valid_reference = f"E2E-{case_id}-VALID-{token}"
    references = (invalid_reference, valid_reference)
    domains = [["company_id", "=", company_id], ["create_uid", "=", uid],
               ["abstract", "in", list(references)]]
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def create_voucher(reference, include_analytic):
        """使用目标界面的正式服务端入口构造借贷平衡凭证。"""
        analytic_id = analytic_instance_id if include_analytic else False
        if new_interface:
            lines = [
                {"line_number": 1, "update_number": 1, "account_subject_id": analytic_account["id"],
                 "account_abstract": reference, "debit_amount": 10.0, "credit_amount": 0.0,
                 "analytic": {"analytics_id": analytic_id} if analytic_id else {}},
                {"line_number": 2, "update_number": 2, "account_subject_id": counterpart_accounts[0],
                 "account_abstract": reference, "debit_amount": 0.0, "credit_amount": 10.0, "analytic": {}},
            ]
            result = execute("account.move.new.form", "save_data", [[{
                "company_id": company_id, "current_time": defaults["date"], "gl_journal_id": journal_id,
                "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
                "attm_num": 1 if journal["check_attachment"] else 0, "financial_line_data": lines,
            }]], {"context": context})
            return result.get("financial_move_id", False)

        lines = [[0, 0, {
            "name": reference, "account_id": analytic_account["id"], "debit": 10.0, "credit": 0.0,
            "analytic_id": analytic_id, "line_number": 10, "update_number": 1,
        }], [0, 0, {
            "name": reference, "account_id": counterpart_accounts[0], "debit": 0.0, "credit": 10.0,
            "line_number": 20, "update_number": 2,
        }]]
        return execute("account.move", "create", [{
            "company_id": company_id, "journal_id": journal_id, "voucher_type_id": journal["voucher_type_id"][0],
            "date": defaults["date"], "period_id": periods[0], "abstract": reference,
            "attachment_number": 1 if journal["check_attachment"] else 0,
            "originator_id": user["employee_ids"][0], "line_ids": lines,
        }], {"context": context})

    missing_blocked = False
    valid_analytic_saved = False
    cleanup_ok = False
    try:
        # 新版在保存阶段校验；旧版允许暂存，但登账前由 account.move 校验阻止。
        try:
            invalid_move_id = create_voucher(invalid_reference, include_analytic=False)
        except OdooRPCError as error:
            message = str(error.odoo_message)
            missing_blocked = (error.odoo_name == "odoo.exceptions.ValidationError" and any(
                text in message for text in ("请录入辅助核算信息", "未维护辅助核算项，请补充后再操作")))
        else:
            invalid_rows = execute("account.move", "search", [[
                ["company_id", "=", company_id], ["abstract", "=", invalid_reference], ["create_uid", "=", uid],
            ]], {})
            if invalid_rows == [invalid_move_id]:
                try:
                    execute("account.move", "action_post", [[invalid_move_id]], {"context": context})
                except OdooRPCError as error:
                    message = str(error.odoo_message)
                    missing_blocked = (error.odoo_name == "odoo.exceptions.ValidationError"
                                       and "未维护辅助核算项" in message)

        if missing_blocked:
            valid_move_id = create_voucher(valid_reference, include_analytic=True)
            if valid_move_id:
                move, = execute("account.move", "read", [[valid_move_id]], {"fields": ["state", "equal", "line_ids"]})
                lines = execute("account.move.line", "read", [move["line_ids"]], {
                    "fields": ["account_id", "analytic_id", "debit", "credit"],
                })
                analytic_lines = [line for line in lines if line["account_id"][0] == analytic_account["id"]]
                valid_analytic_saved = (
                    move["state"] == "created" and move["equal"] is True and len(lines) == 2
                    and len(analytic_lines) == 1 and analytic_lines[0]["analytic_id"]
                    and analytic_lines[0]["analytic_id"][0] == analytic_instance_id
                )
    finally:
        # 当前制单人和唯一摘要是清理边界；异常非草稿状态不会被自动删除。
        owned = execute("account.move", "search", [domains], {})
        if owned:
            states = execute("account.move", "read", [owned], {"fields": ["state"]})
            posted_ids = [item["id"] for item in states if item["state"] == "posted"]
            if posted_ids:
                # 若错误路径意外允许登账，先走正式撤销流程回滚账簿影响。
                execute("account.move", "action_cancel_post", [posted_ids], {"context": context})
            remaining = execute("account.move", "read", [owned], {"fields": ["state"]})
            assert all(item["state"] == "created" for item in remaining), "清理范围中出现不可安全撤回的凭证状态"
            assert execute("account.move", "unlink", [owned], {}), "辅助核算测试凭证未能清理"
        cleanup_ok = execute("account.move", "search_count", [domains], {}) == 0

    # 分别记录缺项拦截、完整辅助项持久化和测试数据清理结果。
    for assertion_id, actual in (
        ("missing_analytic_blocks_save_or_post", missing_blocked),
        ("configured_analytic_is_persisted", valid_analytic_saved),
        ("test_vouchers_are_cleaned_up", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id


@pytest.mark.parametrize(
    ("case_id", "new_interface"),
    [
        pytest.param("GL-012-N", True, marks=pytest.mark.case("GL-012-N")),
        pytest.param("GL-012-O", False, marks=pytest.mark.case("GL-012-O")),
    ],
)
def test_foreign_currency_amount_and_rate_validation(case_id, new_interface, e2e_case, e2e_context,
                                                      voucher_interface, odoo_rpc, record_assertion):
    """验证两种凭证入口的原币汇率换算、无效汇率拦截及测试凭证清理。"""
    import uuid

    from dybot.runtime.runner import OdooRPCError

    assert e2e_case.id == case_id
    voucher_interface.require(new_interface, role=e2e_case.role)
    uid, execute = odoo_rpc(e2e_case.role, retry=False)
    user, = execute("res.users", "read", [[uid]], {"fields": ["company_id", "employee_ids"]})
    if not user["employee_ids"]:
        pytest.skip("当前制单账号未关联员工，无法创建和清理测试凭证")
    company_id = user["company_id"][0]
    context = ({"new_account": True, "type": "financial"} if new_interface else
               {"show_code_and_name": True, "create": True, "finance": True})
    defaults = execute("account.move", "default_get", [["date", "company_id", "journal_id"]], {"context": context})
    if defaults.get("company_id") != company_id or not defaults.get("date") or not defaults.get("journal_id"):
        pytest.skip("当前公司没有完整的默认日期或分类账")
    journal_id = defaults["journal_id"]
    journal, = execute("account.journal", "read", [[journal_id]], {
        "fields": ["account_structure_id", "voucher_type_id", "check_attachment"],
    })
    if not journal.get("account_structure_id") or not journal.get("voucher_type_id"):
        pytest.skip("当前默认分类账没有科目结构或凭证类别")
    settings = execute("res.config.settings", "search_read", [[["company_id", "=", company_id]]], {
        "fields": ["group_multi_currency"], "order": "id desc", "limit": 1,
    })
    if not settings or not settings[0].get("group_multi_currency"):
        pytest.skip("当前公司未启用多币种核算")
    company, = execute("res.company", "read", [[company_id]], {"fields": ["currency_id"]})
    company_currency_id = company["currency_id"][0]
    foreign_currencies = execute("res.currency", "search", [[
        ["active", "=", True], ["id", "!=", company_currency_id],
    ]], {"order": "id", "limit": 1})
    if not foreign_currencies:
        pytest.skip("当前账套没有启用的非本位币币种")
    open_periods = execute("dy.fin.account.period", "search", [[
        ["company_id", "=", company_id], ["state", "=", "open"], ["special", "=", False],
        ["date_from", "<=", defaults["date"]], ["date_to", ">=", defaults["date"]],
    ]], {"limit": 1})
    if not open_periods:
        pytest.skip("默认凭证日期没有对应的开放常规期间")
    accounts = execute("account.account", "search", [[
        ["company_id", "=", company_id], ["account_structure_id", "=", journal["account_structure_id"][0]],
        ["type", "=", "other"], ["active_flag", "=", True], ["analytic_plan_id", "=", False],
        ["partner_unit_ids", "=", False], ["cash_flow_st_required", "=", False],
    ]], {"order": "id", "limit": 2})
    if len(accounts) != 2:
        pytest.skip("当前科目结构中没有两个无需辅助核算的有效明细科目")

    # 唯一摘要用于定位本次失败尝试和成功草稿，确保清理不影响既有业务凭证。
    reference = f"E2E-{case_id}-{uuid.uuid4().hex[:12]}"
    domain = [["company_id", "=", company_id], ["abstract", "=", reference], ["create_uid", "=", uid]]
    foreign_currency_id = foreign_currencies[0]
    expected = {item["id"]: item["expected"] for item in e2e_case.assertions}

    def voucher_lines(rate):
        """构造一条外币借方和一条本位币贷方，按已知汇率形成平衡凭证。"""
        if new_interface:
            return [
                {"line_number": 1, "update_number": 1, "account_subject_id": accounts[0],
                 "account_abstract": reference, "debit_amount": 200.0, "credit_amount": 0.0,
                 "analytic": {"currency_id": foreign_currency_id, "original_debit": 100.0, "rate": rate}},
                {"line_number": 2, "update_number": 2, "account_subject_id": accounts[1],
                 "account_abstract": reference, "debit_amount": 0.0, "credit_amount": 200.0, "analytic": {}},
            ]
        return [[0, 0, {
            "name": reference, "account_id": accounts[0], "debit": 200.0, "credit": 0.0,
            "original_debit": 100.0, "currency_id": foreign_currency_id, "rate": rate,
            "line_number": 10, "update_number": 1,
        }], [0, 0, {
            "name": reference, "account_id": accounts[1], "debit": 0.0, "credit": 200.0,
            "line_number": 20, "update_number": 2,
        }]]

    def save(rate):
        """按目标界面的真实服务端接口创建凭证草稿。"""
        if new_interface:
            values = {
                "company_id": company_id, "current_time": defaults["date"], "gl_journal_id": journal_id,
                "voucher_type_id": journal["voucher_type_id"][0], "originator_id": user["employee_ids"][0],
                "attm_num": 1 if journal["check_attachment"] else 0,
                "financial_line_data": voucher_lines(rate),
            }
            result = execute("account.move.new.form", "save_data", [[values]], {"context": context})
            return result.get("financial_move_id", False)
        values = {
            "company_id": company_id, "journal_id": journal_id,
            "voucher_type_id": journal["voucher_type_id"][0], "date": defaults["date"],
            "period_id": open_periods[0], "abstract": reference,
            "attachment_number": 1 if journal["check_attachment"] else 0,
            "originator_id": user["employee_ids"][0], "line_ids": voucher_lines(rate),
        }
        return execute("account.move", "create", [values], {"context": context})

    invalid_rate_rejected = False
    conversion_matches = False
    cleanup_ok = False
    try:
        # 负汇率在两种界面均不会被默认值覆盖，应由凭证行汇率约束拒绝保存。
        try:
            save(-1.0)
        except OdooRPCError as error:
            error_message = str(error.odoo_message)
            invalid_rate_rejected = (
                error.odoo_name == "odoo.exceptions.ValidationError"
                and any(message in error_message for message in (
                    "Exchange rate cannot be negative or 0", "汇率不能为负数或0", "汇率不能小于等于0",
                ))
            )
        assert execute("account.move", "search_count", [domain], {}) == 0, "无效汇率请求不应留下凭证"

        # 修正为明确的正汇率后重试，核对原币金额、汇率和本位币金额的对应关系。
        move_id = save(2.0)
        if move_id:
            move, = execute("account.move", "read", [[move_id]], {"fields": ["state", "equal", "line_ids"]})
            lines = execute("account.move.line", "read", [move["line_ids"]], {
                "fields": ["debit", "credit", "original_debit", "original_credit", "rate", "currency_id"],
            })
            foreign_lines = [line for line in lines if line.get("currency_id")
                             and line["currency_id"][0] == foreign_currency_id]
            conversion_matches = (
                move["state"] == "created" and move["equal"] is True and len(lines) == 2
                and len(foreign_lines) == 1
                and foreign_lines[0]["original_debit"] == 100.0
                and foreign_lines[0]["rate"] == 2.0 and foreign_lines[0]["debit"] == 200.0
                and sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines) == 200.0
            )
    finally:
        # 只删除本用例唯一摘要下的草稿；若出现异常状态则拒绝自动清理。
        owned = execute("account.move", "search", [domain], {})
        if owned:
            states = execute("account.move", "read", [owned], {"fields": ["state"]})
            assert all(item["state"] == "created" for item in states), "清理范围中出现非草稿凭证，拒绝删除"
            assert execute("account.move", "unlink", [owned], {}), "外币汇率测试凭证未能清理"
        cleanup_ok = execute("account.move", "search_count", [domain], {}) == 0

    # 每项检查均写入结构化结果，并与冻结标准用例逐项比对。
    for assertion_id, actual in (
        ("foreign_amount_converts_at_entered_rate", conversion_matches),
        ("nonpositive_exchange_rate_is_rejected", invalid_rate_rejected),
        ("test_voucher_is_cleaned_up", cleanup_ok),
    ):
        record_assertion(assertion_id, actual)
        assert actual == expected[assertion_id], assertion_id
