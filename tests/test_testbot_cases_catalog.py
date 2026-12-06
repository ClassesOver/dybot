import ast
import base64
import io
import os
import re
import tokenize
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from io import BytesIO
from urllib.parse import quote_plus

from docx import Document
from openpyxl import Workbook

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

from dybot.api import create_app
from dybot.runtime.runner import OdooRPCError
from dybot.runtime.store import Store
from dybot.testbot.cases.catalog import MODULES, get_module, list_modules
from dybot.testbot.cases.modules.dy_fin_acc.scripts import test_dy_fin_acc_01 as draft_script
from dybot.testbot.cases.modules.dy_fin_acc.scripts import test_dy_fin_acc_02 as roles_script
from dybot.testbot.cases.modules.dy_fin_acc.scripts import test_dy_fin_acc_05 as report_script
from dybot.testbot.cases.modules.dy_fin_acc.scripts import test_dy_fin_acc_06 as ledger_script


def _case_markers(tree):
    case_ids = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        function = node.func
        if (
            isinstance(function, ast.Attribute)
            and function.attr == "case"
            and isinstance(function.value, ast.Attribute)
            and function.value.attr == "mark"
            and isinstance(function.value.value, ast.Name)
            and function.value.value.id == "pytest"
            and isinstance(node.args[0], ast.Constant)
        ):
            case_ids.append(node.args[0].value)
    return case_ids


def _contains_chinese(text):
    return re.search(r"[\u4e00-\u9fff]", text) is not None


def test_numbered_cases_are_bound_to_standalone_scripts():
    assert set(MODULES) == {"dy_fin_acc", "dy_fin_gaap", "dy_fin_mdm"}
    all_case_ids = []
    priorities = Counter()

    for module, details in MODULES.items():
        expected_cases = {case["id"] for case in details["cases"]}
        cases_by_id = {case["id"]: case for case in details["cases"]}
        all_case_ids.extend(expected_cases)
        priorities.update(case["priority"] for case in details["cases"])
        script_case_ids = []

        for script in details["scripts"]:
            source = script["file"].read_text(encoding="utf-8")
            tree = ast.parse(source)
            bound_cases = _case_markers(tree)
            assert set(bound_cases) == set(script["case_ids"])
            # 用例中冻结的每个断言都必须在绑定脚本中有明确引用。
            for case_id in script["case_ids"]:
                for assertion in cases_by_id[case_id].get("assertions", []):
                    assert assertion["id"] in source
            # 标准脚本的注释和文档字符串统一使用中文，保持用例说明可直接供业务人员复核。
            for token in tokenize.generate_tokens(io.StringIO(source).readline):
                if token.type == tokenize.COMMENT:
                    assert _contains_chinese(token.string)
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    docstring = ast.get_docstring(node)
                    if docstring:
                        assert _contains_chinese(docstring)
            assert len(bound_cases) == len(set(bound_cases))
            assert len(bound_cases) <= 10
            assert not any(isinstance(node, ast.ImportFrom) and node.level for node in ast.walk(tree))
            script_case_ids.extend(bound_cases)

        assert set(script_case_ids) == expected_cases
        assert len(script_case_ids) == len(set(script_case_ids))
        assert all(case["module"] == module for case in details["cases"])
        assert all(case["priority"] in {"P0", "P1", "P2"} for case in details["cases"])

    assert len(all_case_ids) == 126
    assert len(all_case_ids) == len(set(all_case_ids))
    assert priorities == {"P0": 61, "P1": 64, "P2": 1}
    assert get_module("sale") is None


def test_single_company_role_scope_records_authorized_read_before_cross_company_skip():
    """单公司环境没有跨公司岗位时，仍保留本公司授权读取的实测断言。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-001-O")
    observations = {}

    def execute(model, method, args, options):
        if (model, method) == ("ir.module.module", "search_count"):
            return 1
        if (model, method) == ("res.users", "read"):
            return [{"id": 7, "company_id": [3, "Company"], "company_ids": [3]}]
        if (model, method) == ("account.move", "search"):
            return [42]
        if (model, method) == ("account.move", "search_count"):
            return 1
        raise AssertionError(f"未预期的 Odoo 调用 {(model, method)}")

    def require_addon(capability_id, probe, reason):
        assert capability_id == "dy_fin_acc"
        assert probe(execute) is True

    def require_interface(new_interface, role=None):
        assert new_interface is False
        assert role is None

    context = SimpleNamespace(roles=("accountant",))
    case_context = SimpleNamespace(id=case["id"], role=None, assertions=case["assertions"])
    with pytest.raises(pytest.skip.Exception, match="没有已登记且未获源公司授权的岗位"):
        roles_script.test_voucher_roles_respect_company_read_scope(
            case["id"], case_context, context, SimpleNamespace(require=require_interface),
            SimpleNamespace(require=require_addon), lambda role, *, retry: (7, execute), observations.__setitem__,
        )

    assert observations == {"authorized_company_role_can_read_posted_voucher": True}


def test_multi_company_role_scope_records_authorized_and_denied_reads():
    """多公司范围不重叠时，分别记录授权读取和越权读取拒绝结果。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-001-O")
    observations = {}
    users = {
        7: {"id": 7, "company_id": [3, "Company A"], "company_ids": [3]},
        8: {"id": 8, "company_id": [5, "Company B"], "company_ids": [5]},
        9: {"id": 9, "company_id": [8, "Company C"], "company_ids": [8]},
    }
    vouchers = {3: 42, 5: 52, 8: 82}

    def execute_for(user_id):
        def execute(model, method, args, options):
            if (model, method) == ("ir.module.module", "search_count"):
                return 1
            if (model, method) == ("res.users", "read"):
                return [users[user_id]]
            if (model, method) == ("account.move", "search"):
                company_id = next(term[2] for term in args[0] if term[0] == "company_id")
                return [vouchers[company_id]]
            if (model, method) == ("account.move", "search_count"):
                move_id = next(term[2] for term in args[0] if term[0] == "id")
                return int(move_id == vouchers[users[user_id]["company_id"][0]])
            raise AssertionError(f"未预期的 Odoo 调用 {(model, method)}")

        return execute

    role_users = {
        "accountant": (7, execute_for(7)),
        "other_company": (8, execute_for(8)),
        "budget_accountant": (9, execute_for(9)),
    }

    def connect(role, *, retry):
        assert retry is False
        return role_users[role]

    def require_addon(capability_id, probe, reason):
        assert capability_id == "dy_fin_acc"
        assert probe(execute_for(7)) is True

    def require_interface(new_interface, role=None):
        assert new_interface is False
        assert role is None

    case_context = SimpleNamespace(id=case["id"], role=None, assertions=case["assertions"])
    roles_script.test_voucher_roles_respect_company_read_scope(
        case["id"], case_context, SimpleNamespace(roles=tuple(role_users)),
        SimpleNamespace(require=require_interface), SimpleNamespace(require=require_addon),
        connect, observations.__setitem__,
    )

    assert observations == {item["id"]: True for item in case["assertions"]}


@pytest.mark.parametrize("new_interface,case_id", [(True, "GL-002-N"), (False, "GL-002-O")])
@pytest.mark.parametrize("discard_saves_changes", [False, True])
def test_financial_draft_records_observations_and_cleans_up(new_interface, case_id, discard_saves_changes, monkeypatch):
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == case_id)
    defaults = {"date": "2026-01-20", "company_id": 3, "journal_id": 5}
    observations = {}
    created = {}
    deleted = []

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"id": 7, "company_id": [3, "Company"], "employee_ids": [8]}]
            case "dy.fin.account.period", "search_count":
                return 1
            case "account.move", "default_get":
                assert options["context"].get("new_account", False) is new_interface
                return defaults
            case "account.journal", "read":
                return [{"id": 5, "account_structure_id": [6, "Chart"], "voucher_type_id": [9, "General"],
                         "default_originator_id": False, "allow_edit_not_originator": False}]
            case "account.account", "search":
                return [10, 11]
            case "ir.model.data", "xmlid_to_res_model_res_id":
                action = "action_account_move_new_form" if new_interface else "action_account_move_create"
                assert args == [f"dy_fin_acc.{action}"]
                return "ir.actions.act_window", 20
            case "account.move.new.form", "create_move_new_form":
                assert new_interface and options["context"]["new_account"]
                vals = args[0]
                assert vals["save_mode"] == "create"
                created.update(date=vals["current_time"], company_id=vals["company_id"],
                               journal_id=vals["gl_journal_id"], voucher_type_id=vals["voucher_type_id"],
                               abstract=vals["financial_datas"][0]["name"], attachment_number=vals["attm_num"],
                               line_ids=[[0, 0, line] for line in vals["financial_datas"]])
                return {"state": "success", "financial_move_id": 12}
            case "account.move", "create":
                assert not new_interface
                created.update(args[0])
                return 12
            case "account.move", "read":
                return [{**created, "id": 12, "state": "created", "line_ids": [13, 14]}]
            case "account.move.line", "read":
                return [{**line, "move_id": [12, "Draft"]} for _, _, line in created["line_ids"]]
            case "account.move", "search" | "search_count":
                assert ["abstract", "=", created["abstract"]] in args[0]
                assert ["create_uid", "=", 7] in args[0]
                return [12] if method == "search" else 0
            case "account.move", "unlink":
                deleted.extend(args[0])
                return True
        pytest.fail(f"Unexpected Odoo call {model}.{method}")

    def require_interface(expected, *, role):
        assert expected is new_interface and role == case.role

    def require_addon(capability, probe, reason):
        assert capability.startswith("dy_fin_acc.action_account_move_") and reason and probe(execute)

    page = object()

    def discard_edit(browser_page, url, action_id, interface, move_id, reference):
        assert (browser_page, url, action_id, interface, move_id) == (page, "https://odoo.example", 20, new_interface, 12)
        assert reference == created["abstract"]
        if discard_saves_changes:
            created["attachment_number"] = 2

    monkeypatch.setattr(draft_script, "_discard_attachment_edit", discard_edit)
    case = SimpleNamespace(**case)
    setup = draft_script.financial_setup.__wrapped__(new_interface, case, SimpleNamespace(require=require_addon),
                                                     SimpleNamespace(require=require_interface),
                                                     lambda role, *, retry: (7, execute))
    context = SimpleNamespace(reference="test-run", base_url="https://odoo.example")
    args = (new_interface, case, context, setup, lambda role: page, observations.__setitem__)
    if discard_saves_changes:
        with pytest.raises(AssertionError):
            draft_script.test_save_financial_draft(*args)
    else:
        draft_script.test_save_financial_draft(*args)

    assert deleted == [12]
    assert observations == {"draft_state": "created", "saved_header_matches": True, "saved_lines_match": True,
                            "discard_preserves_draft": not discard_saves_changes}


@pytest.mark.parametrize("new_interface,allow_zero", [(True, False), (False, True)])
@pytest.mark.parametrize("post_result", ["business_rejection", "unexpected_post", "permission_error"])
def test_financial_amount_cases_validate_and_clean_up(new_interface, allow_zero, post_result):
    """模拟两版业务响应，覆盖零金额规则和违规样本意外登账后的撤回。"""
    case_id = "GL-003-N" if new_interface else "GL-003-O"
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == case_id)
    moves = {}
    observations = {}
    actions = []

    def reject(message):
        raise OdooRPCError({"data": {"name": "odoo.exceptions.ValidationError", "message": message}})

    def execute(model, method, args, options):
        if model == "res.company":
            return [{"id": 3, "currency_id": [4, "CNY"]}]
        if model == "res.currency":
            return [{"id": 4, "decimal_places": 2}]
        if method in {"create", "create_move_new_form"}:
            vals = args[0]
            assert (method == "create_move_new_form") is new_interface
            lines = vals["financial_datas"] if new_interface else [line[2] for line in vals["line_ids"]]
            debit, credit = (sum(line[key] for line in lines) for key in ("debit", "credit"))
            if not (debit or credit) and not allow_zero:
                reject("凭证金额为0，不允许保存")
            moves[12] = {"id": 12, "state": "created", "equal": debit == credit and debit > 0,
                         "line_ids": lines, "abstract": lines[0]["name"]}
            return {"state": "success", "financial_move_id": 12} if new_interface else 12
        if model == "account.move.line":
            return args[0]
        if method == "read":
            return [moves[args[0][0]].copy()]
        if method in {"search", "search_count"}:
            ids = [move["id"] for move in moves.values() if ["abstract", "=", move["abstract"]] in args[0]]
            return ids if method == "search" else len(ids)
        if method == "unlink":
            for move_id in args[0]:
                assert moves[move_id]["state"] == "created"
                del moves[move_id]
            return True
        if method == "button_functions":
            assert new_interface
            move = moves[args[0]["financial_move_id"]]
            method = args[0]["function"]
        else:
            move = moves[args[0][0]]
        actions.append(method)
        if not move["equal"]:
            if method == "action_checkout":
                reject("不平衡凭证不允许审核")
            if method == "action_post" and post_result == "business_rejection":
                reject("不平衡凭证不允许登账")
            if method == "action_post" and post_result == "permission_error":
                # 即使错误文字相同，权限异常也不能作为业务校验通过的证据。
                raise OdooRPCError({"data": {"name": "odoo.exceptions.AccessError", "message": "不平衡凭证不允许登账"}})
        move["state"] = {"action_checkout": "checked", "action_sign": "signed", "action_post": "posted",
                         "action_cancel_post": "signed", "action_cancel_sign": "checked",
                         "action_cancel_checkout": "created"}[method]

    setup = SimpleNamespace(execute=execute, company_id=3, uid=7, new_interface=new_interface,
                            defaults={"company_id": 3, "date": "2026-01-20", "journal_id": 5},
                            journal={"allow_total_amount_be_zero": allow_zero, "allow_self_approve": True,
                                     "to_check": True, "to_sign": True},
                            accounts=[10, 11], voucher_type=9, originator=8, context={})
    args = (SimpleNamespace(**case), SimpleNamespace(reference="test-run"), setup, observations.__setitem__)
    if post_result == "unexpected_post":
        with pytest.raises(AssertionError, match="unbalanced"):
            draft_script.test_financial_amount_validation(*args)
        assert observations == {"balanced": True, "unbalanced": False}
    elif post_result == "permission_error":
        with pytest.raises(OdooRPCError) as error:
            draft_script.test_financial_amount_validation(*args)
        assert error.value.odoo_name == "odoo.exceptions.AccessError"
        assert observations == {"balanced": True}
    else:
        draft_script.test_financial_amount_validation(*args)
        assert observations == {item["id"]: True for item in case["assertions"]}
    assert actions[:6] == ["action_checkout", "action_sign", "action_post", "action_cancel_post",
                           "action_cancel_sign", "action_cancel_checkout"]
    assert not moves


def test_financial_account_picker_uses_matching_odoo_response():
    """同一页面有多个 RPC 时，只读取当前科目搜索的响应与域。"""
    events = []

    def response(model, name):
        params = {"model": model, "method": "name_search", "kwargs": {"name": name, "args": []}}
        request = SimpleNamespace(method="POST", url="https://odoo.example/web/dataset/call_kw",
                                  post_data_json={"params": params})
        return SimpleNamespace(request=request, ok=True, json=lambda: {"result": [[10, "1000 现金"]]})

    @contextmanager
    def expect_response(predicate):
        assert not predicate(response("res.partner", "1000"))
        assert not predicate(response("account.account", "9999"))
        matched = response("account.account", "1000")
        assert predicate(matched)
        events.append("监听响应")
        yield SimpleNamespace(value=matched)

    page = SimpleNamespace(expect_response=expect_response)
    account_input = SimpleNamespace(fill=events.append, press=events.append)
    results, kwargs = draft_script._account_picker_results(page, account_input, "1000")
    assert events == ["监听响应", "1000", "End"]
    assert results == [[10, "1000 现金"]] and kwargs == {"name": "1000", "args": []}


@pytest.mark.parametrize("new_interface", [True, False])
@pytest.mark.parametrize("allow_self_approve", [True, False])
def test_voucher_workflow_evidence_uses_configured_steps(new_interface, allow_self_approve, monkeypatch):
    """验证分类账权限、正向流转、日志和混合状态批量拒绝的证据汇总。"""
    case_id = "GL-005-N" if new_interface else "GL-005-O"
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == case_id)
    stored = {}
    evidence = {}
    clicked = []
    amounts = [(10.0, 0.0), (0.0, 10.0)]
    wizard_model = "dy.account.move.post.wizard"

    def reject(message):
        raise OdooRPCError({"data": {"name": "odoo.exceptions.ValidationError", "message": message}})

    def execute(model, method, args, options):
        if model == "account.journal":
            return [{"id": 5, "audit_employee_ids": [7], "sign_employee_ids": [7], "post_employee_ids": [7],
                     "allow_cancel_post": True, "cancel_post_ids": [7]}]
        if model == "account.move":
            return [stored[args[0][0]].copy()]
        if model == "ir.model.data":
            return "ir.actions.act_window", 20
        if model == "ir.actions.actions":
            return {"action": [{"res_model": wizard_model}]}
        assert model == wizard_model
        if method == "create":
            assert options["context"]["active_ids"] == [12, 13]
            return 25
        if method == "move_post":
            reject("凭证已完成登账，请勿重复操作。")
        assert method == "unlink" and args == [[25]]

    def create_voucher(setup, reference, entries):
        assert entries == amounts
        move_id = 12 + len(stored)
        stored[move_id] = {"id": move_id, "state": "created", "originator_id": [8, "制单人"],
                           "auditor_id": False, "signatory_id": False, "post_employee_id": False,
                           "line_ids": [14, 15]}
        return move_id

    @contextmanager
    def owned_vouchers(setup, reference):
        previous_ids = set(stored)
        try:
            yield
        finally:
            for move_id in set(stored) - previous_ids:
                del stored[move_id]

    def click(page, interface, method, button, move_id):
        assert interface is new_interface and move_id == 12
        state, operator = {"action_checkout": ("checked", "auditor_id"), "action_sign": ("signed", "signatory_id"),
                           "action_post": ("posted", "post_employee_id")}[method]
        stored[move_id].update({"state": state, operator: [8, "经办人"]})
        clicked.append(method)

    def repeat_or_self_audit(setup, move_id, method):
        assert move_id == 12
        if not allow_self_approve:
            reject("无法审核自创建的凭据。")
        reject({"action_checkout": "凭证已完成审核", "action_sign": "凭证已完成签字",
                "action_post": "凭证已完成登账"}[method])

    monkeypatch.setattr(draft_script, "_create_voucher", create_voucher)
    monkeypatch.setattr(draft_script, "_owned_vouchers", owned_vouchers)
    monkeypatch.setattr(draft_script, "_open_draft", lambda *args: None)
    monkeypatch.setattr(draft_script, "_click_workflow_action", click)
    monkeypatch.setattr(draft_script, "_voucher_action", repeat_or_self_audit)
    monkeypatch.setattr(draft_script, "expect", lambda locator: SimpleNamespace(
        to_be_disabled=lambda: None, to_be_hidden=lambda: None))
    monkeypatch.setattr(draft_script, "_posted_log_lines", lambda execute, move_id: (
        [{"id": 21, "add_line_ids": [22, 23]}], [
            {"balance_id": "14", "standard_debit": 10.0, "standard_credit": 0.0},
            {"balance_id": "15", "standard_debit": 0.0, "standard_credit": 10.0},
        ],
    ))
    setup = SimpleNamespace(execute=execute, uid=7, originator=8, context={}, action_name="action_account_move_new_form",
                            journal={"id": 5, "to_check": True, "to_sign": True, "allow_self_approve": allow_self_approve})
    run = SimpleNamespace(reference="test-run", base_url="https://odoo.example")
    args = (new_interface, SimpleNamespace(**case), run, setup,
            lambda role: SimpleNamespace(locator=lambda selector: selector), evidence.__setitem__)
    if allow_self_approve:
        draft_script.test_financial_voucher_workflow(*args)
        assert clicked == ["action_checkout", "action_sign", "action_post"]
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        with pytest.raises(pytest.skip.Exception, match="独立审核岗位"):
            draft_script.test_financial_voucher_workflow(*args)
        assert not clicked and evidence == {"self_audit_respects_journal": True}
    assert not stored


@pytest.mark.parametrize("new_interface", [True, False])
@pytest.mark.parametrize("audit,sign", [(True, True), (True, False), (False, True), (False, False)])
def test_voucher_withdrawal_branches_and_cleanup(new_interface, audit, sign, monkeypatch):
    """模拟各分类账分支，验证撤回顺序、证据及唯一摘要清理；不代替真实账套验收。"""
    case_id = "GL-006-N" if new_interface else "GL-006-O"
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == case_id)
    state = {}
    observations = {}
    clicked = []

    def create(setup, reference, amounts):
        state.update(id=12, state="created", auditor_id=False, signatory_id=False, attachment_number=1, line_ids=[14, 15])
        assert case_id in reference
        return 12

    def action(method):
        match method:
            case "action_checkout":
                assert state["state"] == "created"
                state.update(state="checked", auditor_id=[8, "审核人"])
            case "action_sign":
                assert state["state"] == ("checked" if audit else "created")
                state.update(state="signed", signatory_id=[8, "签字人"])
            case "action_cancel_checkout":
                if state["state"] != "checked":
                    reject("凭证已取消审核")
                state.update(state="created", auditor_id=False)
            case "action_cancel_sign":
                if state["state"] != "signed":
                    reject("凭证已取消签字")
                state.update(state="checked" if audit else "created", signatory_id=False)
            case _:
                pytest.fail(f"撤回用例不应执行：{method}")

    def reject(message):
        raise OdooRPCError({"data": {"name": "odoo.exceptions.ValidationError", "message": message}})

    def unauthorized_execute(model, method, args, options):
        if model == "account.move" and method in {"action_cancel_sign", "action_cancel_checkout"}:
            raise OdooRPCError({"data": {
                "name": "odoo.exceptions.AccessError", "message": "岗位无撤回权限",
            }})
        return execute(model, method, args, options)

    def execute(model, method, args, options):
        match model, method:
            case "account.journal", "read":
                return [{"id": 5, "audit_employee_ids": [7], "sign_employee_ids": [7]}]
            case "ir.model.data", "xmlid_to_res_model_res_id":
                return "ir.actions.act_window", 20
            case "account.move", "read":
                return [state.copy()]
            case "account.move", "search" | "search_count":
                if method == "search_count" and ["id", "=", 12] in args[0]:
                    return 1
                company, abstract, creator = args[0]
                assert company == ["company_id", "=", 3] and creator == ["create_uid", "=", 7]
                assert abstract[:2] == ["abstract", "="] and case_id in abstract[2]
                return [12] if method == "search" else len(state)
            case "account.move", "unlink":
                assert args == [[12]] and state["state"] == "created"
                state.clear()
                return True
            case "account.move", "action_cancel_sign" | "action_cancel_checkout":
                action(method)
            case _:
                pytest.fail(f"意外的 RPC：{model}.{method}")

    def click(page, interface, method, button, move_id):
        assert interface is new_interface and move_id == 12
        action(method)
        clicked.append(method)

    def locator(selector):
        def click():
            if selector in ("button#save", ".o_form_button_save"):
                assert state["state"] == "created"
                state["attachment_number"] = 2
        return SimpleNamespace(click=click, fill=lambda value: value == "2", press=lambda key: key == "Tab")

    monkeypatch.setattr(draft_script, "_create_voucher", create)
    monkeypatch.setattr(draft_script, "_open_draft", lambda *args: None)
    monkeypatch.setattr(draft_script, "_click_workflow_action", click)
    monkeypatch.setattr(draft_script, "_voucher_action", lambda setup, move_id, method: action(method))
    monkeypatch.setattr(draft_script, "expect", lambda locator: SimpleNamespace(
        to_be_disabled=lambda: None, to_be_hidden=lambda: None, to_be_visible=lambda: None,
    ))
    setup = SimpleNamespace(execute=execute, uid=7, originator=8, company_id=3, context={},
                            action_name="action_account_move_new_form" if new_interface else "action_account_move_create",
                            journal={"id": 5, "to_check": audit, "to_sign": sign, "allow_self_approve": True})
    run = SimpleNamespace(reference="run", base_url="https://odoo.example", roles=("unauthorized",))
    if audit or sign:
        draft_script.test_financial_voucher_withdrawal(
            new_interface, SimpleNamespace(**case), run, setup,
            lambda role: SimpleNamespace(locator=locator), observations.__setitem__,
            lambda role, **kwargs: (9, unauthorized_execute),
        )
    else:
        with pytest.raises(pytest.skip.Exception, match="没有审核或签字"):
            draft_script.test_financial_voucher_withdrawal(
                new_interface, SimpleNamespace(**case), run, setup,
                lambda role: SimpleNamespace(locator=locator), observations.__setitem__,
                lambda role, **kwargs: (9, execute),
            )
    assert clicked == (["action_cancel_sign"] if sign else []) + (["action_cancel_checkout"] if audit else [])
    assert not state
    assert observations == ({
        "invalid_withdrawal_preserves_state": True,
        "withdrawal_restores_prior_state": True,
        "edited_voucher_can_be_reprocessed": True,
        "unauthorized_withdrawal_blocked": True,
    } if audit or sign else {})


@pytest.mark.parametrize("defect", [None, "amount", "period", "empty_page"])
def test_bank_reconciliation_reads_rendered_report(defect):
    """模拟 Odoo 的查询结果，用真实浏览器检查表格数值、期间及空页面分支。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-028")
    evidence = {}
    statement = {
        "id": 41, "bank_name_id": [20, "测试银行"], "account_period_id": [11, "一月"],
        "left_closing_balance": 90, "right_closing_balance": 100,
        "recon_statement_bank_ids": [51, 52], "recon_statement_journal_ids": [53, 54],
    }

    def line(record_id, debit, credit, mark=0, method=False):
        return {"id": record_id, "debit": debit, "credit": credit,
                "reconciliation_mark": mark, "reconciliation_method": method}

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                assert ["name", "=", "action_report_bank_recon_statement"] in args[0]
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "测试公司"]}]
            case "res.partner.bank", "read":
                assert args == [[20]]
                return [{"acc_number": "TEST-001"}]
            case "dy.fin.acc.reconciliation.area", "read":
                assert args == [[51, 52]]
                return [line(51, 999, 0, 7, "manual_recon"), line(52, 4, 17)]
            case "dy.fin.acc.general.ledger.journal", "read":
                assert args == [[53, 54]]
                # 只有标识而无匹配方式的行也必须计入未达项。
                return [line(53, 30, 0, 8), line(54, 0, 6)]
            case "dy.fin.account.period", "search":
                return [11, 12, 13]
            case "dy.fin.acc.bank.reconciliation", _:
                domain = args[0]
                assert ["company_id", "=", 3] in domain and ["state", "=", "closed"] in domain
                if options.get("limit") == 20:
                    return [statement]
                assert ["bank_name_id", "=", 20] in domain
                other = {"id": 42, "account_period_id": [12, "二月"]}
                if method == "read_group":
                    return [statement, other]
                if method == "search":
                    assert domain[-1] == ["account_period_id", "=", 13]
                    return []
                return [statement] if domain[-1] == ["account_period_id", "=", 11] else [other]
            case _:
                pytest.fail(f"调节表用例不应执行：{model}.{method}")

    def serve(route):
        url = route.request.url
        if url.endswith("/41"):
            period = "一月"
        elif url.endswith("/42"):
            period = "一月" if defect == "period" else "二月"
        else:
            route.fulfill(content_type="text/html; charset=utf-8", body=("<html><body>错误</body></html>" if defect == "empty_page"
                          else '<div id="wrapwrap"><main></main></div>'))
            return
        final_book = "114.00" if defect == "amount" else "113.00"
        rows = "".join(f"<tr><td>账面</td><td>{book}</td><td>银行</td><td>{bank}</td></tr>" for book, bank in (
            ("100.00", "90.00"), ("17.00", "30.00"), ("4.00", "6.00"), (final_book, "114.00"),
        ))
        route.fulfill(content_type="text/html; charset=utf-8", body=f"""
            <div id="wrapwrap"><main><div class="page"><table class="table">
            <thead><tr><td><span>账号<span>TEST-001</span></span></td>
            <td><span>期间<span>{period}</span></span></td></tr></thead><tbody>{rows}</tbody>
            </table></div></main></div>
        """)

    def require(capability, probe, reason):
        assert probe(execute)

    run = SimpleNamespace(base_url="https://odoo-report.test")
    with sync_playwright() as playwright:
        channel = os.getenv("DYBOT_E2E_BROWSER_CHANNEL")
        if not channel and not Path(playwright.chromium.executable_path).exists():
            pytest.skip("本地未安装 Playwright Chromium")
        # 只拦截模拟域名，不登录或写入任何真实账套。
        with playwright.chromium.launch(channel=channel or "chromium") as browser:
            page = browser.new_page()
            page.route("https://odoo-report.test/**", serve)
            args = (SimpleNamespace(**case), run, SimpleNamespace(require=require), lambda role: (7, execute),
                    lambda role: page, evidence.__setitem__)
            if defect is None:
                report_script.test_bank_reconciliation_report(*args)
                assert evidence == {item["id"]: True for item in case["assertions"]}
            else:
                reason = {"amount": "unmatched_flows_and_adjusted_balances_match",
                          "period": "report_matches_selected_period", "empty_page": "页面不是标准 QWeb 报表"}[defect]
                with pytest.raises(AssertionError, match=reason):
                    report_script.test_bank_reconciliation_report(*args)


@pytest.mark.parametrize("defect", [None, "posting", "carry", "scope", "total", "parent", "rpc_error"])
def test_financial_balance_report_detects_wrong_results_and_cleans_wizard(defect):
    """模拟原始余额、凭证和产品报表，验证金额及方向错误不会被脚本吞掉。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-029")
    evidence, active, deleted = {}, {}, []

    def groups(debit, credit, pair):
        return [{"account_id": [20, "借方科目"], debit: pair, credit: 0},
                {"account_id": [21, "贷方科目"], debit: 0, credit: pair}]

    def line(account_id, values):
        # 模拟产品格式：零余额为空，其他金额保留两位小数并使用千分位。
        return {"account_id": account_id, **{
            field: f"{amount:,.2f}" if amount else ""
            for field, amount in zip(report_script._BALANCE_COLUMNS, values)
        }}

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                assert ["name", "=", "dy_fin_account_move_balance_report_action"] in args[0]
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "测试公司"], "lang": "zh_CN"}]
            case "dy.fin.account.period", "read":
                assert args == [[11]]
                return [{"order_sequence": 202601}]
            case "dy.fin.account.period", "search":
                assert ["order_sequence", "=", 202601] in args[0]
                return [11]
            case "account.account", "search_read":
                return [
                    {"id": 19, "type": "view", "balance_direction": "credit", "parent_id": False},
                    {"id": 20, "type": "other", "balance_direction": "debit", "parent_id": [19, "父级"]},
                    {"id": 21, "type": "other", "balance_direction": "credit", "parent_id": False},
                ]
            case "dy.fin.account.balance.sheet", "read_group":
                assert ["period_id", "=", 11] in args[0]
                return groups("standard_open_debit", "standard_open_credit", 1000)
            case "account.move.line", "read_group":
                assert options["orderby"] == "account_id"
                domain = args[0]
                if ["move_id.state", "=", "posted"] in domain:
                    return groups("debit", "credit", 25)
                assert ["move_id.equal", "=", True] in domain
                if ["period_id", "=", 11] in domain:
                    return groups("debit", "credit", 5)
                assert ["period_id.state", "!=", "done"] in domain
                assert ["period_id.order_sequence", "<", 202601] in domain
                return groups("debit", "credit", 4)
            case "dy.fin.account.balance.report", "default_get":
                return {"period_from_id": 11}
            case "dy.fin.account.balance.report", "create":
                wizard_id = 40 + len(deleted)
                active[wizard_id] = args[0]
                return wizard_id
            case "dy.fin.account.balance.report", "unlink":
                wizard_id = args[0][0]
                del active[wizard_id]
                deleted.append(wizard_id)
                return True
            case "dy.fin.account.balance.report", "open_report":
                if defect == "rpc_error":
                    raise OdooRPCError({})
                vals = active[args[0][0]]
                assert vals["company_id"] == 3 and vals["period_from_id"] == vals["period_to_id"] == 11
                pending = vals["include_unposted_entries"]
                start = 1004 if pending and defect != "carry" else 1000
                change = 30 if pending else 24 if defect == "posting" else 25
                end = start + change
                rows = [line(20, (start, 0, change, 0, end, 0))]
                if vals["account_from_id"]:
                    assert vals["account_from_id"] == vals["account_to_id"] == 20
                    if defect == "scope":
                        rows.append(line(21, (0, start, 0, change, 0, end)))
                    if not vals["detail_account"]:
                        sign = 1 if defect == "parent" else -1
                        rows.append(line(19, (0, sign * start, change, 0, 0, sign * end)))
                    total = (start, 0, change, 0, end, 0)
                else:
                    rows.append(line(21, (0, start, 0, change, 0, end)))
                    total = (start, start, change, change + (defect == "total"), end, end)
                return {"type": "ir.actions.dy.report", "tag": "dy_fin_balance_report_tag", "context": {
                    "data": vals, "lines": [*rows, line(False, total)],
                }}
            case _:
                pytest.fail(f"科目余额表用例不应执行：{model}.{method}")

    def require(capability, probe, reason):
        assert probe(execute)

    def connect(role, *, retry):
        assert not retry
        return 7, execute

    args = (SimpleNamespace(**case), SimpleNamespace(require=require), connect, evidence.__setitem__)
    if defect is None:
        report_script.test_financial_account_balance_report(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    elif defect == "rpc_error":
        with pytest.raises(OdooRPCError):
            report_script.test_financial_account_balance_report(*args)
    else:
        reason = {"posting": "posted_amounts_and_directed_balances_match", "carry": "unposted_adjustments_match",
                  "scope": "report_respects_company_period_and_account", "total": "trial_balance_and_totals_match",
                  "parent": "parent_account_rollup_matches"}[defect]
        with pytest.raises(AssertionError, match=reason):
            report_script.test_financial_account_balance_report(*args)
    assert not active and len(deleted) == {
        None: 4, "parent": 4, "scope": 3, "rpc_error": 1,
    }.get(defect, 2)


@pytest.mark.parametrize("new_interface,defect", [
    (False, None), (True, None), (False, "summary"), (False, "order"), (False, "page"),
    (False, "date"), (True, "wrong_move"), (False, "wrong_line"),
])
def test_financial_ledger_checks_sorting_paging_and_actual_target(new_interface, defect):
    """模拟报表与原始行，逐项验证排序、分页和新旧版凭证头定位。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-030")
    evidence, active, deleted = {}, {}, []
    start, end = "2026-01-03", "2026-01-14"
    rows = [
        {"id": 31, "date": start, "number": 2, "new_number": "记-2", "line_number": 10,
         "debit": 12, "credit": 0, "move_id": [41, "凭证"], "analytic_id": False, "account_id": [21, "科目"]},
        {"id": 32, "date": end, "number": 5, "new_number": "记-5", "line_number": 20,
         "debit": 0, "credit": 7, "move_id": [42, "凭证"], "analytic_id": [91, "辅助核算"], "account_id": [21, "科目"]},
    ]
    opts_domain = [["company_id", "=", 3], ["account_id", "=", 21], ["period_id", "=", 11]]

    def report_line(abstract, debit, credit, balance, item=None):
        return {
            "account_id": 21, "period_id": 11, "abstract": abstract, "debit": debit, "credit": credit,
            "balance": balance, "direction": "借", "account_move_id": item["id"] if item else False,
            **({"date": item["date"], "number": item["new_number"]} if item else {}),
        }

    def list_action(domain):
        return {"type": "ir.actions.act_window", "res_model": "account.move.line", "view_mode": "tree",
                "views": [[10, "list"]], "domain": domain, "context": {"report_link": True}}

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                assert len(args[0][1][2]) == 2
                return 2
            case "res.users", "read":
                return [{"company_id": [3, "公司"], "lang": "zh_CN"}]
            case "dy.fin.account.period", "read":
                assert args == [[11]]
                return [{"date_from": "2026-01-01", "order_sequence": 202601, "fiscal_year_id": [8, "本年"]}]
            case "dy.fin.account.period", "search":
                return [11] if ["order_sequence", "=", 202601] in args[0] else [9, 11]
            case "account.fiscal.year", "read":
                return [{"date_from": "2026-01-01"}]
            case "dy.fin.account.balance.sheet", "read_group":
                return [{"account_id": [21, "科目"], "standard_open_debit": 50, "standard_open_credit": 0}]
            case "account.move.line", "read_group":
                assert ["period_id", "in", [9, 11]] in args[0]
                return [{"account_id": [21, "科目"], "debit": 23, "credit": 13}]
            case "account.move.line", "search_read":
                if ["id", "=", 32] in args[0]:
                    return [rows[0] if defect == "wrong_line" else rows[1]]
                assert ["move_id.state", "=", "posted"] in args[0]
                return rows
            case "account.move.line", "read":
                assert args == [[32, 33]]
                return [{"account_id": [21, "科目"]}, {"account_id": [22, "对方科目"]}]
            case "account.move.line", "fields_view_get":
                assert options["view_id"] == 10
                return {"arch": '<tree default_order="period_id desc, date desc, number desc, line_number asc"/>'}
            case "account.move.line", "search":
                assert options["order"].endswith("line_number asc, id asc")
                if ["date", ">=", end] in args[0]:
                    assert ["date", "<=", end] in args[0]
                    return [32, 31] if defect == "date" else [32]
                if options.get("limit"):
                    return [[32], [32 if defect == "page" else 31]][options["offset"]]
                return [32, 31]
            case "dy.account.gl.detail.report", "default_get":
                return {"start_period_id": 11}
            case "dy.account.gl.detail.report", "create":
                assert args[0]["account_from_id"] == args[0]["account_to_id"] == 21
                assert not args[0]["include_unposted_journal_items"]
                active[70 + len(deleted)] = options["context"]["no_range_of_display"]
                return 70 + len(deleted)
            case "dy.account.gl.detail.report", "unlink":
                wizard_id = args[0][0]
                del active[wizard_id]
                deleted.append(wizard_id)
                return True
            case "dy.account.gl.detail.report", "open_report":
                detail = active[args[0][0]]
                entries = [report_line("分录一", 12, 0, 62, rows[0]), report_line("分录二", 0, 7, 55, rows[1])]
                if defect == "order":
                    entries.reverse()
                lines = [report_line("期初余额", 0, 0, 50), *(entries if detail else []),
                         report_line("本期合计", 13 if defect == "summary" else 12, 7, 55),
                         report_line("本年累计", 23, 13, 55)]
                data = {"company_id": 3, "period_from_id": 11, "period_to_id": 11, "include_unposted_journal_items": False}
                return {"type": "ir.actions.dy.report", "context": {"data": data, "lines": lines},
                        "tag": "dy_fin_acc_account_detail" if detail else "dy_fin_acc_account_gl_report"}
            case "dy.account.gl.detail.report", "open_action_gl_from":
                assert args == [21, 3, 11, 11, False, False, 11, "本期合计", False]
                return list_action(opts_domain)
            case "dy.account.gl.detail.report", "open_action_from":
                assert args == [32, 3, 11, 11, 11, False, False, "分录二", 21, False]
                return list_action([*opts_domain, ["id", "=", 32]])
            case "account.move.line", "open_account_move":
                assert args[0]["data"]["move_id"]["data"]["id"] == 42
                if new_interface:
                    return {"type": "ir.actions.client", "tag": "account_move_new_page",
                            "params": {"move_id": 41 if defect == "wrong_move" else 42, "move_type": "financial"}}
                return {"type": "ir.actions.act_window", "res_model": "account.move", "res_id": 42}
            case "account.move", "read":
                assert args == [[42]]
                return [{"id": 42, "state": "posted", "company_id": [3, "公司"], "period_id": [11, "期间"],
                         "new_number": "记-5", "line_ids": [32, 33]}]
            case _:
                pytest.fail(f"账簿用例不应执行：{model}.{method}")

    def require(capability, probe, reason):
        assert probe(execute)

    args = (SimpleNamespace(**case), SimpleNamespace(require=require), lambda role, *, retry: (7, execute),
            SimpleNamespace(is_new=lambda role: new_interface), evidence.__setitem__)
    if defect is None:
        report_script.test_financial_ledger_and_voucher_drilldown(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        reason = {"summary": "ledger_scope_and_amounts_match", "order": "detail_rows_sorted_and_balances_match",
                  "page": "drilldown_list_filters_and_pages_match", "date": "drilldown_list_filters_and_pages_match",
                  "wrong_move": "detail_drilldown_opens_source_voucher",
                  "wrong_line": "detail_drilldown_opens_source_voucher"}[defect]
        with pytest.raises(AssertionError, match=reason):
            report_script.test_financial_ledger_and_voucher_drilldown(*args)
        assert evidence[reason] is False
    assert not active and len(deleted) == (1 if defect == "summary" else 2)


@pytest.mark.parametrize("defect", [None, "number", "filter", "order", "page", "credit"])
def test_financial_voucher_search_validates_filters_pages_and_lines(defect):
    """模拟凭证查询结果，确认筛选、分页及凭证分录汇总错误均能被发现。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-031-N")
    evidence = {}
    moves = [
        {"id": 51, "company_id": [3, "公司"], "date": "2026-01-03", "number": 1, "new_number": "记-1",
         "source_type": "manual", "state": "posted", "abstract": "差旅报销 甲", "amount": 10,
         "equal": True, "line_ids": [61, 62]},
        {"id": 52, "company_id": [3, "公司"], "date": "2026-01-12", "number": 2, "new_number": "记-2",
         "source_type": "manual", "state": "posted", "abstract": "差旅报销 乙", "amount": 20,
         "equal": True, "line_ids": [63, 64]},
        {"id": 53, "company_id": [3, "公司"], "date": "2026-01-12", "number": 3, "new_number": "记-3",
         "source_type": "import", "state": "posted", "abstract": "差旅报销 丙", "amount": 5,
         "equal": True, "line_ids": [65, 66]},
    ]
    lines = [
        {"id": 61, "move_id": [51, "凭证"], "debit": 10, "credit": 0},
        {"id": 62, "move_id": [51, "凭证"], "debit": 0, "credit": 10},
        {"id": 63, "move_id": [52, "凭证"], "debit": 20, "credit": 0},
        {"id": 64, "move_id": [52, "凭证"], "debit": 0, "credit": 20},
        {"id": 65, "move_id": [53, "凭证"], "debit": 5, "credit": 0},
        {"id": 66, "move_id": [53, "凭证"], "debit": 0, "credit": 5},
    ]
    if defect == "credit":
        lines[3]["credit"] = 19

    def matches(domain, row):
        for field, operator, value in domain:
            actual = row[field]
            if field == "company_id":
                actual = actual[0]
            if operator == "=" and actual != value:
                return False
            if operator == ">=" and actual < value:
                return False
            if operator == "<=" and actual > value:
                return False
            if operator == "ilike" and value.casefold() not in actual.casefold():
                return False
        return True

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "公司"]}]
            case "dy.fin.account.period", "search_read":
                return [{"date_from": "2026-01-01", "date_to": "2026-01-31"},
                        {"date_from": "2025-12-01", "date_to": "2025-12-31"}]
            case "account.move", "search_read":
                domain = args[0]
                if any(term[0] == "source_type" for term in domain):
                    found = [row for row in moves if matches(domain, row)]
                    if defect == "filter":
                        found.append(moves[2])
                    if defect == "order":
                        found.reverse()
                    return found
                if any(term[0] == "number" for term in domain):
                    found = [row for row in moves if matches(domain, row)]
                    if defect == "number":
                        return [moves[1]]
                    return found
                return moves
            case "account.move", "search_count":
                return sum(matches(args[0], row) for row in moves)
            case "account.move", "search":
                found = [row["id"] for row in moves if matches(args[0], row)]
                if options.get("limit"):
                    if defect == "page" and options["offset"] == 1:
                        return []
                    return found[options["offset"]:options["offset"] + options["limit"]]
                return found
            case "account.move.line", "read":
                return [line for line in lines if line["id"] in args[0]]
            case "res.company", "read":
                return [{"currency_id": [1, "人民币"]}]
            case "res.currency", "read":
                return [{"rounding": 0.01}]
            case _:
                pytest.fail(f"GL-031 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    class VoucherInterface:
        def require(self, new_interface, *, role):
            assert new_interface and role is None

    args = (True, SimpleNamespace(**case), FeatureGate(), VoucherInterface(),
            lambda role, *, retry: (7, execute), evidence.__setitem__)
    if defect is None:
        report_script.test_financial_voucher_search_and_lines(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        assertion = {"number": "voucher_number_filter_matches",
                     "filter": "date_source_state_and_keyword_filters_match",
                     "order": "voucher_search_sorting_matches",
                     "page": "voucher_pagination_has_no_duplicates_or_gaps",
                     "credit": "voucher_rows_reconcile_to_header_totals"}[defect]
        with pytest.raises(AssertionError, match=assertion):
            report_script.test_financial_voucher_search_and_lines(*args)
        assert evidence[assertion] is False


@pytest.mark.parametrize("defect", [None, "balance_scope", "detail_tag", "partner_scope", "partner_tag"])
def test_financial_analytic_reports_use_selected_company_account_period_and_dimension(defect):
    """模拟两类辅助核算报表，验证筛选范围、报表标识和临时向导清理。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-032")
    evidence, active, deleted = {}, {}, []
    report_models = {
        "dy.account.analytic.balance.sheet.report": "dy_fin_acc_analytic_balance_statements_sheet",
        "analytic.balance.detail.report": "analytic_balance_statements_detail",
        "dy.fin.acc.partner.balance.sheet.report": "dy_fin_acc_partner_balance_statements_sheet",
        "partner.balance.detail.report": "dy_partner_balance_statements_detail",
    }

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "测试公司"]}]
            case "account.move.line", "search_read":
                if any(term[0] == "partner_id" for term in args[0]):
                    return [{"id": 71, "account_id": [21, "往来科目"], "period_id": [12, "期间"],
                             "partner_id": [81, "往来单位"], "debit": 8, "credit": 0}]
                return [{"id": 70, "account_id": [20, "辅助科目"], "period_id": [11, "期间"],
                         "analytic_id": [40, "辅助核算实例"]}]
            case "account.account", "read":
                return [{"partner_unit_ids": [91, 92]}]
            case "dy.fin.account.analytic.plan.instance.line", "search_read":
                return [{"analytic_account_id": [60, "辅助项"], "root_analytic_id": [50, "辅助类型"]}]
            case "dy.fin.account.period", "read":
                return [{"company_id": [3, "测试公司"], "special": False, "state": "open"}]
            case "account.analytic.account", "read":
                return [{"company_id": [3, "测试公司"], "type": "normal"}]
            case ("dy.account.analytic.balance.sheet.report" | "analytic.balance.detail.report"
                  | "dy.fin.acc.partner.balance.sheet.report" | "partner.balance.detail.report"), "create":
                report_id = 100 + len(active)
                active[(model, report_id)] = args[0]
                values = args[0]
                assert values["company_id"] == 3 and values["period_from_id"] == values["period_to_id"]
                assert values["account_from_id"] == values["account_to_id"]
                if model in {"dy.account.analytic.balance.sheet.report", "analytic.balance.detail.report"}:
                    assert values["period_from_id"] == 11 and values["account_from_id"] == 20
                    assert values["analytic_type"] == 50
                    assert values["analytic_from_id"] == values["analytic_to_id"] == 60
                else:
                    assert values["period_from_id"] == 12 and values["account_from_id"] == 21
                    assert values["partner_from_id"] == values["partner_to_id"] == 81
                return report_id
            case ("dy.account.analytic.balance.sheet.report" | "analytic.balance.detail.report"
                  | "dy.fin.acc.partner.balance.sheet.report" | "partner.balance.detail.report"), "turn_table":
                model_key = (model, args[0][0])
                values = active[model_key]
                tag = report_models[model]
                if defect == "detail_tag" and model == "analytic.balance.detail.report":
                    tag = "wrong_tag"
                if defect == "partner_tag" and model == "partner.balance.detail.report":
                    tag = "wrong_tag"
                dimension_field = "partner_id" if model in {
                    "dy.fin.acc.partner.balance.sheet.report", "partner.balance.detail.report",
                } else "analytic_id"
                dimension_id = 81 if dimension_field == "partner_id" else 60
                if defect == "balance_scope" and model == "dy.account.analytic.balance.sheet.report":
                    dimension_id = 61
                if defect == "partner_scope" and model == "dy.fin.acc.partner.balance.sheet.report":
                    dimension_id = 82
                return {"type": "ir.actions.dy.report", "tag": tag, "context": {
                    "data": {"company_id": values["company_id"], "period_from_id": values["period_from_id"],
                             "period_to_id": values["period_to_id"]},
                    "lines": [{"account_id": values["account_from_id"], dimension_field: dimension_id}],
                }}
            case ("dy.account.analytic.balance.sheet.report" | "analytic.balance.detail.report"
                  | "dy.fin.acc.partner.balance.sheet.report" | "partner.balance.detail.report"), "unlink":
                key = (model, args[0][0])
                del active[key]
                deleted.append(key)
                return True
            case _:
                pytest.fail(f"GL-032 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    args = (SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute), evidence.__setitem__)
    if defect is None:
        report_script.test_financial_analytic_balance_and_detail_reports(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        assertion = {"balance_scope": "analytic_balance_report_respects_selected_dimensions",
                     "detail_tag": "analytic_detail_report_respects_selected_dimensions",
                     "partner_scope": "partner_balance_report_respects_selected_dimensions",
                     "partner_tag": "partner_detail_report_respects_selected_dimensions"}[defect]
        with pytest.raises(AssertionError, match=assertion):
            report_script.test_financial_analytic_balance_and_detail_reports(*args)
        assert evidence[assertion] is False
    deleted_before_failure = {"balance_scope": 1, "detail_tag": 2, "partner_scope": 3, "partner_tag": 4}
    assert not active and len(deleted) == (4 if defect is None else deleted_before_failure[defect])


@pytest.mark.parametrize("defect", [None, "journal_scope", "journal_amount", "balance_amount"])
def test_cash_bank_reports_reconcile_to_voucher_and_register_sources(defect):
    """模拟现金日记账和余额表，核对凭证发生额、登记账日结及期末余额。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-033")
    evidence, active, deleted = {}, {}, []

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "测试公司"]}]
            case "account.account", "search_read":
                return [{"id": 20, "code": "1000", "name": "库存现金", "bank_or_cash": "cash"}]
            case "dy.fin.bank.cash.journal", "search_read":
                return [{"id": 50, "period_id": [11, "2026-01"], "bank_name_id": False, "line_ids": [60]}]
            case "dy.fin.bank.cash.journal.line", "search_read":
                return [{"cashier_date": "2026-01-31", "balance": 100, "amount_income": 20, "amount_paid": 5}]
            case "account.move.line", "search_read":
                return [{"id": 71, "date": "2026-01-04", "debit": 20, "credit": 0, "period_id": [11, "期间"]},
                        {"id": 72, "date": "2026-01-10", "debit": 0, "credit": 5, "period_id": [11, "期间"]}]
            case "dy.fin.account.period", "read":
                return [{"company_id": [3, "测试公司"], "date_from": "2026-01-01", "date_to": "2026-01-31",
                         "order_sequence": 202601, "special": False, "state": "open"}]
            case "dy.fin.cash.journal.report", "create":
                assert args[0]["company_id"] == 3 and args[0]["account_id"] == 20
                assert args[0]["start_period_id"] == args[0]["end_period_id"] == 11
                active["journal"] = args[0]
                return 80
            case "dy.fin.cash.journal.report", "open_report":
                assert options["context"]["cash"] is True and args == [[80]]
                account_id = 21 if defect == "journal_scope" else 20
                debit = 21 if defect == "journal_amount" else 20
                return {"type": "ir.actions.dy.report", "tag": "dy_fin_acc_cash", "context": {
                    "data": {"company_id": 3, "start_period_id": 11, "end_period_id": 11},
                    "lines": [
                        {"account_id": 20, "name": "期初余额", "debit": 0, "credit": 0, "balance": 85,
                         "am_id": 0, "am_date": "2026-01-01"},
                        {"account_id": account_id, "name": "现金收入", "debit": debit, "credit": 0,
                         "balance": 105 if debit == 21 else 105, "am_id": 71, "am_date": "2026-01-04"},
                        {"account_id": 20, "name": "现金支出", "debit": 0, "credit": 5,
                         "balance": 100, "am_id": 72, "am_date": "2026-01-10"},
                    ],
                }}
            case "dy.fin.cash.journal.report", "unlink":
                del active["journal"]
                deleted.append("journal")
                return True
            case "dy.fin.bank.cash.balance.sheet.report", "create":
                assert args[0]["company_id"] == 3 and args[0]["period_from_id"] == args[0]["period_to_id"] == 11
                assert args[0]["account_ids"] == [[6, 0, [20]]] and args[0]["show_bank"] is True
                active["balance"] = args[0]
                return 90
            case "dy.fin.bank.cash.balance.sheet.report", "action_preview":
                assert args == [[90]]
                this_debit = 19 if defect == "balance_amount" else 20
                return {"type": "ir.actions.dy.report", "tag": "bank_cash_balance_sheet_tag", "context": {
                    "data": {"lines": [["1000", "库存现金", "", 85, "", this_debit, 5, 100, ""]]},
                }}
            case "dy.fin.bank.cash.balance.sheet.report", "unlink":
                del active["balance"]
                deleted.append("balance")
                return True
            case _:
                pytest.fail(f"GL-033 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    args = (SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute), evidence.__setitem__)
    if defect is None:
        report_script.test_cash_bank_journal_and_balance_report(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        assertion = {"journal_scope": "cash_bank_journal_matches_source_entries",
                     "journal_amount": "cash_bank_journal_matches_source_entries",
                     "balance_amount": "cash_bank_balance_report_matches_register_totals"}[defect]
        with pytest.raises(AssertionError):
            report_script.test_cash_bank_journal_and_balance_report(*args)
        assert evidence[assertion] is False
    assert not active and len(deleted) == (1 if defect in {"journal_scope", "journal_amount"} else 2)


@pytest.mark.parametrize("defect", [None, "wrong_period"])
def test_financial_statement_reports_keep_selected_context_and_clean_wizards(defect):
    """模拟资产负债表和利润表查询，验证公司期间参数及向导清理。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-034")
    evidence, active, deleted = {}, {}, []

    def execute(model, method, args, options):
        match model, method:
            case "res.users", "read":
                return [{"company_id": [3, "示例公司"]}]
            case "dy.fin.account.period", "search_read":
                return [{"id": 11, "name": "2026-01", "date_from": "2026-01-01", "date_to": "2026-01-31",
                         "fiscal_year_id": [2, "2026"], "order_sequence": 202601}]
            case "dy.base.ureport.config", "search_read":
                return [{"id": 21, "code": "bs_standard", "report_type": [31, "资产负债表"],
                         "report_design_type": "ureport"},
                        {"id": 22, "code": "pl_standard", "report_type": [32, "利润表"],
                         "report_design_type": "ureport"}]
            case "dy.base.lookup.value", "read":
                return [{"id": 31, "code": "BS"}, {"id": 32, "code": "PL"}]
            case "ir.model.data", "search_count":
                return 1
            case (("dy.fin.acc.balance.sheet.para", "create")
                  | ("dy.fin.acc.profit.sheet.report", "create")):
                wizard_id = 100 if model == "dy.fin.acc.balance.sheet.para" else 101
                active[wizard_id] = args[0]
                return wizard_id
            case (("dy.fin.acc.balance.sheet.para", "open_report")
                  | ("dy.fin.acc.profit.sheet.report", "open_report")):
                wizard_id = args[0][0]
                values = active[wizard_id]
                selected_period = 12 if defect == "wrong_period" else values["period_id"]
                period_name = "2026-01-31" if values["report_id"] == 21 else "2026-01"
                return {"type": "ir.actions.dy.report.url", "target": "new",
                        "url": f"/ureport/preview?code={values['report_id']}&p_company_id={values['company_id']}"
                              f"&p_period_id={selected_period}&p_period_name={period_name}"}
            case (("dy.fin.acc.balance.sheet.para", "unlink")
                  | ("dy.fin.acc.profit.sheet.report", "unlink")):
                del active[args[0][0]]
                deleted.append(model)
                return True
            case _:
                pytest.fail(f"GL-034 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    class FakePage:
        def goto(self, url, wait_until):
            assert url.startswith("https://odoo.example/ureport/preview?")
            return SimpleNamespace(ok=True)

        def locator(self, selector):
            assert selector == "body"
            return SimpleNamespace(inner_text=lambda timeout: "示例公司 2026-01-31")

    args = (
        SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute),
        lambda role: FakePage(), SimpleNamespace(base_url="https://odoo.example"), evidence.__setitem__,
    )
    if defect is None:
        report_script.test_financial_statements_use_selected_company_and_period(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        with pytest.raises(AssertionError):
            report_script.test_financial_statements_use_selected_company_and_period(*args)
        assert evidence["balance_sheet_uses_selected_company_and_period"] is False
    assert not active and len(deleted) == (1 if defect else 2)


@pytest.mark.parametrize("defect", [None, "source_amount", "wrong_period"])
def test_cash_flow_report_checks_collected_voucher_trace_and_context(defect):
    """模拟现金流明细来源和报表查询，覆盖凭证金额错误及期间错选。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-035")
    evidence, active, deleted = {}, {}, []

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "示例公司"]}]
            case "dy.fin.account.period", "search_read":
                return [{"id": 11, "name": "2026-01", "date_from": "2026-01-01", "date_to": "2026-01-31",
                         "fiscal_year_id": [2, "2026"], "order_sequence": 202601, "sequence": 1}]
            case "dy.fin.account.cash.flow.detail.statement", "search_read":
                return [{"id": 41, "move_line_id": [71, "凭证行"], "company_id": [3, "示例公司"],
                         "period_id": [11, "2026-01"], "cash_flow_statement_entry_id": [51, "经营活动"],
                         "account_id": [20, "1000"], "debit": 10, "credit": 0,
                         "journal_entry_number_id": [91, "记-1"]}]
            case "account.move.line", "read":
                return [{"id": 71, "company_id": [3, "示例公司"], "period_id": [11, "2026-01"],
                         "account_id": [20, "1000"], "debit": 11 if defect == "source_amount" else 10,
                         "credit": 0, "move_id": [91, "记-1"]}]
            case "dy.base.ureport.config", "search_read":
                return [{"id": 40, "code": "cash_flow_standard", "report_type": [31, "现金流量表"],
                         "report_design_type": "ureport"}]
            case "dy.fin.cash.flow.sheet.report", "create":
                active[99] = args[0]
                return 99
            case "dy.fin.cash.flow.sheet.report", "open_report":
                values = active[args[0][0]]
                selected_period = 12 if defect == "wrong_period" else values["period_id"]
                return {"type": "ir.actions.dy.report.url", "target": "new",
                        "url": f"/ureport/preview?p_company_id={values['company_id']}"
                              f"&p_period_id={selected_period}&p_period_name=2026-01"}
            case "dy.fin.cash.flow.sheet.report", "unlink":
                del active[args[0][0]]
                deleted.append(True)
                return True
            case _:
                pytest.fail(f"GL-035 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    class FakePage:
        def goto(self, url, wait_until):
            assert url.startswith("https://odoo.example/ureport/preview?")
            return SimpleNamespace(ok=True)

        def locator(self, selector):
            assert selector == "body"
            return SimpleNamespace(inner_text=lambda timeout: "示例公司 2026-01")

    args = (
        SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute),
        lambda role: FakePage(), SimpleNamespace(base_url="https://odoo.example"), evidence.__setitem__,
    )
    if defect is None:
        report_script.test_cash_flow_details_trace_to_vouchers_and_report_period(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        with pytest.raises(AssertionError):
            report_script.test_cash_flow_details_trace_to_vouchers_and_report_period(*args)
        assertion = ("cash_flow_detail_records_trace_to_vouchers" if defect == "source_amount"
                     else "cash_flow_report_uses_selected_company_and_period")
        assert evidence[assertion] is False
    assert not active and len(deleted) == (0 if defect == "source_amount" else 1)


@pytest.mark.parametrize("defect", [None, "wrong_amount"])
def test_three_column_ledger_export_matches_source_voucher_rows(defect):
    """模拟三栏账 Excel 导出，核对表头范围、凭证明细及临时文件清理。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-036-C")
    evidence, active, deleted = {}, {}, []
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "财务科目明细账"
    sheet["A1"] = "财务科目明细账"
    sheet["A2"] = "医院：示例公司"
    sheet["E2"] = "期间：2026-01-2026-01"
    sheet["A3"] = "科目：1000 现金"
    sheet.append(["期间", None, None, "凭证编号", "摘要", "借方", "贷方"])
    sheet.append(["年", "月", "日", None, None, None, None])
    sheet.append(["2026", "1", "4", "PV001", "收款", "10.00", "1.00" if defect else "0.00"])
    workbook_buffer = BytesIO()
    workbook.save(workbook_buffer)
    file_data = workbook_buffer.getvalue()
    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "示例公司"]}]
            case "dy.fin.account.period", "search_read":
                return [{"id": 11, "name": "2026-01", "date_from": "2026-01-01", "date_to": "2026-01-31",
                         "order_sequence": 202601, "special": False}]
            case "account.move.line", "search_read":
                if options["fields"] == ["account_id"]:
                    return [{"account_id": [20, "1000 现金"]}]
                return [{"id": 71, "date": "2026-01-04", "name": "收款", "debit": 10, "credit": 0}]
            case "account.account", "search_read":
                return [{"id": 20, "code": "1000", "name": "现金", "active_flag": True, "type": "other"}]
            case "books.printed.report", "create":
                return 101
            case "books.printed.report", "open_report":
                return {"type": "ir.actions.act_url", "target": "new",
                        "url": "/web/content?model=books.printed.report&id=202&field=file&download=true"}
            case "books.printed.report", "unlink":
                record_id = args[0][0]
                assert record_id in {101, 202}
                deleted.append(record_id)
                return True
            case _:
                pytest.fail(f"GL-036-C 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    class FakeResponse:
        ok = True

        def body(self):
            return file_data

    class FakePage:
        def get(self, url):
            assert url == "https://odoo.example/web/content?model=books.printed.report&id=202&field=file&download=true"
            return FakeResponse()

        @property
        def request(self):
            return SimpleNamespace(get=self.get)

    args = (
        SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute),
        lambda role: FakePage(), SimpleNamespace(base_url="https://odoo.example"), evidence.__setitem__,
    )
    if defect is None:
        ledger_script.test_three_column_ledger_export_matches_voucher_entries(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        with pytest.raises(AssertionError):
            ledger_script.test_three_column_ledger_export_matches_voucher_entries(*args)
        assert evidence["ledger_export_matches_voucher_entries"] is False
    assert deleted == [202, 101]


@pytest.mark.parametrize("budget_enabled", [False, True])
def test_gl045_uses_project_thresholds_and_verifies_report_pages(monkeypatch, budget_enabled):
    """模拟 GL-045 配置齐全时执行时限及分页检查，并确认临时向导清理。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-045")
    observations, deleted = {}, []
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "财务科目明细账"
    sheet.append(["期间", None, None, "凭证编号", "摘要", "借方", "贷方"])
    sheet.append(["年", "月", "日", None, None, None, None])
    sheet.append(["2026", "1", "1", "PV001", "借方凭证", 11, 0])
    sheet.append(["2026", "1", "2", "PV002", "贷方凭证", 0, 11])
    export_buffer = BytesIO()
    workbook.save(export_buffer)
    export_content = export_buffer.getvalue()
    budget_workbook = Workbook()
    budget_sheet = budget_workbook.active
    budget_sheet.title = "预算科目明细账"
    budget_sheet.append(["期间", None, None, "凭证编号", "摘要", "借方", "贷方", "方向", "余额"])
    budget_sheet.append(["年", "月", "日", None, None, None, None])
    budget_sheet.append(["2026", "1", "3", "BP001", "预算借方", 7, 0, "借", 7])
    budget_sheet.append(["2026", "1", "4", "BP002", "预算贷方", 0, 7, "平", 0])
    budget_export_buffer = BytesIO()
    budget_workbook.save(budget_export_buffer)
    budget_export_content = budget_export_buffer.getvalue()
    for name, value in {
        "DYBOT_GL045_MIN_ROWS": "2",
        "DYBOT_GL045_MAX_SECONDS": "1.0",
        "DYBOT_GL045_PAGE_SIZE": "1",
    }.items():
        monkeypatch.setenv(name, value)

    def execute(model, method, args, options):
        match model, method:
            case "ir.model.data", "search_count":
                if "dy_fin_budget_account_detail_report_action" in str(args):
                    return int(budget_enabled)
                if "budget_books_printed_report_action" in str(args):
                    return int(budget_enabled)
                return 2
            case "ir.module.module", "search_count":
                return int(budget_enabled)
            case "res.users", "read":
                return [{"company_id": [3, "示例公司"], "lang": "zh_CN"}]
            case "dy.fin.account.period", "search":
                return [11]
            case "account.move.line", "read_group":
                return [{"account_id": [20, "1000"], "account_id_count": 2}]
            case "account.move.line", "search":
                if options.get("offset") == 0:
                    return [71]
                if options.get("offset") == 1:
                    return [72]
                return [71, 72]
            case "account.move.line", "search_read":
                return [
                    {"date": "2026-01-01", "name": "借方凭证", "debit": 11, "credit": 0},
                    {"date": "2026-01-02", "name": "贷方凭证", "debit": 0, "credit": 11},
                ]
            case "budget.account.move.line", "read_group":
                return [{"account_id": [30, "B1000"], "account_id_count": 2}]
            case "budget.account.move.line", "search":
                if options.get("offset") == 0:
                    return [81]
                if options.get("offset") == 1:
                    return [82]
                return [81, 82]
            case "budget.account.move.line", "search_read":
                return [
                    {"date": "2026-01-03", "name": "预算借方", "debit": 7, "credit": 0},
                    {"date": "2026-01-04", "name": "预算贷方", "debit": 0, "credit": 7},
                ]
            case "dy.account.gl.detail.report", "create":
                return 101
            case "dy.account.gl.detail.report", "open_report":
                return {"type": "ir.actions.dy.report", "context": {
                    "lines": [{"account_move_id": 71}, {"account_move_id": 72}],
                }}
            case "dy.account.gl.detail.report", "unlink":
                deleted.append(args[0][0])
                return True
            case "dy.fin.account.balance.report", "create":
                return 102
            case "dy.fin.account.balance.report", "open_report":
                return {"type": "ir.actions.dy.report", "context": {
                    "lines": [{"account_id": 20}],
                }}
            case "dy.fin.account.balance.report", "unlink":
                deleted.append(args[0][0])
                return True
            case "books.printed.report", "create":
                return 301
            case "books.printed.report", "open_report":
                return {"type": "ir.actions.act_url", "target": "new",
                        "url": "/web/content?model=books.printed.report&id=302&field=file&download=true"}
            case "books.printed.report", "unlink":
                deleted.append(args[0][0])
                return True
            case "dy.budget.account.detail.and.summary.report", "create":
                return 202
            case "dy.budget.account.detail.and.summary.report", "open_report":
                return {"type": "ir.actions.dy.report", "tag": "dy_budget_account_detail_report", "context": {
                    "lines": [{"account_move_id": 81}, {"account_move_id": 82}],
                }}
            case "dy.budget.account.detail.and.summary.report", "unlink":
                deleted.append(args[0][0])
                return True
            case "dy.fin.budget.account.balance.report", "create":
                return 203
            case "dy.fin.budget.account.balance.report", "open_report":
                return {"type": "ir.actions.dy.report", "context": {
                    "lines": [{"account_id": 30}],
                }}
            case "dy.fin.budget.account.balance.report", "unlink":
                deleted.append(args[0][0])
                return True
            case "budget.books.printed.report", "create":
                return 204
            case "budget.books.printed.report", "open_report":
                return {"type": "ir.actions.act_url", "target": "new",
                        "url": "/web/content?model=budget.books.printed.report&id=305&field=file&download=true"}
            case "budget.books.printed.report", "unlink":
                deleted.append(args[0][0])
                return True
            case _:
                pytest.fail(f"GL-045 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert capability == "dy_fin_acc.general_and_detail_ledger"
            assert probe(execute), reason

    class FakeResponse:
        ok = True

        def __init__(self, content):
            self.content = content

        def body(self):
            return self.content

    class FakeRequest:
        def get(self, url):
            if "model=budget.books.printed.report" in url:
                assert url == "https://odoo.example/web/content?model=budget.books.printed.report&id=305&field=file&download=true"
                return FakeResponse(budget_export_content)
            assert url == "https://odoo.example/web/content?model=books.printed.report&id=302&field=file&download=true"
            return FakeResponse(export_content)

    def open_page(role):
        assert role is None
        return SimpleNamespace(request=FakeRequest())

    ticks = iter((10.0, 10.25, 15.0, 15.25, 18.0, 18.25,
                  20.0, 20.5, 25.0, 25.5, 30.0, 30.5))
    monkeypatch.setattr(ledger_script.time, "perf_counter", lambda: next(ticks))
    ledger_script.test_gl045_ledger_query_performance_and_pagination(
        SimpleNamespace(**case), FeatureGate(), lambda role, *, retry: (7, execute), open_page,
        SimpleNamespace(base_url="https://odoo.example"), observations.__setitem__,
    )

    assert observations == {item["id"]: True for item in case["assertions"]}
    assert deleted == ([101, 102, 302, 301, 202, 203, 305, 204]
                       if budget_enabled else [101, 102, 302, 301])


def test_gl045_skips_before_connecting_when_project_thresholds_are_missing(monkeypatch):
    """未配置项目阈值时应明确跳过，且不建立 Odoo 连接。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == "GL-045")
    for name in ("DYBOT_GL045_MIN_ROWS", "DYBOT_GL045_MAX_SECONDS", "DYBOT_GL045_PAGE_SIZE"):
        monkeypatch.delenv(name, raising=False)

    def unexpected_connection(*args, **kwargs):
        pytest.fail("项目阈值未配置时不应连接 Odoo")

    with pytest.raises(pytest.skip.Exception, match="needs_project_threshold"):
        ledger_script.test_gl045_ledger_query_performance_and_pagination(
            SimpleNamespace(**case), unexpected_connection, unexpected_connection,
            unexpected_connection, unexpected_connection, unexpected_connection,
        )


@pytest.mark.parametrize("case_id,expected_new_interface", [("GL-036-N", True), ("GL-036-O", False)])
@pytest.mark.parametrize("defect", [None, "wrong_amount"])
def test_voucher_print_document_matches_selected_voucher(case_id, expected_new_interface, defect):
    """模拟新版与旧版凭证打印，验证文档字段、来源金额和临时记录清理。"""
    case = next(case for case in get_module("dy_fin_acc")["cases"] if case["id"] == case_id)
    evidence, reports, wizards = {}, set(), set()
    document = Document()
    document.add_paragraph("示例公司")
    document.add_paragraph("PV2026001")
    document.add_paragraph("2026-01-04")
    table = document.add_table(rows=6, cols=11)
    table.cell(0, 0).text = "收款"
    table.cell(0, 3).text = "PV2026001"
    table.cell(1, 0).text = "摘要"
    table.cell(1, 3).text = "科目"
    table.cell(1, 7).text = "借方"
    table.cell(1, 10).text = "贷方"
    table.cell(2, 0).text = "收款"
    table.cell(2, 3).text = "1000 现金"
    table.cell(2, 7).text = "11.00" if defect == "wrong_amount" else "10.00"
    table.cell(3, 0).text = "收款"
    table.cell(3, 3).text = "2000 应收"
    table.cell(3, 10).text = "10.00"
    table.cell(4, 7).text = "10.00"
    table.cell(4, 10).text = "10.00"
    table.cell(5, 0).text = "页码:1/1"
    body = BytesIO()
    document.save(body)
    document_bytes = body.getvalue()
    inner_url = "https://office.example/web/content/dy.fin.report.print/401/file/凭证.docx?download=true&session_id=s"
    preview_url = "/officePreview/kk2Pdf?url=" + quote_plus(base64.b64encode(inner_url.encode()).decode())

    def execute(model, method, args, options):
        match model, method:
            case "dy.base.word.report.config", "search_count":
                return 1
            case "res.users", "read":
                return [{"company_id": [3, "示例公司"]}]
            case "account.move", "search_read":
                return [{"id": 91, "date": "2026-01-04", "new_number": "PV2026001", "number": "M001"}]
            case "account.move.line", "search_read":
                return [
                    {"name": "收款", "account_id": [20, "1000 现金"], "debit": 10, "credit": 0, "line_number": 1},
                    {"name": "收款", "account_id": [21, "2000 应收"], "debit": 0, "credit": 10, "line_number": 2},
                ]
            case "dy.fin.report.print", "search":
                return list(reports)
            case "dy.fin.account.move.new.form.print", "search":
                return list(wizards)
            case "dy.fin.account.move.new.form.print", "create":
                wizards.add(301)
                return 301
            case "dy.fin.account.move.new.form", "print_reports":
                return {"res_model": "dy.fin.account.move.new.form.print",
                        "context": {"enter_type": "financial", "financial_move_id": 91}}
            case "dy.fin.account.move.new.form.print", "print_report":
                reports.add(401)
                return {"type": "ir.actions.act_url", "target": "new", "url": preview_url}
            case "account.move", "detail_print":
                reports.add(401)
                wizards.add(302)
                return {"type": "ir.actions.act_url", "target": "new", "url": preview_url}
            case "dy.fin.report.print", "unlink":
                reports.remove(args[0][0])
                return True
            case "dy.fin.account.move.new.form.print", "unlink":
                wizards.remove(args[0][0])
                return True
            case _:
                pytest.fail(f"{case_id} 模拟用例不应执行：{model}.{method}")

    class FeatureGate:
        def require(self, capability, probe, reason):
            assert probe(execute), reason

    class FakeResponse:
        ok = True

        def body(self):
            return document_bytes

    class FakePage:
        def get(self, url):
            assert url == "https://odoo.example/web/content/dy.fin.report.print/401/file/凭证.docx?download=true&session_id=s"
            return FakeResponse()

        @property
        def request(self):
            return SimpleNamespace(get=self.get)

    def require_interface(actual, *, role):
        assert actual is expected_new_interface

    args = (
        case_id, expected_new_interface, SimpleNamespace(**case), FeatureGate(),
        SimpleNamespace(require=require_interface), lambda role, *, retry: (7, execute),
        lambda role: FakePage(), SimpleNamespace(base_url="https://odoo.example"), evidence.__setitem__,
    )
    if defect is None:
        ledger_script.test_financial_voucher_print_document_matches_source(*args)
        assert evidence == {item["id"]: True for item in case["assertions"]}
    else:
        with pytest.raises(AssertionError):
            ledger_script.test_financial_voucher_print_document_matches_source(*args)
        assert evidence["voucher_print_document_matches_source_amounts"] is False
        assert evidence["voucher_print_document_contains_selected_move"] is True
    assert not reports and not wizards


def test_standard_cases_api_is_read_only_and_module_grouped(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'case-library.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("reader", "test-password")
    store.add_environment("env-a", "Environment A", "https://odoo.example", "db-a", "reader", "PASSWORD")
    store.grant_environment("reader", "env-a")

    with TestClient(create_app(store), base_url="https://testserver") as client:
        assert client.get("/api/test-case-library").status_code == 401
        client.post("/api/session", json={"username": "reader", "password": "test-password"})
        response = client.get("/api/test-case-library")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        data = response.json()
        assert [item["module"] for item in data["modules"]] == [item["module"] for item in list_modules()]
        by_module = {item["module"]: item for item in data["modules"]}
        for module in MODULES:
            assert by_module[module]["cases"] == get_module(module)["cases"]
        assert "sale" not in by_module
        assert client.post("/api/test-case-library").status_code == 405
