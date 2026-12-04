"""已确认答案的独立要求可核验；局部缺口不自动抹掉真实取证。"""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.odoo_comparison import compare_records
from dybot.superpowers.engine.qa_basis import configured_environment_info
from dybot.superpowers.engine.trace import TraceStore
from template_qa_helpers import make_report, save_answers


@pytest.fixture
def independent_requirement(tmp_path, monkeypatch, request):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for key, value in dict(APP_URL='https://odoo.example.test', DB_NAME='UAT',
                           APP_USER='operator', APP_PASSWORD='placeholder').items():
        monkeypatch.setenv(key, value)
    state = save_answers(tmp_path, complete=False, answer='需要移动报销；岗位职责待明确')
    qid = state['questions'][0]['question_id']
    if getattr(request, 'param', None) == 'missing_attachment':
        from dybot.superpowers.engine.qa_store import commit_qa
        qid = next(q['question_id'] for q in state['questions'] if q['attachment_policy'] == 'required')
        state = commit_qa(tmp_path, 'expense', scope=state['scope'], scope_id=state['scope_id'],
            template_revision=state['template_revision'], batch_id='independent-without-attachment',
            confirmed=True, answers=[dict(question_id=qid, answer='已明确独立配置要求；岗位明细附件待补',
                research_complete=False, pending=['岗位明细附件待补'], attachments=[], expected_revision=None)])
    report = make_report(tmp_path, state=state)
    record = next(r for r in report['records'] if r['question_id'] == qid)
    source = dict(kind='answer', question_id=record['question_id'], revision=record['answer_revision'])
    if not record['requirements']:
        record['requirements'].append(dict(requirement_id='confirmed-config', text='已明确的独立配置要求',
                                           source_refs=[source]))
    comparison = dict(expected_count=1, expected_values={'state': 'installed'})
    evidence = dict(kind='odoo', reference='odoo://ir.module.module', model='ir.module.module',
                    trace_id='independent-query', comparison=comparison)
    record['requirements'][0].update(result='通过', verification_target='configuration',
        basis_reason='确认答案明确需要安装；待明确的岗位职责不影响安装状态比较。',
        evidence_refs=[evidence])
    record['requirements'].append(dict(requirement_id='pending-role', text='岗位职责待明确',
        source_refs=[source], verification_target='business', result='待确认', evidence_refs=[]))
    record.update(result='待调研确认', reason='应用安装已核实；岗位职责待明确', evidence_refs=[evidence])
    report['basis']['connection_fingerprint'] = configured_environment_info()['connection_fingerprint']
    context = {**report['basis'], 'question_id': record['question_id'], 'answer_revision': record['answer_revision']}
    store = TraceStore(tmp_path)

    def query(state='installed'):
        trace_id = f'independent-query-{state}'
        evidence['trace_id'] = trace_id
        store.append(trace_id, dict(event='odoo.read', status='ok', tool='dy_odoo_record_search_read',
            operation='search_read', model='ir.module.module', span_id='query-proof', trace_context=context,
            **compare_records(comparison, [{'state': state}])))
        store.append(trace_id, dict(event='tool.end', status='ok', tool='dy_odoo_record_search_read', span_id='query-proof'))
        record['verified_at'] = datetime.now(timezone.utc).isoformat()

    query()
    return report, record, query


def test_confirmed_independent_requirement_is_valid_with_unresolved_question(tmp_path, independent_requirement):
    report, record, _ = independent_requirement
    checked = validate_inspection(tmp_path, report)
    assert checked['valid'], checked['errors']
    assert checked['gate'] == '待确认'
    assert record['result'] == '待调研确认'
    assert record['requirements'][0]['result'] == '通过'
    assert record['requirements'][1]['result'] == '待确认'


def test_confirmed_difference_survives_unrelated_research_gap(tmp_path, independent_requirement):
    report, record, query = independent_requirement
    query('uninstalled')
    record['requirements'][0]['result'] = '不通过'
    record['result'] = '不通过'
    checked = validate_inspection(tmp_path, report)
    assert checked['valid'], checked['errors']
    assert checked['gate'] == '不通过'


@pytest.mark.parametrize('independent_requirement', ['missing_attachment'], indirect=True)
def test_confirmed_difference_survives_missing_unrelated_attachment(tmp_path, independent_requirement):
    report, record, query = independent_requirement
    query('uninstalled')
    record['requirements'][0]['result'] = '不通过'
    record['result'] = '不通过'
    checked = validate_inspection(tmp_path, report)
    assert checked['valid'], checked['errors']
    assert checked['gate'] == '不通过'
    assert record['requirements'][1]['result'] == '待确认'


@pytest.mark.parametrize('reason', [None, '', '  ', True, {}])
def test_partial_answer_requires_model_explanation_of_independence(tmp_path, independent_requirement, reason):
    report, record, _ = independent_requirement
    record['requirements'][0]['basis_reason'] = reason
    checked = validate_inspection(tmp_path, report)
    assert not checked['valid']
    assert any(e['path'].endswith('.basis_reason') for e in checked['errors'])


@pytest.mark.parametrize('mutation', ['evidence', 'comparison', 'revision', 'business'])
def test_independence_explanation_does_not_bypass_evidence_guards(tmp_path, independent_requirement, mutation):
    report, record, _ = independent_requirement
    requirement = record['requirements'][0]
    if mutation == 'evidence':
        requirement['evidence_refs'] = []
    elif mutation == 'comparison':
        requirement['evidence_refs'] = deepcopy(requirement['evidence_refs'])
        requirement['evidence_refs'][0]['comparison']['expected_values']['state'] = 'uninstalled'
    elif mutation == 'revision':
        report['basis']['answer_version'] = 'stale'
    else:
        requirement['verification_target'] = 'business'
    assert not validate_inspection(tmp_path, report)['valid']


@pytest.mark.parametrize('result', ['通过', '不适用', '部分通过', '未检查'])
def test_partial_facts_do_not_promote_or_erase_question_outcome(tmp_path, independent_requirement, result):
    report, record, _ = independent_requirement
    record['result'] = result
    assert not validate_inspection(tmp_path, report)['valid']


def test_missing_pending_requirement_cannot_make_incomplete_answer_pass(tmp_path, independent_requirement):
    report, record, _ = independent_requirement
    record['requirements'].pop()
    record['result'] = '通过'
    assert not validate_inspection(tmp_path, report)['valid']


def test_incomplete_answer_remains_pending_when_all_known_requirements_pass(tmp_path, independent_requirement):
    report, record, _ = independent_requirement
    record['requirements'].pop()
    checked = validate_inspection(tmp_path, report)
    assert checked['valid'], checked['errors']
    assert record['result'] == '待调研确认'
