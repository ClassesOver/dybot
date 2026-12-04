"""不适用依据来自确认范围；查询现状不被倒填为配置预期。"""
from datetime import datetime, timezone

import pytest

from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.qa_store import commit_qa
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.trace import TraceStore
from template_qa_helpers import make_report


@pytest.fixture
def not_applicable(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for key, value in dict(APP_URL='https://odoo.example.test', DB_NAME='UAT',
                           APP_USER='operator', APP_PASSWORD='placeholder').items():
        monkeypatch.setenv(key, value)
    template = load_template('expense')
    qid = template['questions'][0]['question_id']
    state = commit_qa(tmp_path, 'expense', scope='本期测试范围', template_revision=template['revision'],
        batch_id='not-applicable', confirmed=True, answers=[dict(question_id=qid,
            answer='本期不需要该项功能，未要求卸载或停用。', research_complete=True,
            expected_revision=None, attachments=[])])
    report = make_report(tmp_path, state=state)
    record = report['records'][0]
    evidence = dict(kind='odoo', reference='odoo://ir.module.module', model='ir.module.module',
                    trace_id='current-observation')
    requirement = dict(requirement_id='application-scope', text='本期不需要该项功能',
        source_refs=[dict(kind='answer', question_id=qid, revision=record['answer_revision'])],
        verification_target='configuration', result='不适用', evidence_refs=[evidence],
        applicability_reason='确认答卷明确本期无需该功能且无卸载停用要求；现有安装状态不构成本期验收义务。')
    record.update(result='无需配置', reason='本期无需该功能；安装现状不代表启用状态。',
                  requirements=[requirement], evidence_refs=[evidence])
    record['configuration_requirement'] = dict(required=False, reason=requirement['text'], source_refs=requirement['source_refs'])
    context = {**report['basis'], 'question_id': qid, 'answer_revision': record['answer_revision']}

    def observe(count=1, status='ok'):
        store = TraceStore(tmp_path)
        store.append('current-observation', dict(event='odoo.read', status=status,
            tool='dy_odoo_record_search_read', operation='search_read', model='ir.module.module',
            span_id='observed', trace_context=context, count=count, limit=100, offset=0))
        store.append('current-observation', dict(event='tool.end', status=status,
            tool='dy_odoo_record_search_read', span_id='observed'))
        record['verified_at'] = datetime.now(timezone.utc).isoformat()

    return report, record, requirement, observe


@pytest.mark.parametrize('count', [0, 1, 3])
def test_not_applicable_uses_confirmed_scope_without_invented_comparison(tmp_path, not_applicable, count):
    report, _, _, observe = not_applicable
    observe(count)
    result = validate_inspection(tmp_path, report)
    assert result['valid'], result['errors']


@pytest.mark.parametrize('reason', [None, '', ' ', True, {}])
def test_observation_alone_cannot_explain_non_applicability(tmp_path, not_applicable, reason):
    report, _, requirement, observe = not_applicable
    requirement['applicability_reason'] = reason
    observe()
    assert not validate_inspection(tmp_path, report)['valid']


@pytest.mark.parametrize('result', ['通过', '不通过', '部分通过'])
def test_applicability_explanation_cannot_replace_required_comparison(tmp_path, not_applicable, result):
    report, record, requirement, observe = not_applicable
    record['result'] = requirement['result'] = result
    observe()
    assert not validate_inspection(tmp_path, report)['valid']


def test_applicability_does_not_ignore_an_explicit_comparison(tmp_path, not_applicable):
    report, _, requirement, observe = not_applicable
    requirement['evidence_refs'][0]['comparison'] = dict(expected_count=0, expected_values={})
    observe()
    assert not validate_inspection(tmp_path, report)['valid']


def test_observation_cannot_mask_an_invalid_comparison_in_other_evidence(tmp_path, not_applicable):
    report, _, requirement, observe = not_applicable
    original = requirement['evidence_refs'][0]
    requirement['evidence_refs'].append(dict(original))
    original['comparison'] = dict(expected_count=0, expected_values={})
    observe()
    assert not validate_inspection(tmp_path, report)['valid']


@pytest.mark.parametrize('mutation', ['failed_read', 'no_evidence', 'wrong_revision', 'wrong_connection', 'early_time', 'business'])
def test_non_applicability_keeps_current_evidence_guards(tmp_path, not_applicable, mutation):
    report, record, requirement, observe = not_applicable
    observe(status='error' if mutation == 'failed_read' else 'ok')
    if mutation == 'no_evidence':
        record['evidence_refs'] = requirement['evidence_refs'] = []
    elif mutation == 'wrong_revision':
        requirement['source_refs'][0]['revision'] = 'stale'
    elif mutation == 'wrong_connection':
        report['basis']['connection_fingerprint'] = '0' * 64
    elif mutation == 'early_time':
        record['verified_at'] = '2000-01-01T00:00:00+00:00'
    elif mutation == 'business':
        requirement['verification_target'] = 'business'
    assert not validate_inspection(tmp_path, report)['valid']
