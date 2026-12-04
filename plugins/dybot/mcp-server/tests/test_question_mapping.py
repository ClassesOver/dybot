"""题号不代表业务身份；仅规范化业务定义唯一相等才允许迁移。"""
from copy import deepcopy

from dybot.superpowers.engine import qa_templates


def templates():
    old = dict(module='expense', attachments=[dict(name='03_员工', headers=['员工姓名*'])], questions=[
        dict(question_id='DY-EXP-03', question='员工 信息', extraction_guide='填写 姓名',
             config_item='员工', config_path='人事 > 员工', attachment_names=['03_员工'],
             attachment_policy='required', attachment_requirement='必须填写', attachment_instruction='填写 03_员工'),
        dict(question_id='DY-EXP-04', question='角色', extraction_guide='填写角色',
             attachment_names=[], attachment_policy='reuse', reuse_question_id='DY-EXP-03')])
    new = deepcopy(old)
    new['attachments'][0]['name'] = '04_员工'
    new['questions'][0].update(question_id='DY-EXP-04', row=99, question='员工\n信息',
        attachment_names=['04_员工'], attachment_instruction='填写 04_员工')
    new['questions'][1].update(question_id='DY-EXP-03', reuse_question_id='DY-EXP-04')
    return old, new


def test_swapped_numbers_and_renamed_pages_use_business_identity():
    old, new = templates()
    assert qa_templates.question_mapping(old, new) == {'DY-EXP-03': 'DY-EXP-04', 'DY-EXP-04': 'DY-EXP-03'}


def test_changed_required_field_and_reuse_target_cannot_inherit():
    old, new = templates()
    new['attachments'][0]['headers'] = ['员工姓名']
    assert qa_templates.question_mapping(old, new) == {}


def test_ambiguous_or_merged_questions_cannot_inherit():
    old, new = templates()
    duplicate = deepcopy(old['questions'][0])
    duplicate['question_id'] = 'DY-EXP-05'
    old['questions'].append(duplicate)
    assert 'DY-EXP-03' not in qa_templates.question_mapping(old, new)
    assert 'DY-EXP-05' not in qa_templates.question_mapping(old, new)
    assert 'DY-EXP-04' not in qa_templates.question_mapping(old, new)


def test_only_whitespace_is_normalized():
    old, new = templates()
    new['questions'][0]['question'] = '员工资料'
    assert qa_templates.question_mapping(old, new) == {}


def test_revision_lock_uses_source_and_target_ids_and_rejects_reused_number():
    from dybot.superpowers.engine.qa_imports import _migrated_revisions
    records = [dict(question_id='DY-EXP-04', revision='new', migration=dict(
        source_revision='old', source_question_id='DY-EXP-03', target_question_id='DY-EXP-04'))]
    assert _migrated_revisions(records, {'DY-EXP-03': 'old'}, {'DY-EXP-03': 'DY-EXP-04'}) == ({'DY-EXP-04': 'new'}, [])
    records[0]['migration']['source_question_id'] = 'DY-EXP-05'
    assert _migrated_revisions(records, {'DY-EXP-03': 'old'}, {'DY-EXP-03': 'DY-EXP-04'})[1] == ['DY-EXP-04']


def test_registered_old_workbook_import_and_parser_follow_swapped_ids(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    from dybot.superpowers.engine import qa_imports, qa_store, qa_workbook
    from migration_helpers import historical_workbook
    current = qa_templates.load_template('expense')
    old = deepcopy(current)
    old['revision'] = 'f' * 64
    target_id, source_id = [q['question_id'] for q in old['questions'][:2]]
    old['questions'][0]['question_id'], old['questions'][1]['question_id'] = source_id, target_id
    with monkeypatch.context() as patch:
        patch.setattr(qa_store, 'load_template', lambda _: deepcopy(old))
        patch.setattr(qa_templates, 'load_template', lambda _: deepcopy(old))
        patch.setattr(qa_workbook, '_source_workbook', lambda _: historical_workbook(old))
        exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(exported['path'])
    book.worksheets[0].cell(old['questions'][0]['row'], qa_workbook.answer_column(old), '旧题真实答案')
    book.save(exported['path'])
    book.close()
    for module in (qa_templates, qa_imports):
        monkeypatch.setattr(module, 'load_template_revision', lambda module, revision: deepcopy(old))
    imported = qa_imports.import_upload(tmp_path, exported['path'], module='expense')
    parsed = qa_store.parse_qa_workbook(tmp_path, exported['path'])
    for result in (imported, parsed):
        assert result['answers'] == [dict(question_id=target_id, answer='旧题真实答案',
                                          research_complete=False, expected_revision=None)]
        assert result['migration']['pending'] == []
        assert result['can_write_confirmed'] is False


def test_unregistered_current_workbook_uses_registered_guide_header(tmp_path):
    from dybot.superpowers.engine import qa_imports, qa_workbook
    current = qa_templates.load_template('expense')
    book = qa_workbook._source_workbook('expense')
    book.worksheets[0].cell(current['questions'][0]['row'], qa_workbook.answer_column(current), '新表未登记回答')
    path = tmp_path / '新表原底稿.xlsx'
    book.save(path)
    book.close()
    imported = qa_imports.import_upload(tmp_path, path, module='expense')
    assert imported['answers'][0]['answer'] == '新表未登记回答'
    assert imported['migration']['source_revision'] == current['revision']
    assert imported['migration']['registration'] == 'unregistered'


def test_unregistered_business_columns_and_attachment_fields_cannot_be_changed(tmp_path):
    import pytest
    from dybot.superpowers.engine import qa_imports, qa_workbook
    from migration_helpers import historical_workbook
    current = qa_templates.load_template('expense')
    historical = qa_templates.load_template_revision('expense',
        '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d')
    for template in (current, historical):
        for field in ('配置路径', '附件必填说明', '附件字段'):
            book = (qa_workbook._source_workbook('expense') if template is current
                    else historical_workbook(template))
            if field == '附件字段':
                page = template['attachments'][0]
                sheet = book[page['name']]
                row, columns = qa_workbook.attachment_columns(sheet, page['headers'])
                sheet.cell(row, columns[1]['column'], '已改变的业务字段*')
            else:
                col = template['layout']['headers'].index(field) + 1
                book.worksheets[0].cell(template['questions'][0]['row'], col, '已改变的业务要求')
            path = tmp_path / (template['revision'][:8] + field + '.xlsx')
            book.save(path)
            book.close()
            with pytest.raises(ValueError, match='未知|歧义'):
                qa_imports.import_upload(tmp_path, path, module='expense')


def test_attachment_display_name_cannot_erase_changed_business_meaning():
    old = dict(module='expense', attachments=[dict(name='员工', headers=['编码', '名称'])], questions=[
        dict(question_id='OLD', question='维护员工', extraction_guide='确认员工', config_item='员工',
             config_path='基础/员工', attachment_names=['员工'], attachment_policy='required',
             attachment_instruction='填写员工')])
    new = deepcopy(old)
    new['attachments'][0]['name'] = '科室'
    new['questions'][0].update(question_id='NEW', question='维护科室', extraction_guide='确认科室',
        config_item='科室', config_path='基础/科室', attachment_names=['科室'], attachment_instruction='填写科室')
    assert qa_templates.question_mapping(old, new) == {}
