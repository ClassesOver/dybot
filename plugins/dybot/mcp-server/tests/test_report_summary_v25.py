"""V2.5 配置项、正文、待办及版本边界定向回归。"""
from copy import deepcopy
import pytest
from dybot.superpowers.engine.report_summary import build_entry, total_statistics, document_narrative


def narrative():
    return dict(summary='应用部署范围已确认，期间规则仍待核实。', progress='已核对应用部署范围。',
        research_summary='应用已明确，期间规则待确认。', inspection_summary='应用存在差异，期间尚未核验。',
        risk_summary='期间规则未确认，需业务明确后核验。', research_todo='确认期间规则',
        configuration_todo='确认需求后决定配置', research_todo_action='明确期间及科室范围并确认清单',
        configuration_todo_action='确认需求后决定配置，按清单复核',
        research_topics=[dict(type='关键缺口', summary='期间规则待确认', action='确认期间范围后核验')],
        configuration_issues=[], risks=[])


@pytest.fixture
def inputs(monkeypatch):
    questions = [dict(question_id=f'Q{i}', check_order=f'C{i//2}', config_item='应用', question=f'问题{i}') for i in range(4)]
    monkeypatch.setattr('dybot.superpowers.engine.report_summary.load_template', lambda module: dict(questions=questions))
    state = dict(scope='测试范围', answer_version='v1', template_revision='r1', records=[
        dict(question_id=f'Q{i}', revision='r1', research_complete=True) for i in range(4)])
    report = dict(basis=dict(module='expense', environment='测试'), narrative=narrative(), records=[
        dict(question_id=f'Q{i}', result='通过', reason='符合要求', requirements=[dict(
             text='要求与系统配置一致', result='通过', verification_target='configuration',
             source_refs=[dict(kind='answer')], evidence_refs=[dict(kind='odoo')])],
             configuration_requirement=dict(required=True, reason='业务已确认', source_refs=[dict(kind='answer',question_id=f'Q{i}',revision='r1')])) for i in range(4)])
    report['narrative']['research_topics'] = [dict(type='已明确事项',summary='应用范围已明确',action='按范围核验')]
    report['narrative'].update(research_todo='当前范围无未完成调研事项', research_todo_action='需求变化时重新确认',
        configuration_todo='当前范围无未完成配置事项', configuration_todo_action='配置变化时按确认要求复核')
    appendix = dict(research_workbook='A.xlsx', configuration_workbook='B.xlsx',
        verified_configuration={f'Q{i}':dict(status='存在',reason='查询证实',evidence_refs=[]) for i in range(4)})
    return state, report, {}, appendix


def test_multiple_questions_form_one_configuration_item(inputs):
    entry = build_entry(*inputs)
    assert entry['statistics']['configuration_total'] == 2
    assert entry['statistics']['configuration_counts']['已配置—通过'] == 2
    assert entry['configuration_todo']['unit'] == '项'
    assert entry['research_todo']['unit'] == '题'
    assert 'todo_count' not in entry and 'history' not in entry['statistics']


def test_difference_covers_item_despite_pending_question(inputs):
    inputs[0]['records'][1]['research_complete'] = False
    inputs[1]['records'][1]['result'] = '待调研确认'
    inputs[1]['narrative']['research_topics'] = [dict(type='关键缺口',summary='期间未明确',action='确认期间')]
    inputs[1]['records'][0].update(result='不通过', requirements=[dict(text='应安装应用',result='不通过',
        verification_target='configuration',source_refs=[dict(kind='answer')],evidence_refs=[dict(kind='odoo')])])
    stats = build_entry(*inputs)['statistics']
    assert stats['configuration_counts']['已配置—不通过'] == 1
    assert stats['coverage_rate'] == '2/2（100.0%）'
    assert stats['completion_rate'] == '1/2（50.0%）'


def test_unknown_presence_stays_in_denominator(inputs):
    inputs[3]['verified_configuration'].clear()
    stats = build_entry(*inputs)['statistics']
    assert stats['configuration_counts']['未配置—待调研'] == 2
    assert 'unverified_count' not in stats
    assert stats['completion_rate'] == '0/2（0.0%）'
    assert sum(stats['configuration_counts'].values()) == stats['configuration_total']


@pytest.mark.parametrize('legacy', ['不适用', '部分通过', '未检查', '待确认', '未知'])
def test_legacy_question_result_rejected(inputs, legacy):
    inputs[1]['records'][0]['result'] = legacy
    with pytest.raises(ValueError, match='题级检查结果'):
        build_entry(*inputs)


def test_complete_absence_and_explicit_no_requirement(inputs):
    for r in inputs[1]['records']:
        r['configuration_requirement']['required'] = False
        r['result'] = '无需配置'
    for value in inputs[3]['verified_configuration'].values(): value['status'] = '空'
    entry = build_entry(*inputs)
    assert entry['statistics']['configuration_counts']['未配置—通过'] == 2
    assert entry['configuration_todo']['count'] == 0
    assert entry['configuration_todo']['summary'] == '当前范围无未完成配置事项'


@pytest.mark.parametrize('presence,category', [('存在', '已配置—待调研'), ('空', '未配置—待调研')])
def test_unnecessary_item_requires_complete_research(inputs, presence, category):
    for record in inputs[1]['records']:
        record['configuration_requirement']['required'] = False
        record['result'] = '无需配置'
    for answer, record in zip(inputs[0]['records'][::2], inputs[1]['records'][::2]):
        answer['research_complete'] = False
        record['result'] = '待调研确认'
    for observation in inputs[3]['verified_configuration'].values():
        observation['status'] = presence
    entry = build_entry(*inputs)
    stats = entry['statistics']
    assert stats['configuration_counts'][category] == 2
    assert stats['completion_rate'] == stats['coverage_rate'] == '0/2（0.0%）'
    assert entry['overall'] == '仍有未完成范围'


def test_missing_check_order_fails(inputs, monkeypatch):
    monkeypatch.setattr('dybot.superpowers.engine.report_summary.load_template',lambda module:dict(questions=[dict(question_id='Q0',config_item='应用')]))
    with pytest.raises(ValueError,match='编号'): build_entry(*inputs)


def test_aggregate_keeps_modules_with_same_configuration_number(inputs):
    first = build_entry(*inputs)
    other = deepcopy(first); other['module'] = 'general-ledger'
    assert total_statistics([first,other])['configuration_total'] == 4


@pytest.mark.parametrize('size,valid',[(200,True),(201,False)])
def test_progress_limit(inputs,size,valid):
    inputs[1]['narrative']['progress'] = '文'*size
    if valid: assert len(build_entry(*inputs)['progress']) == size
    else:
        with pytest.raises(ValueError,match='200'): build_entry(*inputs)


def test_old_topics_explicitly_rejected(inputs):
    inputs[1]['narrative']['research_topics'] = [dict(confirmed='明确',gap='缺口',next='核验')]
    with pytest.raises(ValueError,match='research_topics'): build_entry(*inputs)


def test_todo_actions_are_model_authored(inputs):
    entry = build_entry(*inputs)
    for key in ('research_todo','configuration_todo'):
        assert entry[key]['action'] == inputs[1]['narrative'][key+'_action']


def test_only_unverified_complete_research_does_not_create_todos(inputs):
    inputs[3]['verified_configuration'].clear()
    for r in inputs[1]['records']:
        r.update(result='待调研确认', requirements=[])
    assert build_entry(*inputs)['configuration_todo']['count'] == 0


def test_required_but_absent_creates_one_todo_per_item(inputs):
    for value in inputs[3]['verified_configuration'].values(): value['status'] = '空'
    for record in inputs[1]['records']: record['result'] = '不通过'
    entry = build_entry(*inputs)
    assert entry['configuration_todo']['count'] == 2
    assert entry['statistics']['configuration_counts']['未配置—不通过'] == 2


@pytest.mark.parametrize('other_presence', ['存在', '未知'])
def test_required_empty_question_keeps_todo_in_mixed_group(inputs, other_presence):
    inputs[3]['verified_configuration']['Q0']['status'] = other_presence
    inputs[3]['verified_configuration']['Q1']['status'] = '空'
    inputs[1]['records'][1]['result'] = '不通过'
    entry = build_entry(*inputs)
    assert entry['configuration_todo']['count'] == 1
    assert entry['configuration_todo']['items'][0]['config_id'] == 'C0'


def test_unnecessary_empty_question_does_not_borrow_other_question_requirement(inputs):
    inputs[3]['verified_configuration']['Q1']['status'] = '空'
    inputs[1]['records'][1]['result'] = '无需配置'
    inputs[1]['records'][1]['configuration_requirement']['required'] = False
    assert build_entry(*inputs)['configuration_todo']['count'] == 0


def test_zero_denominator(inputs,monkeypatch):
    monkeypatch.setattr('dybot.superpowers.engine.report_summary.load_template',lambda module:dict(questions=[]))
    inputs[0]['records'] = []; inputs[1]['records'] = []; inputs[3]['verified_configuration'] = {}
    entry = build_entry(*inputs)
    assert entry['statistics']['completion_rate'] == '—'
    assert total_statistics([entry])['coverage_rate'] == '—'


def test_explicit_requirement_requires_source(inputs):
    inputs[1]['records'][0]['configuration_requirement']['source_refs'] = []
    with pytest.raises(ValueError,match='当前正式答案'): build_entry(*inputs)


def test_all_complete_requires_single_confirmed_topic(inputs):
    inputs[1]['narrative']['research_topics'] *= 2
    with pytest.raises(ValueError,match='一行'): build_entry(*inputs)


@pytest.mark.parametrize('damage',['covered','completed','negative','duplicate_module'])
def test_aggregate_rejects_inconsistent_configuration_counts(inputs,damage):
    entry = build_entry(*inputs)
    if damage == 'duplicate_module':
        with pytest.raises(ValueError,match='重复'): total_statistics([entry,deepcopy(entry)])
        return
    if damage == 'negative': entry['statistics']['configuration_counts']['已配置—通过'] = -1
    else: entry['statistics'][damage] = 100
    with pytest.raises(ValueError,match='勾稽'): total_statistics([entry])


def test_document_progress_limit_applies_after_joining_modules(inputs):
    entry = build_entry(*inputs); entry['progress'] = '事'*100
    with pytest.raises(ValueError,match='201.*200'): document_narrative([entry,entry])
    values = {key:entry[key] for key in ('progress','research_summary','inspection_summary','risk_summary')}
    values.update(progress='事'*200,priority_actions='优先确认期间适用范围')
    assert document_narrative([entry,entry],values)['progress'] == values['progress']


def test_research_topics_six_per_type_without_old_total_limit(inputs):
    inputs[1]['records'][0]['result'] = '待调研确认'
    inputs[0]['records'][0]['research_complete'] = False
    row = dict(type='关键缺口',summary='规则'*40,action='确认具体科室适用范围')
    inputs[1]['narrative']['research_topics'] = [row]*6
    assert len(build_entry(*inputs)['research_topics']) == 6
    inputs[1]['narrative']['research_topics'].append(row)
    with pytest.raises(ValueError,match='最多6'): build_entry(*inputs)


def test_question_result_alone_does_not_fabricate_configuration_difference(inputs):
    inputs[1]['records'][0]['result'] = '不通过'
    with pytest.raises(ValueError, match='证据不一致'):
        build_entry(*inputs)


@pytest.mark.parametrize('ref',[dict(kind='attachment',reference=[],sha256={}),dict(kind='answer',question_id='Q1',revision='r1')])
def test_invalid_configuration_requirement_source_is_explained(inputs,ref):
    inputs[1]['records'][0]['configuration_requirement']['source_refs'] = [ref]
    with pytest.raises(ValueError,match='来源'): build_entry(*inputs)


@pytest.mark.parametrize('target',['document','business'])
def test_validated_nonconfiguration_difference_only_appears_in_details(inputs,target):
    inputs[1]['records'][0]['requirements'].append(dict(text='业务材料要求',result='不通过',verification_target=target,source_refs=[dict(kind='answer')],evidence_refs=[dict(kind='manual')]))
    entry = build_entry(*inputs)
    assert entry['statistics']['configuration_counts']['已配置—通过'] == 2
    assert entry['statistics']['coverage_rate'] == '2/2（100.0%）'
    assert entry['configuration_groups'][0]['differences'][0]['verification_target'] == target


def test_document_priority_actions_are_separate_from_risk_summary(inputs):
    entry = build_entry(*inputs)
    values = {key:entry[key] for key in ('progress','research_summary','inspection_summary','risk_summary')}
    values['priority_actions'] = '先确认期间规则，再复核范围内配置'
    assert document_narrative([entry],values)['priority_actions'] == values['priority_actions']


@pytest.mark.parametrize('damage',['missing','duplicate','unknown_presence'])
def test_mapping_requires_all_questions_exactly_once(inputs,damage):
    if damage == 'missing': inputs[1]['records'].pop()
    elif damage == 'duplicate': inputs[1]['records'][-1] = deepcopy(inputs[1]['records'][0])
    else: inputs[3]['verified_configuration']['unknown'] = dict(status='存在')
    with pytest.raises(ValueError,match='关联不完整'): build_entry(*inputs)


@pytest.mark.parametrize('all_unnecessary', [False, True])
def test_confirmed_nonapplicable_questions_classify_existing_configuration_as_unnecessary(inputs, all_unnecessary):
    for record in inputs[1]['records'] if all_unnecessary else inputs[1]['records'][1:2]:
        record['result'] = '无需配置'
        record['configuration_requirement']['required'] = False
    entry = build_entry(*inputs)
    assert entry['configuration_groups'][0]['presence'] == '存在'
    assert entry['statistics']['configuration_counts']['未配置—通过'] == 0
    assert entry['statistics']['configuration_counts']['已配置—通过'] == 2
    assert entry['statistics']['completed'] == 2
    assert entry['statistics']['completion_rate'] == '2/2（100.0%）'
    assert entry['configuration_todo']['count'] == 0


def test_no_configuration_requirement_keeps_research_gap_without_remediation_todo(inputs):
    inputs[0]['records'][0]['research_complete'] = False
    inputs[1]['records'][0]['result'] = '待调研确认'
    inputs[1]['records'][1]['result'] = '无需配置'
    for record in inputs[1]['records'][:2]:
        record['configuration_requirement']['required'] = False
    entry = build_entry(*inputs)
    assert entry['research_todo']['count'] == 1
    assert entry['configuration_todo']['count'] == 0
    assert entry['statistics']['configuration_counts']['已配置—待调研'] == 1


def test_real_configuration_difference_still_requires_action_when_not_required(inputs):
    inputs[1]['records'][1]['result'] = '无需配置'
    for record in inputs[1]['records'][:2]:
        record['configuration_requirement']['required'] = False
    inputs[1]['records'][0].update(result='不通过', requirements=[dict(
        text='既有配置违反已确认约束', result='不通过', verification_target='configuration',
        source_refs=[dict(kind='answer')], evidence_refs=[dict(kind='odoo')])])
    entry = build_entry(*inputs)
    assert entry['configuration_todo']['count'] == 1
    assert entry['statistics']['configuration_counts']['已配置—不通过'] == 1


def test_proven_difference_disclosed_even_when_presence_unknown(inputs):
    inputs[3]['verified_configuration'].clear()
    inputs[1]['records'][0].update(result='不通过', requirements=[dict(
        text='既有配置违反已确认约束', result='不通过', verification_target='configuration',
        source_refs=[dict(kind='answer')], evidence_refs=[dict(kind='odoo')])])
    entry = build_entry(*inputs)
    assert entry['statistics']['configuration_counts']['已配置—不通过'] == 0
    assert entry['statistics']['proven_difference_count'] == 1
    assert entry['statistics']['configuration_counts']['未配置—待调研'] == 2
    assert total_statistics([entry])['proven_difference_count'] == 1


@pytest.mark.parametrize('damage', ['difference_counter', 'classes', 'question_states', 'width', 'coverage'])
def test_reject_legacy_or_inconsistent_statistics(inputs, damage):
    entry = build_entry(*inputs)
    stats = entry['statistics']
    if damage == 'difference_counter':
        stats.pop('proven_difference_count')
    elif damage == 'classes':
        stats['configuration_counts']['未配置—无需配置'] = stats['configuration_counts'].pop('未配置—通过')
    elif damage == 'question_states':
        stats['counts']['不适用'] = stats['counts'].pop('无需配置')
    elif damage == 'width':
        stats['configuration_row'].pop(4)
    else:
        stats['coverage_rate'] = '0/2（0.0%）'
    with pytest.raises(ValueError, match='勾稽'):
        total_statistics([entry])


def test_unanswered_anomaly_stays_pending(inputs):
    inputs[0]['records'].pop(0)
    record = inputs[1]['records'][0]
    record.update(result='待调研确认', reason='系统异常待核实',
                  configuration_requirement=dict(required=None, reason='暂无答案', source_refs=[]),
                  requirements=[])
    entry = build_entry(*inputs)
    assert entry['question_results']['Q0']['reason'] == '系统异常待核实'
    assert entry['statistics']['configuration_counts']['已配置—待调研'] == 1


def test_preflight_and_appendix_share_group_result_and_presence_reason(inputs):
    from dybot.superpowers.engine.report_summary import preflight_content
    observations = inputs[3]['verified_configuration']
    observations['Q0'].update(status='未知', reason='系统查询不完整')
    observations['Q1'].update(status='空')
    record = inputs[1]['records'][1]
    record.update(result='无需配置')
    record['configuration_requirement']['required'] = False
    entry = build_entry(*inputs)
    preview = preflight_content(*inputs[:2], observations)['preview']
    assert preview['statistics'] == entry['statistics']
    for qid in ['Q0', 'Q1']:
        row = preview['question_results'][qid]
        assert row['category'] == '未配置—待调研'
        assert row['presence_reason'] == '系统查询不完整'


def test_partial_answer_with_proven_difference_takes_priority(inputs):
    inputs[0]['records'][0]['research_complete'] = False
    record = inputs[1]['records'][0]
    record['result'] = '不通过'
    record['requirements'][0]['result'] = '部分通过'
    entry = build_entry(*inputs)
    assert entry['question_results']['Q0']['result'] == '不通过'
    assert entry['configuration_groups'][0]['category'] == '已配置—不通过'


def test_multiple_modules_use_total_counts_for_rates(inputs, monkeypatch):
    first = build_entry(*inputs)
    template = [dict(question_id='Q0', check_order='C0', config_item='应用', question='核对部署')]
    monkeypatch.setattr('dybot.superpowers.engine.report_summary.load_template', lambda module: dict(questions=template))
    state, report, validation, appendix = deepcopy(inputs)
    state['records'] = state['records'][:1]
    report['records'] = report['records'][:1]
    report['basis']['module'] = 'general-ledger'
    appendix['verified_configuration'] = {}
    other = build_entry(state, report, validation, appendix)
    totals = total_statistics([first, other])
    assert totals['coverage_rate'] == totals['completion_rate'] == '2/3（66.7%）'
