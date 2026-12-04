"""模板目录必须独立于项目样例，并完整保留用户指定表的业务内容。"""

import hashlib
import importlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter


ROOT = Path(__file__).resolve().parents[4]
PACKAGE = ROOT / "dybot/superpowers/engine"
REFERENCES = ROOT / "plugins/dybot/skills/module-research/references"
GENERATOR = ROOT / "scripts/generate-research-templates.py"
SOURCES = {
    "expense": ("费用调研清单模板.xlsx", 1, 8, 33, 21),
    "general-ledger": ("总账调研清单模板.xlsx", 1, 8, 42, 35),
}


def catalog(module):
    """缺少接口时以功能断言失败，避免导入错误掩盖 RED 原因。"""
    assert importlib.util.find_spec("dybot.superpowers.engine.qa_templates"), "缺少模板目录接口"
    return importlib.import_module("dybot.superpowers.engine.qa_templates").load_template(module)


def source_book(module):
    path = REFERENCES / SOURCES[module][0]
    if not path.exists():
        pytest.skip("用户源工作簿未随插件发布")
    return load_workbook(path, data_only=False)


def expanded_value(sheet, row, column):
    for merged in sheet.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col <= column <= merged.max_col:
            return sheet.cell(merged.min_row, merged.min_col).value
    return sheet.cell(row, column).value

def point_config(sheet, row, column):
    value = expanded_value(sheet, row, column)
    if value is not None:
        return value
    for previous in range(row - 1, 0, -1):
        value = expanded_value(sheet, previous, column)
        if value is not None:
            return value
    return None


@pytest.mark.parametrize("module", SOURCES)
def test_catalog_has_every_unique_point_and_original_group(module):
    template = catalog(module)
    _, header_row, _, group_count, attachment_count = SOURCES[module]
    assert template["module"] == module
    assert len(template["questions"]) == group_count
    assert len({point["question_id"] for point in template["questions"]}) == group_count
    assert all(point['question_id'] for point in template['questions'])
    assert len({point["check_order"] for point in template["questions"]}) == (22 if module == 'expense' else 35)
    assert len(template["attachments"]) == attachment_count
    assert template["layout"]["header_row"] == header_row
    assert set(template) == {"module", "revision", "title", "questions", "attachments", "layout", "completion_rules_version"}


@pytest.mark.parametrize("module", SOURCES)
def test_every_question_matches_source_text_and_effective_attachment_link(module):
    book = source_book(module)
    sheet = book.worksheets[0]
    template = catalog(module)
    grouped_rows = {}
    for row in range(SOURCES[module][1] + 1, sheet.max_row + 1):
        if sheet.cell(row, 4).value:
            grouped_rows[sheet.cell(row, 4).value] = [row]
    for ordinal, (point, (check, rows)) in enumerate(zip(template['questions'], grouped_rows.items(), strict=True), 1):
        row = rows[0]
        instructions, names = [], []
        for source_row in rows:
            cell = sheet.cell(source_row, 7)
            if cell.value and cell.value not in instructions:
                instructions.append(cell.value)
            link = cell.hyperlink
            target = (link.location or link.target) if link else None
            name = target.lstrip('#').rsplit('!', 1)[0].strip("'") if target else None
            if name in book.sheetnames[1:] and name not in names:
                names.append(name)
        assert point == {
            "question_id": check,
            "check_order": point_config(sheet, row, 1),
            "research_id": check,
            "ordinal": ordinal,
            "row": row,
            "rows": rows,
            "config_item": point_config(sheet, row, 2),
            "config_path": point_config(sheet, row, 3),
            "question": sheet.cell(row, 5).value,
            "extraction_guide": sheet.cell(row, 6).value or "",
            "reference_answer": "",
            "attachment_instruction": '\n'.join(instructions),
            "attachment_names": names,
            "attachment_requirement": sheet.cell(row, 8).value or "",
            "attachment_policy": {"": "none", "必填": "required", "非必填": "optional", "需要时必填": "when_needed",
                                  "多公司情况下必填": "multiple_companies", "多公司下必填": "multiple_companies",
                                  "单独设置时必填": "separate_setup"}[sheet.cell(row, 8).value or ""],
            "reuse_question_id": None,
        }


@pytest.mark.parametrize("module", SOURCES)
def test_attachment_headers_match_all_real_columns_without_sample_rows(module):
    book = source_book(module)
    attachments = catalog(module)["attachments"]
    assert [entry["name"] for entry in attachments] == book.sheetnames[1:]
    for attachment, sheet in zip(attachments, book.worksheets[1:], strict=True):
        headers = [cell.value for cell in sheet[1] if cell.value is not None]
        assert attachment["name"] == sheet.title
        assert attachment["headers"] == headers
        assert attachment["columns"] == [{"column": cell.column, "header": cell.value}
                                            for cell in sheet[1] if cell.value is not None]


@pytest.mark.parametrize("module", SOURCES)
def test_layout_preserves_main_structure_and_excludes_spare_answers(module):
    sheet = source_book(module).worksheets[0]
    layout = catalog(module)["layout"]
    _, header_row, business_columns, _, _ = SOURCES[module]
    columns = 10
    assert layout["headers"] == [sheet.cell(header_row, column).value for column in range(1, columns + 1)]
    assert layout["rows"] == [
        [sheet.cell(row, column).value if column <= business_columns else None for column in range(1, columns + 1)]
        for row in range(1, sheet.max_row + 1)
    ]
    assert set(layout["merges"]) == {str(merged) for merged in sheet.merged_cells.ranges}
    for column in range(1, columns + 1):
        letter = get_column_letter(column)
        dimension = next(
            dimension for dimension in sheet.column_dimensions.values()
            if dimension.min <= column <= dimension.max
        )
        assert layout["widths"][letter] == dimension.width


def test_attachment_branches_are_one_business_question_without_duplicate_answers():
    points = [point for point in catalog("general-ledger")["questions"] if '016｜凭证来源清单' in point['attachment_names']]
    assert len(points) >= 2
    assert len({q['question_id'] for q in points}) == len(points)


def test_attachment_alias_uses_real_sheet_and_does_not_invent_template():
    template = catalog("general-ledger")
    point = next(point for point in template["questions"] if '018｜凭证模板清单' in point['attachment_names'])
    assert point["attachment_instruction"]
    assert point["reference_answer"] == ""
    assert point["attachment_names"] == ["018｜凭证模板清单"]
    assert "预算凭证模板清单" not in {entry["name"] for entry in template["attachments"]}


def test_load_returns_independent_nested_values_and_rejects_unknown_module():
    first = catalog("expense")
    first["questions"][0]["attachment_names"].clear()
    first["attachments"][0]["headers"][0] = "污染"
    first["layout"]["rows"][0][0] = "污染"
    second = catalog("expense")
    assert second["questions"][0]["attachment_names"] == []
    assert second["attachments"][0]["headers"][0] == "返回调研清单"
    assert second["layout"]["rows"][0][0] == "检查编号"
    with pytest.raises(ValueError):
        catalog("unknown")


@pytest.mark.parametrize("module", SOURCES)
def test_revision_is_normalized_content_sha256(module):
    template = catalog(module)
    on_disk = json.loads((PACKAGE / f"data/research_templates/{module}.json").read_text())
    assert on_disk == template
    revision = on_disk.pop("revision")
    canonical = json.dumps(on_disk, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert revision == hashlib.sha256(canonical.encode()).hexdigest()


@pytest.mark.parametrize("module", SOURCES)
def test_question_projection_keeps_every_question_without_answers_or_attachment_schema(module):
    template = catalog(module)
    guide = (REFERENCES / f"{module}-research-question.md").read_text()
    assert re.findall(r"^## (.+)$", guide, re.MULTILINE) == ["模块 QA"]
    assert len(re.findall(r'^### ', guide, re.MULTILINE)) == (22 if module == 'expense' else 35)
    for point in template['questions']:
        assert point['question_id'] in guide
        if point['question'] != '/':
            assert point['question'].replace('\n', '<br>') in guide
        for path in point['config_path'].splitlines():
            assert path.rstrip('；') in guide
    assert '\n/\n' not in guide
    assert not re.findall(r"^####", guide, re.MULTILINE)
    for label in ("提问要素：", "结论参考：", "参考答案：", "附件：", "## 附件字段", "## 附件清单"):
        assert not any(line.startswith(label) for line in guide.splitlines())



def test_generator_reproduces_catalog_projection_and_audit_without_copying_workbooks(tmp_path):
    for module in SOURCES:
        source_book(module)
    assert GENERATOR.exists(), "缺少可重复生成脚本"
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--source-dir", str(REFERENCES), "--output-root", str(tmp_path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    for module in SOURCES:
        for relative in (
            f"dybot/superpowers/engine/data/research_templates/{module}.json",
            f"plugins/dybot/skills/module-research/references/{module}-research-question.md",
        ):
            assert (tmp_path / relative).read_bytes() == (ROOT / relative).read_bytes()
    audit = "docs/research-sources/2026-11-12-research-template-upgrade.md"
    generated_audit = (tmp_path / audit).read_bytes()
    checked_in_audit = (ROOT / audit).read_bytes()
    assert checked_in_audit == generated_audit
    assert not list(tmp_path.rglob("*.xlsx"))


@pytest.mark.parametrize("module", SOURCES)
def test_generator_never_promotes_answer_or_spare_columns_to_questions_or_references(tmp_path, module):
    spec = importlib.util.spec_from_file_location('research_template_generator', GENERATOR)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    book = source_book(module)
    sheet = book.worksheets[0]
    sheet['J3'] = '不得读取的项目答案'
    sheet['I3'] = '不得读取的完成状态'
    path = tmp_path / '回填副本.xlsx'
    book.save(path)
    template, _ = generator.extract_template(module, path)
    assert len(template['questions']) == SOURCES[module][3]
    assert all(q['reference_answer'] == '' for q in template['questions'])
    assert all(all(value is None for value in row[8:]) for row in template['layout']['rows'])
    assert '不得读取' not in json.dumps(template, ensure_ascii=False)
    guide = generator.render_guide(template)
    assert '不得读取' not in guide
    assert '不得读取' not in guide


def test_generator_archives_previous_published_revision_once(tmp_path):
    relative = Path('dybot/superpowers/engine/data')
    previous_path = next((PACKAGE / 'data/research_template_history/expense').glob('*.json'))
    previous_bytes = previous_path.read_bytes()
    previous = json.loads(previous_bytes)
    current = tmp_path / relative / 'research_templates/expense.json'
    current.parent.mkdir(parents=True)
    current.write_bytes(previous_bytes)
    command = [sys.executable, str(GENERATOR), '--source-dir', str(REFERENCES), '--output-root', str(tmp_path)]
    for _ in range(2):
        result = subprocess.run(command, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    history = tmp_path / relative / 'research_template_history/expense'
    assert [path.name for path in history.glob('*.json')] == [previous['revision'] + '.json']
    assert (history / (previous['revision'] + '.json')).read_bytes() == previous_bytes
