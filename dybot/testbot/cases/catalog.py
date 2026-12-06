"""Catalog metadata and specifications for standard Odoo business cases."""

from copy import deepcopy
from pathlib import Path

from dybot.testbot.cases.modules.dy_fin_acc.cases import CASES as FIN_ACC_CASES
from dybot.testbot.cases.modules.dy_fin_gaap.cases import CASES as FIN_GAAP_CASES
from dybot.testbot.cases.modules.dy_fin_mdm.cases import CASES as FIN_MDM_CASES

ROOT = Path(__file__).parent
SCRIPT_CASE_LIMIT = 10
DEDICATED_SCRIPT_CASE_IDS = {"GL-042", "GL-043-N", "GL-043-O", "GL-044"}
DEDICATED_SCRIPT_CASE_GROUPS = (("GL-046-N", "GL-046-O"),)


def _scripts_for(module, cases):
    grouped_ids = {case_id for group in DEDICATED_SCRIPT_CASE_GROUPS for case_id in group}
    long_cases = [
        case for case in cases
        if case["priority"] == "P2"
        or case["id"] in DEDICATED_SCRIPT_CASE_IDS
        or case["id"] in grouped_ids
        or case["id"].startswith("GL-042-")
    ]
    regular_cases = [case for case in cases if case not in long_cases]
    if module == "dy_fin_acc":
        # GL-002 至 GL-006 在同一独立脚本共用凭证准备和撤回清理；角色矩阵移到第二个脚本。
        matrix_ids = {"GL-001-N", "GL-001-O"}
        matrix_cases = [case for case in regular_cases if case["id"] in matrix_ids]
        regular_cases = [case for case in regular_cases if case["id"] not in matrix_ids]
        regular_cases[SCRIPT_CASE_LIMIT:SCRIPT_CASE_LIMIT] = matrix_cases
    groups = [
        regular_cases[offset:offset + SCRIPT_CASE_LIMIT]
        for offset in range(0, len(regular_cases), SCRIPT_CASE_LIMIT)
    ]
    long_groups = []
    grouped_ids_added = set()
    for case in long_cases:
        group = next((ids for ids in DEDICATED_SCRIPT_CASE_GROUPS if case["id"] in ids), None)
        if group:
            if group not in grouped_ids_added:
                group_cases = [item for item in long_cases if item["id"] in group]
                long_groups.append(group_cases)
                grouped_ids_added.add(group)
        else:
            long_groups.append([case])
    groups.extend(long_groups)

    scripts = []
    for number, group in enumerate(groups, 1):
        group_ids = tuple(case["id"] for case in group)
        if group_ids in DEDICATED_SCRIPT_CASE_GROUPS:
            filename = f"test_{module}_gl_046.py"
        elif len(group) == 1 and group[0] in long_cases:
            case_suffix = group[0]["id"].lower().replace("-", "_")
            filename = f"test_{module}_{case_suffix}.py"
        else:
            filename = f"test_{module}_{number:02d}.py"
        scripts.append({
            "path": f"{module}/{filename}",
            "file": ROOT / "modules" / module / "scripts" / filename,
            "case_ids": tuple(case["id"] for case in group),
        })
    return scripts


MODULES = {
    "dy_fin_acc": {
        "name": "总账凭证与账簿",
        "description": "财务凭证、总账、期末处理和财务报表。",
        "cases": FIN_ACC_CASES,
    },
    "dy_fin_gaap": {
        "name": "预算会计与平行记账",
        "description": "预算凭证、财务与预算联动及预算账簿。",
        "cases": FIN_GAAP_CASES,
    },
    "dy_fin_mdm": {
        "name": "总账主数据与会计期间",
        "description": "会计期间配置及期间状态管理。",
        "cases": FIN_MDM_CASES,
    },
}

for module, details in MODULES.items():
    details["scripts"] = _scripts_for(module, details["cases"])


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
        "cases": deepcopy(details["cases"]),
    }
