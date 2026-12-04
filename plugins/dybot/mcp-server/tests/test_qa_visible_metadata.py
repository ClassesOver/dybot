"""业务答卷隐藏内部标识，上传快照仍支持准确续答。"""
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_store
from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
from dybot.superpowers.engine.qa_store import commit_qa, export_qa, parse_qa_workbook
from dybot.superpowers.engine.qa_templates import load_template


def uploaded_state(root, module='expense', sheet='003｜角色分工清单'):
    template = load_template(module)
    page = next(page for page in template['attachments'] if page['name'] == sheet)
    questions = [question for question in template['questions'] if sheet in question['attachment_names']]
    book = Workbook()
    book.active.title = sheet
    book.active.append(page['headers'])
    book.active.append(['本次确认值' + str(index) for index in range(len(page['headers']))])
    source = root / '用户清单.xlsx'
    book.save(source)
    book.close()
    imported = import_upload(root, source, module=module, mode='attachment_only')
    answers = [dict(question_id=question['question_id'], answer='本期已确认所填业务范围，其他要素待补',
                    research_complete=False, expected_revision=None) for question in questions]
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[question['question_id'] for question in questions], action='replace')]
    card = prepare_confirmation(root, imported['import_id'], bindings, scope='甲院', scope_id=None, answers=answers)
    state = commit_qa(root, module, scope='甲院', template_revision=template['revision'], answers=answers,
                      batch_id='首次上传', confirmed=True, import_id=imported['import_id'],
                      attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])
    return state, page, questions


def test_export_hides_internal_identifiers_and_keeps_candidate_binding(tmp_path):
    state, page, questions = uploaded_state(tmp_path)
    path = export_qa(tmp_path, 'expense', confirmed=True)['path']
    book = load_workbook(path)
    assert len([sheet for sheet in book if sheet.sheet_state == 'veryHidden']) >= 2
    visible = [cell.value for sheet in book if sheet.sheet_state == 'visible' for row in sheet for cell in row]
    assert visible.count(questions[0]['question_id']) == 1
    assert state['attachment_bindings'][0]['source_sha256'] not in visible
    assert state['attachment_bindings'][0]['attachment_id'] not in visible
    assert '本次确认值1' in visible
    mapping = book['_dy_attachments']
    assert mapping['B2'].value == questions[0]['question_id']
    assert mapping['C2'].value == page['name']
    book[page['name']]['B2'] = '候选角色'
    book.save(path)
    book.close()
    candidate = parse_qa_workbook(tmp_path, path)['attachment_changes'][0]
    assert candidate['question_ids'] == [questions[0]['question_id']]
    assert candidate['value'] == '候选角色'
    book = load_workbook(path)
    book['_dy_attachments']['A2'] = '伪造关联'
    book.save(path)
    book.close()
    with pytest.raises(ValueError):
        parse_qa_workbook(tmp_path, path)


def test_omitted_attachments_preserve_uploaded_snapshot_and_reject_model_details(tmp_path):
    first, page, questions = uploaded_state(tmp_path)
    record = first['records'][0]
    answer = dict(question_id=record['question_id'], answer=record['answer'], research_complete=False,
                  expected_revision=record['revision'])
    preserved = commit_qa(tmp_path, 'expense', scope='甲院', template_revision=first['template_revision'],
                          answers=[answer], batch_id='重新确认答案', confirmed=True)
    assert preserved['answer_version'] == first['answer_version']
    assert preserved['attachment_bindings'] == first['attachment_bindings']
    assert load_workbook(preserved['path'])[page['name']]['B2'].value == '本次确认值1'
    material = tmp_path / '模型材料.txt'
    material.write_text('待用户上传的内容')
    bound = dict(reference=material.name, sha256=qa_store._file_digest(material), requirements=['待确认要求'],
                 details=[dict(sheet=page['name'], rows=[{page['headers'][1]: '模型生成值'}])])
    with pytest.raises(ValueError, match='上传|只读|不支持'):
        commit_qa(tmp_path, 'expense', scope='甲院', template_revision=first['template_revision'],
                  answers=[{**answer, 'attachments': [bound]}], batch_id='拒绝模型明细', confirmed=True)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] == first['answer_version']


def test_shared_business_attachment_page_keeps_all_confirmed_question_owners(tmp_path):
    state, page, questions = uploaded_state(tmp_path, 'general-ledger', '016｜凭证来源清单')
    assert len(questions) == 2
    path = export_qa(tmp_path, 'general-ledger', confirmed=True)['path']
    book = load_workbook(path)
    owners = [row[1] for row in book['_dy_attachments'].iter_rows(min_row=2, values_only=True)
              if row[2] == page['name']]
    assert owners == [question['question_id'] for question in questions]
    book[page['name']]['B2'] = '共享清单修订'
    book.save(path)
    book.close()
    candidate = parse_qa_workbook(tmp_path, path)['attachment_changes'][0]
    assert candidate['question_ids'] == owners
    assert candidate['before'] == '本次确认值1'
    assert candidate['value'] == '共享清单修订'
    assert state['confirmed_count'] == 2


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_answer_export_keeps_original_merge_layout(tmp_path, module):
    exported = export_qa(tmp_path, module, confirmed=True)
    book = load_workbook(exported['path'])
    original_name = '费用调研清单模板.xlsx' if module == 'expense' else '总账调研清单模板.xlsx'
    source = load_workbook(Path(__file__).parents[2] / 'skills/module-research/references' / original_name)
    assert set(map(str, book.worksheets[0].merged_cells.ranges)) == set(map(str, source.worksheets[0].merged_cells.ranges))
    source.close()
    book.close()
