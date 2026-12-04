"""准备仅提供当前 QA 与依赖缺口；历史结果不能代替本轮证据。"""
import json
import pytest
import server
from template_qa_helpers import save_answers


@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setenv('CODEX_HOME',str(tmp_path/'codex'))
    monkeypatch.delenv('DB_NAME',raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT',raising=False)


def prepare(root,state,**updates):
    args=dict(trace_id='prepare',module=state['module'],scope_id=state['scope_id'],environment='UAT')
    result,error=server.execute_engine_tool('dy_inspection_prepare',{**args,**updates},root)
    assert error is None,error
    return result


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_prepare_reads_current_answer_without_migrating_history(tmp_path, monkeypatch, module):
    from dybot.superpowers.engine import qa_migrations

    state = save_answers(tmp_path, module)
    def fail_migration(*args, **kwargs):
        raise AssertionError('巡检不应迁移历史答卷')
    monkeypatch.setattr(qa_migrations, 'ensure_migrated', fail_migration)
    result = prepare(tmp_path, state)
    assert result['basis']['answer_version'] == state['answer_version']
    assert result['items'][0]['answer'] == state['records'][0]['answer']


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_inspection_memory_read_does_not_migrate_history(tmp_path, monkeypatch, module):
    from dybot.superpowers.engine import qa_migrations

    state = save_answers(tmp_path, module)
    def fail_migration(*args, **kwargs):
        raise AssertionError('巡检不应迁移历史答卷')
    monkeypatch.setattr(qa_migrations, 'ensure_migrated', fail_migration)
    result, error = server.execute_engine_tool('dy_module_memory_read', dict(
        trace_id='inspection-read', module=module, inspection=True), tmp_path)
    assert error is None, error
    assert result['answer_version'] == state['answer_version']
    assert result['scope_id'] == state['scope_id']


@pytest.mark.parametrize('tool', ['dy_module_memory_read', 'dy_inspection_prepare'])
def test_inspection_reports_when_scope_has_only_old_template_answer(tmp_path, tool):
    state = save_answers(tmp_path, 'expense')
    scope = (tmp_path / '.dy_superpowers' / 'modules' / 'expense' / 'qa' / 'scopes' / state['scope_id'])
    (scope / state['template_revision']).rename(scope / 'old-revision')
    args = dict(trace_id='old-answer', module='expense', scope_id=state['scope_id'])
    if tool == 'dy_module_memory_read':
        args['inspection'] = True
    else:
        args['environment'] = 'UAT'
    _, error = server.execute_engine_tool(tool, args, tmp_path)
    assert error is not None and '模板' in error['message']


def test_unrelated_old_scope_does_not_block_current_or_new_scope(tmp_path):
    old = save_answers(tmp_path, 'expense', scope='旧范围')
    current = save_answers(tmp_path, 'expense', scope='当前范围')
    folder = tmp_path / '.dy_superpowers' / 'modules' / 'expense' / 'qa' / 'scopes' / old['scope_id']
    (folder / old['template_revision']).rename(folder / 'old-revision')
    result, error = server.execute_engine_tool('dy_module_memory_read', dict(
        trace_id='current-read', module='expense', inspection=True), tmp_path)
    assert error is None and result['answer_version'] == current['answer_version']
    result, error = server.execute_engine_tool('dy_inspection_prepare', dict(
        trace_id='new-scope', module='expense', scope='新范围', environment='UAT'), tmp_path)
    assert error is None and result['basis']['answer_version'] is None
    _, error = server.execute_engine_tool('dy_inspection_prepare', dict(
        trace_id='old-scope', module='expense', scope='旧范围', environment='UAT'), tmp_path)
    assert error is not None and '模板' in error['message']


@pytest.mark.parametrize('module',['expense','general-ledger'])
def test_prepare_separates_readiness_storage_and_actual_verification(tmp_path,module):
    state=save_answers(tmp_path,module)
    before={p:p.read_bytes() for p in (tmp_path/'.dy_superpowers').rglob('*') if p.is_file()}
    result=prepare(tmp_path,state)
    total=len(state['questions'])
    assert result['preparation']==dict(total=total,research_ready=1,blocked=total-1)
    assert result['items'][0]['answer']==state['records'][0]['answer']
    assert result['items'][1]['readiness']=='missing' and result['items'][1]['blocking_reason']
    assert result['verification']['performed'] is False and result['execution_authorized'] is False
    assert all(p.read_bytes()==b for p,b in before.items())


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
@pytest.mark.parametrize('gap', ['missing', 'incomplete', 'attachment_changed'])
def test_prepare_keeps_gaps_without_starting_questionnaire(tmp_path, module, gap):
    state = save_answers(tmp_path, module, complete=gap != 'incomplete')
    if gap == 'attachment_changed':
        (tmp_path / 'evidence.txt').write_text('材料变化')
    result = prepare(tmp_path, state)
    item = result['items'][1 if gap == 'missing' else 0]
    assert item['readiness'] == gap
    assert item['blocking_reason']
    assert [i['question'] for i in result['items']] == [q['question'] for q in state['questions']]
    assert all('next_question' not in i for i in result['items'])
    assert 'route' not in result['research_storage']
    assert result['research_storage']['total'] == len(state['questions'])


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_prepare_without_answers_reports_gaps_without_questionnaire(tmp_path, module):
    result, error = server.execute_engine_tool('dy_inspection_prepare', dict(
        trace_id='empty-prepare', module=module, scope='当前项目', environment='UAT'), tmp_path)
    assert error is None, error
    assert result['preparation']['blocked'] == result['preparation']['total']
    assert all(i['readiness'] == 'missing' and i['blocking_reason'] for i in result['items'])
    assert all('next_question' not in i for i in result['items'])
    assert 'route' not in result['research_storage']


def test_supplement_only_unblocks_its_question_and_never_reuses_historical_pass(tmp_path):
    first=save_answers(tmp_path,complete=False)
    initial=prepare(tmp_path,first)
    assert initial['items'][0]['readiness']=='incomplete'
    second=save_answers(tmp_path,count=2)
    result=prepare(tmp_path,second,previous_records=[dict(question_id=first['records'][0]['question_id'],result='通过')])
    assert result['preparation']['research_ready']==2
    assert result['items'][2]['readiness']=='missing'
    assert all(i['recheck_required'] and not i['evidence_reusable'] for i in result['items'])
    assert first['records'][0]['revision']!=second['records'][0]['revision']


def test_prepare_attachment_drift_blocks_only_its_dependencies(tmp_path):
    state=save_answers(tmp_path)
    (tmp_path/'evidence.txt').write_text('材料变化')
    result=prepare(tmp_path,state)
    assert result['items'][0]['readiness']=='attachment_changed'
    assert result['items'][1]['readiness']=='missing'


def test_prepare_exposes_specific_gaps_without_discarding_confirmed_requirements(tmp_path):
    from dybot.superpowers.engine.qa_store import commit_qa
    state = save_answers(tmp_path, complete=False)
    answer = state['records'][0]
    gaps = ['角色账号和菜单附件待同步', '跨公司兼职岗位尚未明确']
    state = commit_qa(tmp_path, 'expense', scope=state['scope'], scope_id=state['scope_id'],
        template_revision=state['template_revision'], batch_id='specific-gaps', confirmed=True,
        answers=[dict(question_id=answer['question_id'], answer=answer['answer'],
            research_complete=False, pending=gaps, attachments=answer['attachments'],
            expected_revision=answer['revision'])])
    result = prepare(tmp_path, state)
    item = result['items'][0]
    assert item['pending'] == gaps
    assert item['answer'] == answer['answer'] and item['attachments']
    assert result['items'][1]['pending'] == []
    assert 'next_question' not in item


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_partial_confirmed_answer_is_not_counted_as_whole_question_blocked(tmp_path, module):
    state = save_answers(tmp_path, module, complete=False)
    result = prepare(tmp_path, state)
    assert result['items'][0]['readiness'] == 'incomplete'
    assert result['preparation']['research_ready'] == 0
    assert result['preparation']['blocked'] == result['preparation']['total'] - 1
    assert result['verification']['performed'] is False
    (tmp_path / 'evidence.txt').write_text('确认附件已经变化')
    changed = prepare(tmp_path, state)
    assert changed['items'][0]['readiness'] == 'attachment_changed'
    assert changed['preparation']['blocked'] == changed['preparation']['total']


def test_prepare_trace_has_counts_environment_without_answer_body(tmp_path):
    state=save_answers(tmp_path)
    prepare(tmp_path,state)
    events=server.TraceStore(tmp_path).read('prepare')
    event=next(e for e in events if e['event']=='inspection.prepare')
    assert event['expected_count']==len(state['questions']) and event['count']==1
    assert event['trace_context']['environment']=='UAT'
    assert state['records'][0]['answer'] not in json.dumps(event,ensure_ascii=False)


@pytest.mark.parametrize('changes',[
    dict(environment='中文环境'),dict(environment='UAT east'),dict(environment='x'*129),
    dict(scope_id=''),dict(environment=''),dict(checks=[]),
    dict(checks=[dict(check_order='1',research_id='01')]),
    dict(checks=[dict(question_id='unknown')]),
])
def test_prepare_rejects_ambiguous_scope_environment_and_legacy_keys(tmp_path,changes):
    state=save_answers(tmp_path)
    args=dict(trace_id='invalid',module='expense',scope_id=state['scope_id'],environment='UAT')
    result,error=server.execute_engine_tool('dy_inspection_prepare',{**args,**changes},tmp_path)
    assert result is None and error['code']==-32602


def test_checks_cannot_reduce_complete_report_denominator(tmp_path):
    state=save_answers(tmp_path)
    result=prepare(tmp_path,state,checks=[dict(question_id=state['questions'][0]['question_id'])])
    assert len(result['expected_checks'])==len(result['items'])==len(state['questions'])
    args=dict(trace_id='duplicate',module='expense',scope_id=state['scope_id'],environment='UAT',checks=[result['expected_checks'][0]]*2)
    assert server.execute_engine_tool('dy_inspection_prepare',args,tmp_path)[1]['code']==-32602


@pytest.mark.parametrize('previous',[{},'invalid',7])
def test_previous_records_must_be_collection(tmp_path,previous):
    state=save_answers(tmp_path)
    args=dict(trace_id='invalid',module='expense',scope_id=state['scope_id'],environment='UAT',previous_records=previous)
    assert server.execute_engine_tool('dy_inspection_prepare',args,tmp_path)[1]['code']==-32602
