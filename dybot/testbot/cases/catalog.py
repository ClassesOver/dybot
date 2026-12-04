"""Catalog metadata and specifications for standard Odoo business cases."""

from copy import deepcopy
from pathlib import Path

from dybot.testbot.cases.modules.sale.cases import CASES as SALE_CASES

ROOT = Path(__file__).parent

MODULES = {
    "sale": {
        "name": "Sales",
        "description": "Salesperson access to sales quotations.",
        "cases": SALE_CASES,
        "script": ROOT / "modules" / "sale" / "test_sale.py",
        "script_path": "standard/sale/test_sale.py",
    },
}


def list_modules():
    return [
        {
            "module": module,
            "name": details["name"],
            "description": details["description"],
            "case_count": len(details["cases"]),
        }
        for module, details in sorted(MODULES.items())
    ]


def get_module(module):
    details = MODULES.get(module)
    if details is None:
        return None
    return {
        "module": module,
        "name": details["name"],
        "description": details["description"],
        "cases": deepcopy(details["cases"]),
    }
