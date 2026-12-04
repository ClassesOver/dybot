"""导航列仅标记示例与说明，预览、条数和完成核对采用同一口径。"""
import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_completion, qa_imports, qa_store
from dybot.superpowers.engine.qa_templates import load_template, load_template_revision


REFERENCES = Path(__file__).parents[2] / 'skills/module-research/references'
SOURCES = [('expense', '费用调研清单模板.xlsx', 'DY-EXP-03-1', '003｜角色分工清单'),
           ('general-ledger', '总账调研清单模板.xlsx', 'GL-1-003-1', '002｜员工与用户清单')]


def configuration(rows):
    headers = ['返回调研清单', '适用公司*', '名称*', '数量*']
    attachment = {'name': '配置清单', 'headers': headers}
    template = {'module': 'expense', 'questions': [
        {'question_id': 'DY-EXP-02-1', 'config_item': '公司与会计准则', 'check_order': 'DY-EXP-02',
         'attachment_policy': 'none', 'attachment_names': []},
        {'question_id': '目标题', 'attachment_policy': 'required', 'attachment_names': ['配置清单']}],
        'attachments': [attachment]}
    records = [dict(question_id='DY-EXP-02-1', answer='本期甲公司上线', research_complete=True,
                    completion_review={'companies': ['甲公司'], 'company_basis': '本期甲公司上线'}),
               dict(question_id='目标题', answer='配置已确认', research_complete=True)]
    page = dict(sheet='配置清单', headers=headers, rows=rows, question_ids=['目标题'])
    return template, records, page, attachment


@pytest.mark.parametrize('marker', ['示例', '填报说明', '任意备注', 0, False])
def test_marked_rows_do_not_block_complete_real_data(marker):
    real = [None, '甲公司', '正式配置', 0]
    template, records, page, attachment = configuration([
        [marker, '乙公司', '待填写', None], real])
    assert qa_completion.data_rows(page, attachment) == [real]
    result = qa_completion.evaluate(template, records, [page])[-1]
    assert result['complete'], result['gaps']


@pytest.mark.parametrize('rows', [[], [['示例', '甲公司', '参考配置', 1]],
                                  [['填写说明', None, None, None]], [[None, None, None, None]]])
def test_no_real_rows_still_lack_valid_material(rows):
    template, records, page, attachment = configuration(rows)
    assert qa_completion.data_rows(page, attachment) == []
    result = qa_completion.evaluate(template, records, [page])[-1]
    assert not result['complete'] and result['gaps']


@pytest.mark.parametrize('row,reason', [([None, '甲公司', None, 1], '缺少'),
    ([None, '甲公司', '待填写', 1], '缺少'), ([None, '乙公司', '正式配置', 1], '范围不一致')])
def test_real_rows_keep_existing_completion_checks(row, reason):
    template, records, page, _ = configuration([['示例', None, None, None], row])
    result = qa_completion.evaluate(template, records, [page])[-1]
    assert not result['complete'] and any(reason in gap for gap in result['gaps'])


@pytest.mark.parametrize('updates', [dict(research_complete=False), dict(pending=['业务待核对']),
                                    dict(completion_review={'conflicts': ['业务存在争议']})])
def test_filter_does_not_override_existing_answer_completion_state(updates):
    template, records, page, _ = configuration([['示例', None, None, None], [None, '甲公司', '本期配置', 0]])
    records[-1].update(updates)
    assert qa_completion.evaluate(template, records, [page])[-1]['complete'] is False


@pytest.mark.parametrize('suffix', ['.xlsx', '.csv'])
@pytest.mark.parametrize('marked', [False, True])
def test_import_preview_and_count_filter_only_navigation_column(tmp_path, suffix, marked):
    headers = ['返回调研清单' if marked else '业务编号', '名称*']
    rows = [['说明' if marked else '001', '样本'], [None if marked else '002', '本期配置']]
    source = tmp_path / ('配置清单' + suffix)
    if suffix == '.csv':
        import csv
        with source.open('w', newline='', encoding='utf-8') as stream:
            csv.writer(stream).writerows([headers, *rows])
    else:
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append(row)
        book.save(source)
        book.close()
    result = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    page = result['attachments'][0]
    assert page['row_count'] == (1 if marked else 2)
    assert [row[1] for row in page['preview']] == (['本期配置'] if marked else ['样本', '本期配置'])
    snapshot = qa_imports.load_import(tmp_path, result['import_id'])
    assert snapshot['source_path'].read_bytes() == source.read_bytes()
    assert len(snapshot['normalized']['sheets'][0]['rows']) == 3


def test_cached_import_preview_uses_current_filter_without_rewriting_snapshot(tmp_path):
    source = tmp_path / '旧解析快照.csv'
    source.write_text('返回调研清单,名称*\n填报说明,待填写\n,本期配置\n', encoding='utf-8')
    imported = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    loaded = qa_imports.load_import(tmp_path, imported['import_id'])
    directory = loaded['directory']
    # 模拟升级前已登记的候选快照，其原始文件和规范化数据均正确。
    candidates = json.loads((directory / 'candidates.json').read_text())
    candidates['attachments'][0].update(row_count=2, preview=[['填报说明', '待填写'], [None, '本期配置']])
    (directory / 'candidates.json').write_text(qa_store._json(candidates))
    manifest = loaded['manifest']
    manifest['hashes']['candidates.json'] = qa_store._file_digest(directory / 'candidates.json')
    (directory / 'manifest.json').write_text(qa_store._json(qa_store._envelope(manifest)))
    before = {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}
    replay = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    assert replay['import_id'] == imported['import_id']
    page = replay['attachments'][0]
    assert page['row_count'] == 1 and [row[1] for row in page['preview']] == ['本期配置']
    assert {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()} == before


def test_old_workbook_business_number_column_keeps_original_header(tmp_path):
    from test_qa_history_uploads import historical_source
    old = load_template_revision('expense', '61cb77827a43e7dd7ffbbed71377d70423c16f994f13ee085201610d1b6a102c')
    book = historical_source(old)
    book['03_角色'].append([1, '本期正式角色'])
    source = tmp_path / '旧版序号列答卷.xlsx'
    book.save(source)
    book.close()
    imported = qa_imports.import_upload(tmp_path, source, module='expense')
    page = next(item for item in imported['attachments'] if item['sheet'] == '03_角色')
    assert page['headers'][0] == '序号'
    assert page['row_count'] == 1
    assert page['preview'][0][0:2] == [1, '本期正式角色']


@pytest.mark.parametrize('module,filename,qid,sheet_name', SOURCES)
def test_new_templates_preview_confirmation_and_saved_status_agree(tmp_path, module, filename, qid, sheet_name):
    book = load_workbook(REFERENCES / filename)
    sheet = book[sheet_name]
    assert sheet['A1'].value == '返回调研清单'
    headers = [cell.value for cell in sheet[1]]
    # 保留模板原有示例，追加一条首列为空且必填项完整的真实记录。
    real = [None] + ['本期正式配置' if header else None for header in headers[1:]]
    sheet.append(real)
    source = tmp_path / filename
    book.save(source)
    book.close()
    imported = qa_imports.import_upload(tmp_path, source, module=module)
    page = next(item for item in imported['attachments'] if item['sheet'] == sheet_name)
    assert page['headers'][0] == '返回调研清单'
    assert page['row_count'] == 1
    assert page['preview'] == [real]
    bindings = [dict(attachment_id=page['attachment_id'], question_ids=[qid], action='replace')]
    answers = [dict(question_id=qid, answer='角色职责及人员已确认', research_complete=True, expected_revision=None)]
    card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='当前项目', scope_id=None, answers=answers)
    assert card['completion'][0]['complete'], card['completion'][0]['gaps']
    saved = qa_store.commit_qa(tmp_path, module, scope='当前项目', template_revision=load_template(module)['revision'],
        answers=answers, batch_id='确认真实清单', confirmed=True, import_id=imported['import_id'],
        attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])
    assert saved['records'][0]['research_complete'] is True
    assert qa_store.read_qa(tmp_path, module)['answered'] == 1


@pytest.mark.parametrize('module,filename,qid,sheet_name', SOURCES)
def test_new_template_examples_alone_cannot_complete_question(tmp_path, module, filename, qid, sheet_name):
    imported = qa_imports.import_upload(tmp_path, REFERENCES / filename, module=module)
    page = next(item for item in imported['attachments'] if item['sheet'] == sheet_name)
    assert page['row_count'] == 0 and page['preview'] == []
    bindings = [dict(attachment_id=page['attachment_id'], question_ids=[qid], action='replace')]
    card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='当前项目', scope_id=None, answers=[dict(question_id=qid, answer='角色已确认',
            research_complete=True, expected_revision=None)])
    assert card['completion'][0]['complete'] is False
