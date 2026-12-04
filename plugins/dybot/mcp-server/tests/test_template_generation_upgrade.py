"""当前工作簿按名称解析，拒绝不完整业务键。"""
from test_latest_template_rules import generator, REFERENCES
from pathlib import Path
from openpyxl import load_workbook
import pytest

@pytest.mark.parametrize('module,name,questions,groups,attachments', [
    ('expense', '费用调研清单模板.xlsx', 33, 22, 21),
    ('general-ledger', '总账调研清单模板.xlsx', 42, 35, 35),
])
def test_current_template_counts(module, name, questions, groups, attachments):
    template, _ = generator().extract_template(module, REFERENCES / name)
    assert len(template['questions']) == questions
    assert len({p['check_order'] for p in template['questions']}) == groups
    assert len(template['attachments']) == attachments


@pytest.mark.parametrize('module,name', [
    ('expense', '费用调研清单模板.xlsx'),
    ('general-ledger', '总账调研清单模板.xlsx'),
])
def test_runtime_definition_matches_current_workbook(module, name):
    import json

    workbook_template, _ = generator().extract_template(module, REFERENCES / name)
    runtime_path = Path(__file__).parents[1] / 'src/dybot.superpowers.engine/data/research_templates' / f'{module}.json'
    runtime_template = json.loads(runtime_path.read_text(encoding='utf-8'))
    assert runtime_template['revision'] == workbook_template['revision']

@pytest.mark.parametrize('mutation,error', [('missing_check', '检查编号'), ('missing_id', '调研问题编号'), ('duplicate', '重复'), ('headers', '唯一表头')])
def test_invalid_business_structure(tmp_path, mutation, error):
    book = load_workbook(REFERENCES / '费用调研清单模板.xlsx')
    sheet = book.worksheets[0]
    if mutation == 'missing_check':
        sheet['A8'] = None
    elif mutation == 'missing_id':
        sheet['D3'] = None
    elif mutation == 'duplicate':
        sheet['D3'] = sheet['D2'].value
    else:
        sheet.append([cell.value for cell in sheet[1]])
    path = tmp_path / '无效.xlsx'
    book.save(path)
    with pytest.raises(ValueError, match=error):
        generator().extract_template('expense', path)


def test_header_position_and_column_order_are_discovered(tmp_path):
    book = load_workbook(REFERENCES / '费用调研清单模板.xlsx')
    sheet = book.worksheets[0]
    # 只交换无合并列；说明行在主表末尾不构成问题。
    for row in sheet:
        row[4].value, row[5].value = row[5].value, row[4].value
    sheet.append([None, None, None, None, '示例：答案填写说明'])
    sheet.insert_rows(1)
    # openpyxl 不移动合并区，显式调整测试工作簿。
    for merged in list(sheet.merged_cells.ranges):
        merged.shift(row_shift=1)
    for row in sheet:
        for cell in row:
            if cell.hyperlink:
                cell.hyperlink.ref = cell.coordinate
    path = tmp_path / '移动表头.xlsx'
    book.save(path)
    template, _ = generator().extract_template('expense', path)
    assert template['layout']['header_row'] == 2
    assert len(template['questions']) == 33
    assert template['questions'][0]['question'].startswith('是否需要移动报销')


def test_valid_link_target_wins_over_stale_location(tmp_path):
    book = load_workbook(REFERENCES / '总账调研清单模板.xlsx')
    cell = book.worksheets[0]['G7']
    cell.hyperlink.target = "#'003｜角色分工清单'!B1"
    cell.hyperlink.location = "'已删除'!A1"
    path = tmp_path / '附件别名.xlsx'
    book.save(path)
    template, _ = generator().extract_template('general-ledger', path)
    assert next(p for p in template['questions'] if p['question_id'] == 'GL-1-004-1')['attachment_names'] == ['003｜角色分工清单']


def test_question_and_answer_without_business_keys_are_rejected(tmp_path):
    book = load_workbook(REFERENCES / '费用调研清单模板.xlsx')
    book.worksheets[0].append([None, None, None, None, '追加的业务问题', None, None, None, None, '项目回答'])
    path = tmp_path / '缺业务编号.xlsx'
    book.save(path)
    with pytest.raises(ValueError, match='调研问题编号'):
        generator().extract_template('expense', path)
