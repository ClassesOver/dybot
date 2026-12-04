"""用最新原始模板的说明和物理列验证完成规则，不以生产判定生成期望。"""
from pathlib import Path

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine.qa_completion import evaluate
from dybot.superpowers.engine.qa_templates import load_template


REFERENCES = Path(__file__).resolve().parents[2] / 'skills/module-research/references'
SOURCES = {'expense': ('费用调研清单模板.xlsx', 1),
           'general-ledger': ('总账调研清单模板.xlsx', 1)}
# 问题键、规则及期望均逐项核对原始 H 列，未调用规则引擎推导。
CASES = [
    ('expense', 'DY-EXP-01-1', '', '不需要', False, True),
    ('general-ledger', 'GL-1-001-1', '', '不需要', False, True),
    ('expense', 'DY-EXP-03-1', '必填', '已明确各角色菜单及人员', True, False),
    ('general-ledger', 'GL-1-003-1', '必填', '总账使用人员已明确', True, False),
    ('expense', 'DY-EXP-17-1', '非必填', '不需要本期代办授权', False, True),
    ('general-ledger', 'GL-2-005-1', '非必填', '仅采用一套科目结构', False, True),
    ('expense', 'DY-EXP-07-1', '需要时必填', '不需要', False, True),
    ('expense', 'DY-EXP-07-1', '需要时必填', '需要', True, False),
    ('expense', 'DY-EXP-07-1', '需要时必填', '尚需讨论', None, False),
    ('general-ledger', 'GL-2-008-1', '需要时必填', '不需要', False, True),
    ('general-ledger', 'GL-2-008-1', '需要时必填', '需要', True, False),
    ('general-ledger', 'GL-6-016-2', '单独设置时必填', '沿用财务', False, True),
    ('general-ledger', 'GL-6-016-2', '单独设置时必填', '预算不适用', False, True),
    ('general-ledger', 'GL-6-016-2', '单独设置时必填', '单独设置', True, False),
    ('general-ledger', 'GL-6-016-2', '单独设置时必填', '需要讨论预算设置', None, False),
    ('expense', 'DY-EXP-02-1', '多公司情况下必填', '单公司', False, True),
    ('expense', 'DY-EXP-02-1', '多公司情况下必填', '多公司', True, False),
    ('general-ledger', 'GL-1-002-1', '多公司下必填', '单公司', False, True),
    ('general-ledger', 'GL-1-002-1', '多公司下必填', '多公司', True, False),
]


def answer(qid, text='本期配置与适用范围已经确认', **extra):
    return {'question_id': qid, 'answer': text, 'research_complete': True, **extra}


def question(template, qid):
    return next(item for item in template['questions'] if item['question_id'] == qid)


def page(template, qid, **extra):
    name = question(template, qid)['attachment_names'][0]
    attachment = next(item for item in template['attachments'] if item['name'] == name)
    return dict(question_ids=[qid], sheet=name, template_sheet=name,
                headers=attachment['headers'], rows=[[None] + ['本期正式配置'] * (len(attachment['headers']) - 1)], **extra)


@pytest.mark.parametrize('module,qid,requirement,text,required,complete', CASES)
def test_source_instruction_decision_matrix(module, qid, requirement, text, required, complete):
    template = load_template(module)
    book = load_workbook(REFERENCES / SOURCES[module][0], read_only=True)
    try:
        row = question(template, qid)['row']
        assert (book.worksheets[0].cell(row, 8).value or '') == requirement
        if qid == 'GL-6-016-2' and text in ('沿用财务', '预算不适用'):
            assert text in book.worksheets[0].cell(row, 6).value
    finally:
        book.close()
    result = evaluate(template, [answer(qid, text)])[0]
    assert result['attachment_required'] is required
    assert result['complete'] is complete


@pytest.mark.parametrize('module', SOURCES)
def test_all_current_template_attachment_columns_are_accepted_when_populated(module):
    template = load_template(module)
    book = load_workbook(REFERENCES / SOURCES[module][0], read_only=True)
    try:
        for attachment in template['attachments']:
            actual = [cell.value for cell in book[attachment['name']][SOURCES[module][1]]
                      if cell.value is not None]
            assert attachment['headers'] == actual
        for q in template['questions']:
            if not q['attachment_names'] or q['attachment_policy'] == 'multiple_companies':
                continue
            text = {'when_needed': '需要', 'separate_setup': '单独设置'}.get(
                q['attachment_policy'], '本期配置与适用范围已经确认')
            result = evaluate(template, [answer(q['question_id'], text)],
                              [page(template, q['question_id'])])[0]
            assert result['complete'], (q['question_id'], result['gaps'])
    finally:
        book.close()


@pytest.mark.parametrize('value', [0, False, '0'])
def test_real_duplicate_required_columns_keep_zero_and_false(value):
    template = load_template('general-ledger')
    qid = 'GL-10-031-1'
    upload = page(template, qid)
    assert upload['headers'][3] == upload['headers'][5] == '核算类型 *'
    upload['rows'][0][3] = value
    upload['rows'][0][5] = value
    assert evaluate(template, [answer(qid, '需要')], [upload])[0]['complete']
    upload['rows'][0][5] = None
    result = evaluate(template, [answer(qid, '需要')], [upload])[0]
    assert not result['complete']
    assert any('第6列' in gap for gap in result['gaps'])


@pytest.mark.parametrize('value', ['待填写', '待提供：稍后补充', '待确认（上线后）'])
def test_real_required_column_rejects_placeholder(value):
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    index = next(i for i, header in enumerate(upload['headers']) if '*' in header)
    upload['rows'][0][index] = value
    assert not evaluate(template, [answer(qid)], [upload])[0]['complete']


@pytest.mark.parametrize('module,qid', [('expense', 'DY-EXP-03-1'),
                                       ('general-ledger', 'GL-1-003-1')])
def test_material_completion_recomputes_previous_generated_snapshot(module, qid):
    template = load_template(module)
    upload = page(template, qid)
    value = answer(qid, completion=evaluate(template, [answer(qid)])[0])
    assert not evaluate(template, [value])[0]['complete']
    result = evaluate(template, [value], [upload])[0]
    assert result['complete'], result['gaps']


def test_condition_completion_recomputes_previous_unknown_snapshot():
    template = load_template('expense')
    previous = evaluate(template, [answer('DY-EXP-07-1', '需要再讨论')])[0]
    value = answer('DY-EXP-07-1', '不需要', completion=previous)
    assert evaluate(template, [value])[0]['complete']
    value['answer'] = '需要再讨论'
    assert not evaluate(template, [value])[0]['complete']


def test_material_upload_preserves_semantic_pending_conflicts_and_partial_assessment():
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    for extra in [dict(pending=['角色审批权限范围待核对']),
                  dict(completion_review={'conflicts': ['角色与人员存在争议']}),
                  dict(research_complete=False)]:
        assert not evaluate(template, [answer(qid, **extra)], [upload])[0]['complete']


@pytest.mark.parametrize('module,qid', [('expense', 'DY-EXP-02-1'),
                                       ('general-ledger', 'GL-1-002-1')])
def test_campuses_do_not_create_multiple_company_requirement(module, qid):
    template = load_template(module)
    text = '甲公司为单公司，包括东院区和西院区'
    value = answer(qid, text, completion_review={'companies': ['甲公司'], 'company_basis': text})
    result = evaluate(template, [value])[0]
    assert result['complete'] and result['attachment_required'] is False
    value.pop('completion_review')
    value['answer'] = '两个院区上线'
    result = evaluate(template, [value])[0]
    assert not result['complete'] and result['attachment_required'] is None


def test_non_example_data_count_excludes_headers_and_placeholders_without_hiding_gaps():
    from dybot.superpowers.engine import qa_completion
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    attachment = next(item for item in template['attachments'] if item['name'] == upload['template_sheet'])
    source = load_workbook(REFERENCES / SOURCES['expense'][0], read_only=True)
    try:
        example = list(next(source[attachment['name']].iter_rows(min_row=3, max_row=3, values_only=True)))
    finally:
        source.close()
    width = len(upload['headers'])
    actual = [None, False] + ['本期正式数据'] * (width - 2)
    placeholders = [None] + ['待填写'] * (width - 1)
    upload['rows'] = [example, ['示例'] + ['示例内容'] * (width - 1),
                      upload['headers'], [None] * width, placeholders, actual]
    assert qa_completion.data_rows(upload, attachment) == [placeholders, actual]
    result = evaluate(template, [answer(qid)], [upload])[0]
    assert not result['complete']
    assert not any('模板示例' in gap for gap in result['gaps'])
    assert any('缺少' in gap for gap in result['gaps'])


def test_repeated_header_row_is_not_a_supplied_business_list():
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    upload['rows'] = [upload['headers']]
    result = evaluate(template, [answer(qid)], [upload])[0]
    assert not result['complete']


def test_resolved_company_material_gap_does_not_obscure_explicit_single_company_evidence():
    template = load_template('expense')
    text = '甲公司为单公司，包含东院区和西院区'
    previous = evaluate(template, [answer('DY-EXP-02-1', '多公司')])[0]
    value = answer('DY-EXP-02-1', text, completion=previous,
                   completion_review={'companies': ['甲公司'], 'company_basis': text})
    assert evaluate(template, [value])[0]['complete']


def test_optional_list_without_starred_columns_rejects_all_placeholder_data():
    template = load_template('general-ledger')
    qid = 'GL-12-035-1'
    upload = page(template, qid)
    assert not any('*' in header for header in upload['headers'])
    upload['rows'] = [[None] + ['待填写'] * (len(upload['headers']) - 1)]
    result = evaluate(template, [answer(qid)], [upload])[0]
    assert not result['complete']


def test_material_repair_uses_same_result_for_preview_publication_workbook_and_inspection(tmp_path):
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_basis, qa_imports, qa_store

    module, qid = 'expense', 'DY-EXP-03-1'
    template = load_template(module)
    values = [{**answer(qid), 'expected_revision': None}]
    first = qa_store.commit_qa(tmp_path, module, scope='当前项目', template_revision=template['revision'],
                              answers=values, batch_id='先保存部分答案', confirmed=True)
    assert first['records'][0]['answer_complete'] is True
    assert first['records'][0]['research_complete'] is False
    upload = page(template, qid)
    book = Workbook()
    sheet = book.active
    sheet.title = upload['sheet']
    sheet.append(upload['headers'])
    sheet.append(upload['rows'][0])
    path = tmp_path / '角色清单.xlsx'
    book.save(path)
    book.close()
    imported = qa_imports.import_upload(tmp_path, path, module=module, mode='attachment_only')
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'], question_ids=[qid], action='replace')]
    values = [{**answer(qid), 'expected_revision': first['records'][0]['revision']}]
    preview = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings,
        scope='当前项目', scope_id=first['scope_id'], answers=values)
    assert preview['completion'][0]['complete'] is True
    assert qa_store.read_qa(tmp_path, module)['answered'] == 0
    saved = qa_store.commit_qa(tmp_path, module, scope='当前项目', scope_id=first['scope_id'],
        template_revision=template['revision'], answers=values, batch_id='补充材料', confirmed=True,
        import_id=imported['import_id'], attachment_bindings=bindings,
        confirmation_digest=preview['confirmation_digest'])
    state = qa_store.read_qa(tmp_path, module)
    assert state['records'][0]['completion'] == preview['completion'][0] == saved['records'][0]['completion']
    assert state['answered'] == 1
    assert qa_basis.confirmed_answer(tmp_path, module, saved['scope_id'], qid)['readiness'] == qa_basis.READY
    book = load_workbook(saved['path'], read_only=True)
    try:
        assert book.worksheets[0].cell(question(template, qid)['row'], 9).value == '已完成'
    finally:
        book.close()


def test_import_initial_assessment_requires_explicit_answer_review(tmp_path):
    from dybot.superpowers.engine import qa_imports, qa_store

    template = load_template('expense')
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(exported['path'])
    book.worksheets[0].cell(question(template, 'DY-EXP-01-1')['row'], 10, '不需要')
    upload = tmp_path / '已填写答卷.xlsx'
    book.save(upload)
    book.close()
    imported = qa_imports.import_upload(tmp_path, upload, module='expense')
    value = imported['answers'][0]
    assert value['research_complete'] is False
    assert not evaluate(template, [value])[0]['complete']
    reviewed = {**value, 'research_complete': True, 'completion_basis': '按填写指引已明确不需要移动报销'}
    assert evaluate(template, [reviewed])[0]['complete']


def test_column_repair_recomputes_its_previous_generated_gap():
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    index = next(i for i, header in enumerate(upload['headers']) if '*' in header)
    upload['rows'][0][index] = None
    previous = evaluate(template, [answer(qid)], [upload])[0]
    value = answer(qid, completion=previous)
    assert not evaluate(template, [value], [upload])[0]['complete']
    upload['rows'][0][index] = '本期已核对值'
    assert evaluate(template, [value], [upload])[0]['complete']


def test_company_evidence_recomputes_previous_unknown_scope_gap():
    template = load_template('expense')
    previous = evaluate(template, [answer('DY-EXP-02-1', '两个院区上线')])[0]
    value = answer('DY-EXP-02-1', '单公司', completion=previous)
    assert evaluate(template, [value])[0]['complete']
    value['answer'] = '两个院区上线'
    assert not evaluate(template, [value])[0]['complete']


def test_real_shared_list_only_satisfies_explicitly_bound_questions():
    template = load_template('expense')
    ids = ['DY-EXP-06-1', 'DY-EXP-06-2']
    upload = page(template, ids[0])
    upload['question_ids'] = ids
    values = [answer(qid) for qid in ids]
    assert all(item['complete'] for item in evaluate(template, values, [upload]))
    upload['question_ids'] = ids[:1]
    results = evaluate(template, values, [upload])
    assert results[0]['complete'] and not results[1]['complete']


def test_real_company_list_can_be_covered_by_multiple_bound_pages():
    template = load_template('expense')
    qid = 'DY-EXP-02-1'
    text = '甲公司和乙公司两家公司上线'
    value = answer(qid, text, completion_review={'companies': ['甲公司', '乙公司'], 'company_basis': text})
    pages = []
    for company in ['甲公司', '乙公司']:
        upload = page(template, qid)
        upload['rows'] = [[None if header == '返回调研清单' else
                           company if '公司' in header or '医院' in header else '本期配置'
                           for header in upload['headers']]]
        pages.append(upload)
    assert not evaluate(template, [value], pages[:1])[0]['complete']
    assert evaluate(template, [value], pages)[0]['complete']
    value['completion_review']['conflicts'] = ['上线公司范围仍有争议']
    assert not evaluate(template, [value], pages)[0]['complete']


@pytest.mark.parametrize('qid,text,pending', [
    ('DY-EXP-02-1', '单公司', '上线公司范围待确认'),
    ('DY-EXP-07-1', '不需要', '是否需要相关配置尚未确认'),
    ('DY-EXP-03-1', '本期配置与适用范围已经确认', '03_角色：相关材料待提供'),
])
def test_business_pending_is_not_erased_by_matching_generated_message(qid, text, pending):
    template = load_template('expense')
    values = [answer(qid, text, pending=[pending])]
    pages = [page(template, qid)] if qid == 'DY-EXP-03-1' else []
    result = evaluate(template, values, pages)[0]
    assert not result['complete']
    assert pending in result['gaps']


@pytest.mark.parametrize('defect', ['header', 'example', 'empty'])
def test_old_machine_snapshot_is_recomputed_for_every_material_defect(defect):
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    if defect == 'header':
        upload['rows'] = [upload['headers']]
    elif defect == 'example':
        upload['rows'] = [['示例'] + ['示例内容'] * (len(upload['headers']) - 1)]
    else:
        upload['rows'] = []
    previous = evaluate(template, [answer(qid)], [upload])[0]
    assert not previous['complete']
    repaired = page(template, qid)
    current = evaluate(template, [answer(qid, completion=previous)], [repaired])[0]
    assert current['complete']
    assert current['gaps'] == []


def test_business_pending_needs_explicit_review_before_being_cleared():
    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    value = answer(qid, pending=['03_角色：相关材料待提供'])
    previous = evaluate(template, [value])[0]
    # 即使旧 completion 也出现相同文案，不能把用户待补推断为机器来源。
    value['completion'] = previous
    assert not evaluate(template, [value], [page(template, qid)])[0]['complete']
    value['pending'] = []
    assert evaluate(template, [value], [page(template, qid)])[0]['complete']


@pytest.mark.parametrize('tail_width', [0, 3, 8])
def test_original_example_remains_example_after_trailing_empty_columns_change(tail_width):
    from dybot.superpowers.engine import qa_completion

    template = load_template('expense')
    qid = 'DY-EXP-03-1'
    upload = page(template, qid)
    attachment = next(item for item in template['attachments'] if item['name'] == upload['template_sheet'])
    book = load_workbook(REFERENCES / SOURCES['expense'][0], read_only=True)
    try:
        row = list(next(book[attachment['name']].iter_rows(min_row=3, max_row=3, values_only=True)))
    finally:
        book.close()
    while row and row[-1] is None:
        row.pop()
    upload['rows'] = [row + [None] * tail_width]
    assert qa_completion.data_rows(upload, attachment) == []
    assert not evaluate(template, [answer(qid)], [upload])[0]['complete']
