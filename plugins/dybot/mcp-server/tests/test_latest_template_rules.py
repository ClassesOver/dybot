"""新版模板的完成规则、真实附件列身份和示例指纹。"""
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[4]
REFERENCES = ROOT / 'plugins/dybot/skills/module-research/references'
GENERATOR = ROOT / 'scripts/generate-research-templates.py'
POLICIES = {'': 'none', '必填': 'required', '非必填': 'optional', '需要时必填': 'when_needed',
            '多公司情况下必填': 'multiple_companies', '多公司下必填': 'multiple_companies',
            '单独设置时必填': 'separate_setup'}
SOURCES = [('expense', '费用调研清单模板.xlsx', 1, 33),
           ('general-ledger', '总账调研清单模板.xlsx', 1, 42)]


def generator():
    spec = importlib.util.spec_from_file_location('latest_rule_generator', GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('module,name,header,total', SOURCES)
def test_latest_template_preserves_each_rule_and_column_identity(module, name, header, total):
    template, audit = generator().extract_template(module, REFERENCES / name)
    book = load_workbook(REFERENCES / name)
    main = book.worksheets[0]
    assert len(template['questions']) == total
    assert template['completion_rules_version'] == 1
    assert template['layout']['headers'][7:] == ['附件必填说明', '状态', '答案']
    for point in template['questions']:
        row = point['row']
        rule = main.cell(row, 8).value or ''
        assert point['attachment_requirement'] == rule
        assert point['attachment_policy'] == POLICIES[rule]
        assert template['layout']['rows'][row - 1][7] == (main.cell(row, 8).value)
        assert template['layout']['rows'][row - 1][8:] == [None, None]
    for attachment, sheet in zip(template['attachments'], book.worksheets[1:], strict=True):
        cells = [cell for cell in sheet[header] if cell.value is not None]
        assert attachment['headers'] == [cell.value for cell in cells]
        assert attachment['columns'] == [{'column': cell.column, 'header': cell.value} for cell in cells]
        rows = [[cell.value for cell in row] for row in sheet.iter_rows(min_row=header + 1)]
        expected = [hashlib.sha256(json.dumps(row, ensure_ascii=False, separators=(',', ':'), default=str).encode()).hexdigest()
                    for row in rows if any(value is not None for value in row)]
        assert attachment['example_row_hashes'] == expected
        trimmed = []
        for row in rows:
            if not any(value is not None for value in row):
                continue
            values = list(row)
            while values and values[-1] is None:
                values.pop()
            trimmed.append(hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(',', ':'),
                default=str).encode()).hexdigest())
        assert attachment['example_row_value_hashes'] == trimmed
    assert 'H 附件必填说明' in audit and 'J 答案' in audit
    book.close()


def test_expense_alias_and_ledger_duplicate_header_keep_real_targets():
    ledger, _ = generator().extract_template('general-ledger', REFERENCES / SOURCES[1][1])
    point = next(point for point in ledger['questions'] if point['question_id'] == 'GL-1-004-1')
    assert point['attachment_instruction'] == '003｜总账角色分工清单'
    assert point['attachment_names'] == ['003｜角色分工清单']
    page = next(page for page in ledger['attachments'] if page['name'] == '031｜结转模板清单')
    assert [c['column'] for c in page['columns'] if c['header'] == '核算类型 *'] == [4, 6]


def test_ledger_accepts_updated_multiple_company_attachment_requirement():
    ledger, _ = generator().extract_template('general-ledger', REFERENCES / SOURCES[1][1])
    question = next(point for point in ledger['questions'] if point['question_id'] == 'GL-1-002-1')
    assert question['attachment_policy'] == 'multiple_companies'


@pytest.mark.parametrize('mutation,message', [('rule', '附件必填说明'), ('link', '附件链接'), ('unbound', '附件链接')])
def test_generator_rejects_unknown_or_unbound_requirements(tmp_path, mutation, message):
    book = load_workbook(REFERENCES / SOURCES[0][1])
    main = book.worksheets[0]
    if mutation == 'rule':
        main['H9'] = '自行猜测时填写'
    elif mutation == 'link':
        main['G9'].hyperlink.location = "'不存在的清单'!A1"
    else:
        main['G9'].hyperlink = None
    path = tmp_path / '无效模板.xlsx'
    book.save(path)
    book.close()
    with pytest.raises(ValueError, match=message):
        generator().extract_template('expense', path)


def test_generator_rejects_old_layout_instead_of_guessing_rules(tmp_path):
    book = load_workbook(REFERENCES / SOURCES[0][1])
    book.worksheets[0].delete_cols(8)
    path = tmp_path / '旧版模板.xlsx'
    book.save(path)
    book.close()
    with pytest.raises(ValueError, match='仅支持新版模板'):
        generator().extract_template('expense', path)
