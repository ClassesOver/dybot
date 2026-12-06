"""总账标准用例的 Testbot 独立 pytest 脚本。"""

import pytest


@pytest.mark.parametrize(
    "case_id",
    [
        pytest.param("BG-001-N", marks=pytest.mark.case("BG-001-N")),
        pytest.param("BG-001-O", marks=pytest.mark.case("BG-001-O")),
        pytest.param("BG-002-N", marks=pytest.mark.case("BG-002-N")),
        pytest.param("BG-002-O", marks=pytest.mark.case("BG-002-O")),
        pytest.param("BG-003-N", marks=pytest.mark.case("BG-003-N")),
        pytest.param("BG-003-O", marks=pytest.mark.case("BG-003-O")),
        pytest.param("BG-004-N", marks=pytest.mark.case("BG-004-N")),
        pytest.param("BG-004-O", marks=pytest.mark.case("BG-004-O")),
        pytest.param("BG-005-N", marks=pytest.mark.case("BG-005-N")),
        pytest.param("BG-005-O", marks=pytest.mark.case("BG-005-O")),
    ],
)
def test_standard_case_contract(case_id, e2e_case, feature_gate, voucher_interface):
    assert e2e_case.id == case_id
    # 未编写结构化业务断言时直接跳过，避免占用 Odoo 连接。
    if not e2e_case.assertions:
        pytest.skip("needs_expectations: 尚未定义结构化业务断言")
    feature_gate.require(
        "dy_fin_gaap",
        lambda execute: execute(
            "ir.module.module",
            "search_count",
            [[["name", "=", "dy_fin_gaap"], ["state", "=", "installed"]]],
            {},
        ) > 0,
        "dy_fin_gaap is not installed in this database",
    )
    if case_id.endswith("-N"):
        voucher_interface.require(True, role=e2e_case.role)
    elif case_id.endswith("-O"):
        voucher_interface.require(False, role=e2e_case.role)
    pytest.fail("用例已有断言，但对应的业务操作脚本尚未实现")
