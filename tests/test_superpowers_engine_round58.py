"""Regression tests for Round 58 Superpowers engine guidance bounds and explicit UTF-8 journal reads."""

from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from dybot.superpowers.engine import inspection_prepare


def test_attachment_guidance_handles_extra_columns_beyond_template_instruction_row(tmp_path):
    source_wb = Workbook()
    ws = source_wb.active
    ws.title = "附件清单"
    ws.append(["编码", "名称"])
    ws.append(["填写指引", "必填名称"])

    fake_pages = {
        "附件清单": {
            "header_row": 1,
            "business_kind": "master",
            "question_ids": ["Q1"],
            "columns": [
                {"name": "编码", "column": 1},
                {"name": "名称", "column": 2},
                {"name": "自定义扩展列", "column": 5},
            ],
        }
    }

    with (
        patch("dybot.superpowers.engine.qa_workbook._source_workbook", return_value=source_wb),
        patch("dybot.superpowers.engine.inspection_prepare.load_template", return_value={"module": "dy_fin_acc"}),
        patch("dybot.superpowers.engine.report_appendices._business_pages", return_value=fake_pages),
    ):
        guidance = inspection_prepare._attachment_guidance("dy_fin_acc", {})

    assert len(guidance) == 1
    cols = guidance[0]["columns"]
    assert cols[0]["instructions"] == ["填写指引"]
    assert cols[1]["instructions"] == ["必填名称"]
    assert cols[2]["instructions"] == []


def test_odoo_journal_reads_specify_utf8_encoding():
    root = Path(__file__).resolve().parents[1]
    for rel in (
        "dybot/superpowers/engine/odoo_imports.py",
        "dybot/superpowers/engine/odoo_operations.py",
    ):
        source = (root / rel).read_text(encoding="utf-8")
        assert "journal.read_text(encoding='utf-8')" in source
        assert "journal.read_text()" not in source
