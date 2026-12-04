"""按人工决策表验证完成判定；测试期望不调用生产规则构造。"""
import hashlib
import importlib
import json

import pytest


def template(policy='required'):
    return {'module': 'expense', 'questions': [
        {'question_id': 'DY-EXP-02-1', 'config_item': '公司与会计准则', 'check_order': 'DY-EXP-02',
         'attachment_policy': 'multiple_companies',
         'attachment_names': ['公司清单']},
        {'question_id': '目标题', 'attachment_policy': policy, 'attachment_names': ['配置清单']}],
        'attachments': [
            {'name': '公司清单', 'headers': ['公司名称*'], 'columns': [{'column': 1, 'header': '公司名称*'}]},
            {'name': '配置清单', 'headers': ['适用公司*', '名称*', '数量*'],
             'columns': [{'column': 1, 'header': '适用公司*'}, {'column': 2, 'header': '名称*'},
                         {'column': 3, 'header': '数量*'}]}]}


def record(text='配置已明确', **extra):
    return {'question_id': '目标题', 'answer': text, 'research_complete': True, **extra}


def page(rows=None, **extra):
    return {'question_ids': ['目标题'], 'template_sheet': '配置清单', 'sheet': '配置清单_V001',
            'headers': ['适用公司*', '名称*', '数量*'],
            'rows': [['甲公司', '正式配置', 0]] if rows is None else rows, **extra}


def evaluate(t, records, pages=()):
    return importlib.import_module('dybot.superpowers.engine.qa_completion').evaluate(t, records, pages)


@pytest.mark.parametrize('policy,text,provided,complete,required', [
    ('none', '答案完整', False, True, False),
    ('required', '不需要', False, False, True),
    ('required', '答案完整', True, True, True),
    ('optional', '答案完整', False, True, False),
    ('when_needed', '不需要', False, True, False),
    ('when_needed', '需要', False, False, True),
    ('when_needed', '需要', True, True, True),
    ('when_needed', '需要进一步讨论', True, False, None),
    ('separate_setup', '沿用财务设置', False, True, False),
    ('separate_setup', '单独设置', False, False, True),
])
def test_attachment_decision_table(policy, text, provided, complete, required):
    result = evaluate(template(policy), [record(text)], [page()] if provided else [])[0]
    assert result['complete'] is complete
    assert result['attachment_required'] is required


@pytest.mark.parametrize('value', [0, False, '0'])
def test_zero_and_false_are_valid_required_values(value):
    assert evaluate(template(), [record()], [page([['甲公司', '正式配置', value]])])[0]['complete']


@pytest.mark.parametrize('rows', [[], [['甲公司', '正式配置', None]], [['甲公司', '待填写', 1]]])
def test_submitted_optional_list_with_gaps_is_partial(rows):
    result = evaluate(template('optional'), [record()], [page(rows)])[0]
    assert not result['complete'] and result['gaps']


def test_unrelated_upload_does_not_satisfy_required_list():
    result = evaluate(template(), [record()], [page(headers=['随意字段'], rows=[['无关材料']])])[0]
    assert not result['complete']


@pytest.mark.parametrize('basis,expected', [('本期不启用', True), ('没有出现在答案中的片段', False)])
def test_complex_condition_requires_verifiable_answer_excerpt(basis, expected):
    answer = record('费用政策本期不启用，后续另行评估', completion_review={
        'condition': False, 'condition_basis': basis})
    result = evaluate(template('when_needed'), [answer])[0]
    assert result['complete'] is expected


def company_record(text, companies=None, **extra):
    review = {'companies': companies, 'company_basis': text} if companies is not None else {}
    return {'question_id': 'DY-EXP-02-1', 'answer': text, 'research_complete': True,
            'completion_review': review, **extra}


def test_single_company_with_two_campuses_is_not_multiple_companies():
    company = company_record('甲公司为单公司，包含东院区和西院区', ['甲公司'])
    result = evaluate(template('multiple_companies'), [company, record()])[1]
    assert result['complete'] and result['attachment_required'] is False
    assert result['company_scope'] == ['甲公司']


@pytest.mark.parametrize('rows,complete', [([['甲公司', '配置甲', 1]], False),
    ([['甲公司', '配置甲', 1], ['乙公司', '配置乙', 2]], True)])
def test_multiple_company_list_must_cover_confirmed_scope(rows, complete):
    company = company_record('甲公司和乙公司共两家公司上线', ['甲公司', '乙公司'])
    result = evaluate(template('multiple_companies'), [company, record()], [page(rows)])[1]
    assert result['complete'] is complete
    assert result['attachment_required'] is True


@pytest.mark.parametrize('company', [None, company_record('上线范围待确认'),
    company_record('单公司', pending=['公司范围待核对']),
    company_record('多公司'), company_record('甲公司上线', ['不存在的公司'])])
def test_unknown_or_unverifiable_company_scope_is_partial(company):
    records = ([company] if company else []) + [record()]
    result = evaluate(template('multiple_companies'), records, [page()])[-1]
    assert not result['complete']


def test_company_conflict_cannot_exempt_attachment():
    company = company_record('单公司', completion_review={'conflicts': ['实际有两家公司']})
    result = evaluate(template('multiple_companies'), [company, record()])[1]
    assert result['attachment_required'] is None and not result['complete']


def test_single_company_optional_upload_cannot_name_another_company():
    company = company_record('甲公司为单公司', ['甲公司'])
    result = evaluate(template('optional'), [company, record()],
                      [page([['乙公司', '正式配置', 1]])])[1]
    assert not result['complete']


def test_company_scope_checks_names_without_checking_company_attributes():
    t = template()
    headers = ['公司名称 *', '公司编码 *', '公司性质', '公司类型 *']
    t['attachments'][1].update(headers=headers,
        columns=[{'column': index, 'header': header} for index, header in enumerate(headers, 1)])
    company = company_record('鼎医附属第一医院为单公司', ['鼎医附属第一医院'])
    p = page(headers=headers, rows=[['鼎医附属第一医院', 'DY01', '公立医院', '常规']])
    assert evaluate(t, [company, record()], [p])[1]['complete']
    p['rows'][0][0] = '其他医院'
    assert any('上线范围不一致' in gap for gap in evaluate(t, [company, record()], [p])[1]['gaps'])
    p['rows'][0] = ['鼎医附属第一医院', None, '公立医院', '常规']
    assert any('缺少 公司编码' in gap for gap in evaluate(t, [company, record()], [p])[1]['gaps'])


@pytest.mark.parametrize('header', ['公司 *', '医院名称 *', '适用公司（标准）',
                                  '任职公司/医院 *', '结转医院 *', '所属公司 *'])
def test_company_scope_fields_in_current_and_historical_templates(header):
    t = template()
    t['attachments'][1].update(headers=[header], columns=[{'column': 1, 'header': header}])
    company = company_record('甲公司为单公司', ['甲公司'])
    result = evaluate(t, [company, record()], [page(headers=[header], rows=[['乙公司']])])[1]
    assert any('上线范围不一致' in gap for gap in result['gaps'])


def test_explicit_disabled_answer_conflicts_with_enabled_attachment_field():
    t = template('when_needed')
    t['attachments'][1].update(headers=['启用要求*'],
        columns=[{'column': 1, 'header': '启用要求*'}])
    result = evaluate(t, [record('不需要')],
                      [page(headers=['启用要求*'], rows=[['需要启用']])])[0]
    assert not result['complete']


@pytest.mark.parametrize('navigation', [False, True])
@pytest.mark.parametrize('kind', ['empty', 'blank', 'example', 'header'])
def test_not_needed_template_without_business_rows_is_exempt(navigation, kind):
    t = template('when_needed')
    headers = t['attachments'][1]['headers']
    example = ['甲公司', '示例配置', 10]
    encoded = json.dumps(example, ensure_ascii=False, separators=(',', ':')).encode()
    t['attachments'][1]['example_row_hashes'] = [hashlib.sha256(encoded).hexdigest()]
    if navigation:
        headers = ['返回调研清单', *headers]
        example = ['示例', *example]
    rows = {'empty': [], 'blank': [[None] * len(headers)],
            'example': [example], 'header': [headers]}[kind]
    result = evaluate(t, [company_record('甲公司为单公司', ['甲公司']), record('不需要')],
                      [page(rows, headers=headers)])[1]
    assert result['attachment_required'] is False
    assert result['complete'] and result['gaps'] == []


@pytest.mark.parametrize('text,extra', [
    ('需要', {}), ('尚待讨论', {}),
    ('不需要', {'pending': ['适用范围待确认']}),
    ('不需要', {'completion_review': {'conflicts': ['答案存在冲突']}}),
    ('不需要', {'research_complete': False}),
])
def test_empty_attachment_exemption_does_not_clear_other_gaps(text, extra):
    result = evaluate(template('when_needed'), [record(text, **extra)], [page([])])[0]
    assert not result['complete'] and result['gaps']


@pytest.mark.parametrize('rows', [
    [['甲公司', '实际配置', None]], [['待填写', '待填写', '待填写']],
])
def test_not_needed_real_attachment_still_checks_missing_fields(rows):
    result = evaluate(template('when_needed'), [record('不需要')], [page(rows)])[0]
    assert not result['complete'] and any('缺少' in gap for gap in result['gaps'])


@pytest.mark.parametrize('qid,text', [
    ('GL-11-032-1', '不需要使用通用转账及辅助项组合。'),
    ('GL-11-033-1', '不需要预制通用转账期初参数。'),
    ('GL-11-034-1', '不需要使用通用转账模板生成凭证。'),
])
def test_ledger_not_needed_review_exempts_original_template_examples(qid, text):
    from dybot.superpowers.engine.qa_templates import load_template
    from dybot.superpowers.engine.qa_workbook import _source_workbook, attachment_columns
    t = load_template('general-ledger')
    question = next(q for q in t['questions'] if q['question_id'] == qid)
    attachment = next(a for a in t['attachments'] if a['name'] in question['attachment_names'])
    book = _source_workbook('general-ledger')
    try:
        sheet = book[attachment['name']]
        header, _ = attachment_columns(sheet, attachment['headers'])
        p = dict(question_ids=[qid], template_sheet=sheet.title, headers=attachment['headers'],
                 rows=list(sheet.iter_rows(min_row=header + 1, values_only=True)))
        answer = record(text, question_id=qid, completion_review={
            'condition': False, 'condition_basis': text})
        result = evaluate(t, [answer], [p])[0]
        assert result['attachment_required'] is False
        assert result['complete'] and result['gaps'] == []
    finally:
        book.close()


def test_duplicate_required_headers_are_checked_by_physical_column():
    t = template()
    t['attachments'][1].update(headers=['核算类型 *', '核算类型 *'],
        columns=[{'column': 1, 'header': '核算类型 *'}, {'column': 2, 'header': '核算类型 *'}])
    p = page(headers=['核算类型 *', '核算类型 *'], rows=[['财务会计', None]])
    assert not evaluate(t, [record()], [p])[0]['complete']
    p['rows'][0][1] = '预算会计'
    assert evaluate(t, [record()], [p])[0]['complete']


def test_unchanged_template_example_does_not_count_as_evidence():
    t = template()
    values = ['甲公司', '示例配置', 10]
    encoded = json.dumps(values, ensure_ascii=False, separators=(',', ':'), default=str).encode()
    t['attachments'][1]['example_row_hashes'] = [hashlib.sha256(encoded).hexdigest()]
    assert not evaluate(t, [record()], [page([values])])[0]['complete']
    assert evaluate(t, [record()], [page([['甲公司', '本期配置', 10]])])[0]['complete']


def test_partial_semantic_assessment_pending_and_conflicts_block_completion():
    for item in [record(research_complete=False), record(pending=['审批口径待明确']),
                 record(completion_review={'conflicts': ['答案与附件不一致']})]:
        assert not evaluate(template(), [item], [page()])[0]['complete']


def test_shared_list_supports_each_bound_question_only():
    t = template()
    t['questions'].append({**t['questions'][1], 'question_id': '其他题'})
    other = {**record(), 'question_id': '其他题'}
    results = evaluate(t, [record(), other], [page(question_ids=['目标题', '其他题'])])
    assert all(item['complete'] for item in results)
    results = evaluate(t, [record(), other], [page()])
    assert results[0]['complete'] and not results[1]['complete']


def test_optional_template_columns_can_be_omitted_from_real_upload():
    t = template()
    t['attachments'][1]['headers'].append('备注')
    t['attachments'][1]['columns'].append({'column': 4, 'header': '备注'})
    assert evaluate(t, [record()], [page()])[0]['complete']


def test_required_columns_cannot_be_satisfied_by_similarly_named_fields():
    p = page(headers=['适用公司*', '名称', '数量*'])
    assert not evaluate(template(), [record()], [p])[0]['complete']


def test_company_facts_do_not_change_unrelated_question_result():
    t = template('none')
    t['questions'][1]['attachment_names'] = []
    one = evaluate(t, [company_record('甲公司为单公司', ['甲公司']), record()])[1]
    two = evaluate(t, [company_record('甲公司和乙公司共两家公司', ['甲公司', '乙公司']), record()])[1]
    assert one == two
    assert one['company_scope'] is None


def test_custom_evidence_is_allowed_when_question_has_no_template_list():
    t = template('none')
    t['questions'][1]['attachment_names'] = []
    result = evaluate(t, [record()], [page(template_sheet=None, headers=['核验说明'], rows=[['用户补充材料']])])[0]
    assert result['complete'] and result['company_scope'] is None


def test_mixed_company_cell_cannot_hide_extra_company():
    company = company_record('甲公司为单公司', ['甲公司'])
    result = evaluate(template('optional'), [company, record()],
                      [page([['甲公司、乙公司', '正式配置', 1]])])[1]
    assert not result['complete']


def test_ledger_company_answers_with_conflicting_scope_are_unknown():
    t = template('multiple_companies')
    t['module'] = 'general-ledger'
    t['questions'][0]['question_id'] = 'GL-1-002-1'
    t['questions'].append({'question_id': 'GL-1-002-2', 'config_item': '公司与会计准则',
                           'check_order': t['questions'][0]['check_order'],
                           'attachment_policy': 'none', 'attachment_names': []})
    first = {**company_record('甲公司为单公司', ['甲公司']), 'question_id': 'GL-1-002-1'}
    second = {**company_record('甲公司和乙公司上线', ['甲公司', '乙公司']), 'question_id': 'GL-1-002-2'}
    result = evaluate(t, [first, second, record()], [page()])[2]
    assert not result['complete'] and result['attachment_required'] is None


def test_separate_uploads_can_jointly_cover_company_scope():
    company = company_record('甲公司和乙公司共两家公司上线', ['甲公司', '乙公司'])
    pages = [page([['甲公司', '甲配置', 1]]), page([['乙公司', '乙配置', 1]], sheet='另一上传页')]
    assert evaluate(template('multiple_companies'), [company, record()], pages)[1]['complete']


def test_placeholder_answer_cannot_claim_complete():
    t = template('none')
    t['questions'][1]['attachment_names'] = []
    assert not evaluate(t, [record('待填写')])[0]['complete']


def test_primary_company_count_cannot_ignore_conflicting_ledger_detail():
    t = template('multiple_companies')
    t['module'] = 'general-ledger'
    t['questions'][0]['question_id'] = 'GL-1-002-1'
    t['questions'].append({'question_id': 'GL-1-002-2', 'config_item': '公司与会计准则',
                           'check_order': t['questions'][0]['check_order'],
                           'attachment_policy': 'none', 'attachment_names': []})
    first = {**company_record('单公司'), 'question_id': 'GL-1-002-1'}
    second = {**company_record('甲公司和乙公司上线', ['甲公司', '乙公司']), 'question_id': 'GL-1-002-2'}
    result = evaluate(t, [first, second, record()])[2]
    assert not result['complete'] and result['attachment_required'] is None


def test_company_scope_follows_configuration_group_when_question_ids_change():
    from dybot.superpowers.engine.qa_completion import _company_scope
    current = {'module': 'expense', 'questions': [
        {'question_id': 'NEW-COMPANY', 'config_item': '公司与会计准则', 'check_order': 'NEW-02'},
        {'question_id': 'NEW-COMPANY-DETAIL', 'config_item': '公司与会计准则', 'check_order': 'NEW-02'},
        {'question_id': 'DY-EXP-02-1', 'config_item': '角色', 'check_order': 'NEW-03'}]}
    records = [dict(company_record('甲公司为单公司', ['甲公司']), question_id='NEW-COMPANY'),
               dict(company_record('乙公司为单公司', ['乙公司']), question_id='DY-EXP-02-1')]
    assert _company_scope(current, records) == (['甲公司'], False, '甲公司为单公司')
    records.append(dict(company_record('甲公司和乙公司', ['甲公司', '乙公司']),
                        question_id='NEW-COMPANY-DETAIL'))
    assert _company_scope(current, records)[:2] == (None, None)
