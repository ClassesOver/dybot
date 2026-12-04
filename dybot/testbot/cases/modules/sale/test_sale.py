"""Runnable Testbot E2E checks for the Odoo Sales add-on."""

import pytest


@pytest.mark.case("SALE-001")
def test_salesperson_can_read_own_quotations(e2e_case, odoo_rpc, record_assertion):
    assert e2e_case.module == "sale"
    assert e2e_case.role == "salesperson"

    uid, execute = odoo_rpc(e2e_case.role)
    count = execute("sale.order", "search_count", [[("user_id", "=", uid)]], {})

    accessible = isinstance(count, int) and count >= 0
    assert accessible
    record_assertion("quotation_list_accessible", accessible)
