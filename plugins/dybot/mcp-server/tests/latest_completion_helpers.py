"""进度测试专用：通过真实上传快照构造齐全答卷，不跳过完成判定。"""
from pathlib import Path
import uuid

from openpyxl import Workbook

from dybot.superpowers.engine import qa_imports, qa_store
from dybot.superpowers.engine.qa_templates import load_template


def save_complete_answers(root, module='expense', count=1, *, scope='甲院/一期',
                          complete=True, answer='本期按确认清单配置'):
    template = load_template(module)
    state = qa_store.read_qa(root, module)
    existing = next((item for item in state['scopes'] if item['scope'] == scope), None)
    sid = existing['scope_id'] if existing else None
    current = qa_store.read_qa(root, module, sid) if sid else {'records': []}
    revisions = {record['question_id']: record['revision'] for record in current['records']}
    questions = template['questions'][:count]
    company_question = 'DY-EXP-02-1' if module == 'expense' else 'GL-1-002-1'
    answers = []
    for question in questions:
        value = dict(question_id=question['question_id'], answer=answer, research_complete=complete,
                     expected_revision=revisions.get(question['question_id']))
        if question['question_id'] == company_question:
            value.update(answer='甲公司为单公司', completion_review={
                'companies': ['甲公司'], 'company_basis': '甲公司为单公司'})
        elif question['attachment_policy'] in ('when_needed', 'separate_setup'):
            text = '本期需要' if question['attachment_policy'] == 'when_needed' else '本期单独设置'
            value.update(answer=text, completion_review={'condition': True, 'condition_basis': text})
        answers.append(value)
    by_sheet = {}
    for question in questions:
        for name in question['attachment_names']:
            by_sheet.setdefault(name, []).append(question['question_id'])
    if sid is None and state['scopes'] and by_sheet:
        seed = qa_store.commit_qa(root, module, scope=scope, template_revision=template['revision'],
            answers=[answers[0]], batch_id='登记范围-' + uuid.uuid4().hex.translate(str.maketrans('0123456789', 'ghijklmnop')), confirmed=True)
        sid = seed['scope_id']
        answers[0]['expected_revision'] = seed['records'][0]['revision']
    batch = '齐全答卷-' + uuid.uuid4().hex.translate(str.maketrans('0123456789', 'ghijklmnop'))
    args = dict(scope=scope, scope_id=sid, template_revision=template['revision'], answers=answers,
                confirmed=True, batch_id=batch)
    if by_sheet:
        workbook = Workbook()
        workbook.remove(workbook.active)
        pages = {page['name']: page for page in template['attachments']}
        for name in by_sheet:
            sheet = workbook.create_sheet(name)
            sheet.append(pages[name]['headers'])
            sheet.append([None if header == '返回调研清单' else
                          '甲公司' if ('公司' in header or '医院' in header) else '本期正式配置'
                          for header in pages[name]['headers']])
        path = Path(root) / ('齐全清单-' + uuid.uuid4().hex + '.xlsx')
        workbook.save(path)
        workbook.close()
        imported = qa_imports.import_upload(root, path, module=module, scope_id=sid, mode='attachment_only')
        bindings = [dict(attachment_id=item['attachment_id'], question_ids=by_sheet[item['sheet']], action='replace')
                    for item in imported['attachments']]
        card = qa_imports.prepare_confirmation(root, imported['import_id'], bindings,
            scope=scope, scope_id=sid, answers=answers)
        args.update(import_id=imported['import_id'], attachment_bindings=bindings,
                    confirmation_digest=card['confirmation_digest'])
    result = qa_store.commit_qa(root, module, **args)
    assert result['answered'] == (count if complete else 0), result['records']
    return result
