"""Normalized case definitions for standard Odoo Sales workflows."""

CASES = [
    {
        "id": "SALE-001",
        "expected_revision": 0,
        "module": "sale",
        "role": "salesperson",
        "preconditions": "The target environment has the Odoo Sales module installed and a salesperson role registered.",
        "steps": "1. Sign in with the salesperson role.\n2. Query quotation records assigned to the current salesperson.",
        "expected": "The salesperson can query quotations assigned to their Odoo user.",
        "assertions": [{"id": "quotation_list_accessible", "expected": True}],
    },
]
