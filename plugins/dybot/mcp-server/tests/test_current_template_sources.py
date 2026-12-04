"""原始问卷按当前问题分组解析，不依赖旧逐点列。"""
import importlib.util
import json
from datetime import timedelta
from pathlib import Path
import subprocess
import sys

import pytest
from openpyxl import load_workbook
from dybot.superpowers.engine.source_archive import archive_source

PLUGIN = Path(__file__).parents[2]
SCRIPT = PLUGIN / 'skills/module-research/scripts/research_sources.py'
spec = importlib.util.spec_from_file_location('current_template_sources', SCRIPT)
sources = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sources)


@pytest.mark.parametrize('module,name,total', [
    ('expense', '费用调研清单模板.xlsx', 33),
    ('general-ledger', '总账调研清单模板.xlsx', 42),
])
def test_original_template_answers_grouped_and_blanks_counted(tmp_path, module, name, total):
    path = tmp_path / name
    book = load_workbook(PLUGIN / 'skills/module-research/references' / name)
    main = book.worksheets[0]
    main['J3'] = '甲院本期需要基础应用'
    main['J4'] = '仅一期；移动报销不交付'
    book.save(path)
    result = sources.parse_source(path, module)
    assert len(result['records']) == 2
    row = result['records'][0]
    assert row['question_id'] == main['D3'].value
    assert row['conclusion'] == '甲院本期需要基础应用'
    assert result['records'][1]['conclusion'] == '仅一期；移动报销不交付'
    assert len(row['answer_cells']) == 1
    assert len(row['attachment_branches']) == 1
    assert len(result['unanswered']) == total - 2
    assert result['coverage']['question_groups'] == total
    assert main.title not in result['attachment_sheets']
    page = book.worksheets[1]
    expected = [str(c.value).strip() if c.value is not None else '' for c in page[1]]
    assert result['attachment_sheets'][page.title]['headers'] == expected
    if module == 'general-ledger':
        assert result['placeholder_questions'] == []


def test_excel_duration_material_can_be_archived_by_cli(tmp_path):
    path = tmp_path / '时长材料.xlsx'
    book = load_workbook(PLUGIN / 'skills/module-research/references/总账调研清单模板.xlsx')
    page = book.worksheets[1]
    page['B10'] = timedelta(hours=36)
    page['B10'].number_format = '[hh]:mm:ss'
    book.save(path)
    result = sources.parse_source(path, 'general-ledger')
    assert result['attachment_sheets'][page.title]['rows'][-1][1] == 'P1DT12H0M0S'
    json.dumps(result)
    completed = subprocess.run([sys.executable, str(SCRIPT), str(path), '--module', 'general-ledger',
                                '--workspace', str(tmp_path)], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    output = json.loads(completed.stdout)
    assert (tmp_path / output['files']['candidates']).is_file()


@pytest.mark.parametrize('value,expected', [
    (timedelta(0), 'P0DT0H0M0S'),
    (-timedelta(microseconds=1), '-P0DT0H0M0.000001S'),
])
def test_material_duration_preserves_zero_and_signed_fraction(value, expected):
    assert sources._json_cell(value) == expected


def test_verified_archive_reference_keeps_hash_but_body_stays_redacted(tmp_path):
    digest = 'a' * 10 + '13800138000' + 'b' * 43
    relative = f'.dy_superpowers-parsed/{digest}/runs/20261030T071052435048Z-654f9761'
    target = tmp_path / relative
    target.mkdir(parents=True)
    (target / 'manifest.json').write_text(json.dumps({'source_sha256': digest}))
    source = tmp_path / '材料.txt'
    source.write_text('业务材料')
    result = archive_source(tmp_path, source, 'expense', candidates={
        'records': [{'detail_refs': [{'archive_path': relative, 'source_sha256': digest}],
                     'conclusion': relative + ' 联系人13800138000'}],
        'untrusted': {'archive_path': relative + '/13800138000', 'source_sha256': digest}})
    saved = json.loads((tmp_path / result['path'] / 'candidates.json').read_text())
    assert saved['records'][0]['detail_refs'][0]['archive_path'] == relative
    assert '13800138000' not in saved['records'][0]['conclusion']
    assert '[REDACTED]' in saved['untrusted']['archive_path']


def historical_book(module, template):
    from openpyxl import Workbook
    book = Workbook()
    main = book.active
    main.title = template['title']
    for row in template['layout']['rows']:
        main.append(row)
    for col, value in enumerate(template['layout']['headers'], 1):
        main.cell(template['layout']['header_row'], col, value)
    for merged in template['layout']['merges']:
        main.merge_cells(merged)
    for attachment in template['attachments']:
        page = book.create_sheet(attachment['name'])
        for entry in attachment.get('columns', [{'column': i, 'header': h} for i, h in enumerate(attachment['headers'], 1)]):
            page.cell(1, entry['column'], entry['header'])
    return book


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_registered_history_keeps_original_question_meaning(tmp_path, module):
    from dybot.superpowers.engine.qa_templates import load_template_revision, template_revisions
    for revision in template_revisions(module)[1:]:
        template = load_template_revision(module, revision)
        book = historical_book(module, template)
        question = template['questions'][-1]
        column = template['layout']['headers'].index('答案') + 1
        book.worksheets[0].cell(question['rows'][-1], column, '旧版业务答案')
        path = tmp_path / f'{revision}.xlsx'
        book.save(path)
        result = sources.parse_source(path, module)
        assert result['records'][0]['question_id'] == question['question_id']
        assert result['records'][0]['research_question'] == question['question']
        assert result['records'][0]['conclusion'] == '旧版业务答案'


def test_changed_question_with_reused_id_is_not_interpreted_as_current(tmp_path):
    book = load_workbook(PLUGIN / 'skills/module-research/references/费用调研清单模板.xlsx')
    book.worksheets[0]['E2'] = '同题号但另一业务含义'
    path = tmp_path / '未知模板.xlsx'
    book.save(path)
    with pytest.raises(ValueError, match='模板|表头'):
        sources.parse_xlsx(path, 'expense')


def test_attachment_marker_column_excludes_all_nonbusiness_labels(tmp_path):
    book = load_workbook(PLUGIN / 'skills/module-research/references/费用调研清单模板.xlsx')
    page = book.worksheets[1]
    page.append(['项目说明', '不是业务行'])
    page.append([None, '真实医院'])
    ordinary = book.create_sheet('普通材料')
    ordinary.append(['公司', '说明'])
    ordinary.append(['真实医院', '示例文字也可能是业务内容'])
    path = tmp_path / '附件过滤.xlsx'
    book.save(path)
    result = sources.parse_source(path, 'expense')['attachment_sheets']
    assert result[page.title]['rows'] == [[None, '真实医院'] + [None] * (page.max_column - 2)]
    assert result['普通材料']['rows'] == [['真实医院', '示例文字也可能是业务内容']]


def test_standalone_attachment_finds_registered_header_after_title(tmp_path):
    from openpyxl import Workbook
    from dybot.superpowers.engine.qa_templates import load_template
    attachment = load_template('expense')['attachments'][0]
    book = Workbook()
    page = book.active
    page.title = attachment['name']
    page.append(['公司附件说明'])
    page.append(attachment['headers'])
    page.append(['填写指引', '不是项目数据'])
    page.append([None, '真实医院'])
    path = tmp_path / '独立附件.xlsx'
    book.save(path)
    result = sources.parse_xlsx(path, 'expense')['attachment_sheets'][page.title]
    assert result['headers'] == [header.strip() for header in attachment['headers']]
    assert result['rows'][0][1] == '真实医院'
    assert len(result['rows']) == 1


def test_unknown_navigation_attachment_is_not_silently_empty(tmp_path):
    from openpyxl import Workbook
    book = Workbook()
    page = book.active
    page.title = '人员附件'
    page.append(['返回调研清单'])
    page.append(['员工编号', '员工姓名'])
    page.append(['E1', '张三'])
    path = tmp_path / '未知附件.xlsx'
    book.save(path)
    with pytest.raises(ValueError, match='附件.*表头'):
        sources.parse_xlsx(path, 'expense')
    result = sources.parse_source(path, 'expense')
    assert result['issues']
