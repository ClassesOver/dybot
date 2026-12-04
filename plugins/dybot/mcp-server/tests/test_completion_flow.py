"""新版完成判定在正式发布、上传确认和草稿中的一致性。"""
import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_drafts, qa_imports, qa_store as qa
from dybot.superpowers.engine.qa_templates import load_template


def value(qid, text, revision=None, **extra):
    return dict(question_id=qid, answer=text, research_complete=True, expected_revision=revision, **extra)


def company(text, companies, revision=None):
    return value('DY-EXP-02-1', text, revision, completion_review={
        'companies': companies, 'company_basis': text})


def save(root, answers, batch='确认', **extra):
    return qa.commit_qa(root, 'expense', scope='当前项目', template_revision=load_template('expense')['revision'],
        answers=answers, batch_id=batch, confirmed=True, **extra)


def test_required_material_cannot_be_bypassed_by_complete_flag(tmp_path):
    saved = save(tmp_path, [value('DY-EXP-04-1', '本期不需要角色')])
    record = saved['records'][0]
    assert record['research_complete'] is False
    assert record['completion']['attachment_required'] is True
    assert record['completion']['gaps']
    book = load_workbook(saved['path'])
    question = next(q for q in saved['questions'] if q['question_id'] == record['question_id'])
    assert book.worksheets[0].cell(question['row'], 8).value == '必填'
    assert book.worksheets[0].cell(question['row'], 9).value == '部分完成'
    assert book.worksheets[0].cell(question['row'], 10).value == record['answer']
    book.close()


def test_multi_company_change_rechecks_existing_dependent_answer(tmp_path):
    first = save(tmp_path, [company('本期单公司上线，只有甲公司', ['甲公司'])])
    assert first['records'][0]['research_complete'] is True
    second = save(tmp_path, [company('本期甲公司、乙公司两家公司上线', ['甲公司', '乙公司'],
        first['records'][0]['revision'])], '范围改变')
    assert second['records'][0]['research_complete'] is False
    assert second['records'][0]['completion']['attachment_required'] is True
    assert json.loads(Path(first['path']).with_name('memory.json').read_text())['records'][0]['research_complete'] is True


def test_upload_card_and_publication_share_completion_result(tmp_path):
    qid = 'DY-EXP-03-1'
    template = load_template('expense')
    page = next(p for p in template['attachments'] if p['name'] == '003｜角色分工清单')
    book = Workbook()
    sheet = book.active
    sheet.title = page['name']
    sheet.append(page['headers'])
    sheet.append(['本期已确认' if '*' in str(h) else None for h in page['headers']])
    upload = tmp_path / '角色.xlsx'
    book.save(upload)
    book.close()
    imported = qa_imports.import_upload(tmp_path, upload, module='expense', mode='attachment_only')
    aid = imported['attachments'][0]['attachment_id']
    bindings = [dict(attachment_id=aid, question_ids=[qid], action='replace')]
    answers = [value(qid, '本期角色菜单及人员按上传清单确认')]
    card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='当前项目', scope_id=None, answers=answers)
    assert card['completion'][0]['complete'] is True
    saved = save(tmp_path, answers, import_id=imported['import_id'], attachment_bindings=bindings,
        confirmation_digest=card['confirmation_digest'])
    assert saved['records'][0]['research_complete'] is True
    assert saved['records'][0]['completion'] == card['completion'][0]
    assert qa.read_qa(tmp_path, 'expense')['answered'] == 1


def test_draft_reuses_company_scope_and_invalidates_card_when_scope_changes(tmp_path):
    first = save(tmp_path, [company('本期单公司上线，只有甲公司', ['甲公司'])])
    state = qa_drafts.draft_action(tmp_path, 'expense', action='start')
    state = qa_drafts.draft_action(tmp_path, 'expense', action='choose_method',
        draft_id=state['draft_id'], expected_revision=state['draft_revision'], mode='interactive')
    state = qa_drafts.draft_action(tmp_path, 'expense', action='save',
        draft_id=state['draft_id'], expected_revision=state['draft_revision'], answers=[
            company('本期单公司上线，只有甲公司', ['甲公司'], first['records'][0]['revision'])])
    state = qa_drafts.draft_action(tmp_path, 'expense', action='prepare_confirmation',
        draft_id=state['draft_id'], expected_revision=state['draft_revision'])
    save(tmp_path, [company('本期甲公司、乙公司两家公司上线', ['甲公司', '乙公司'], first['records'][0]['revision'])], '并行变更')
    with pytest.raises(ValueError, match='变化|冲突|确认'):
        qa_drafts.commit_draft(tmp_path, 'expense', draft_id=state['draft_id'],
            draft_revision=state['draft_revision'], confirmation_digest=state['confirmation_digest'],
            question_ids=state['question_ids'], batch_id='过期确认', confirmed=True)
