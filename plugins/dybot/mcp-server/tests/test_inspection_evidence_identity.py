"""只在 pytest 临时目录构造证据链，验证引用 span 是否被实际使用。"""
from datetime import datetime, timezone
import pytest
from template_qa_helpers import make_report
from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.odoo_comparison import compare_records
from dybot.superpowers.engine.trace import TraceStore

@pytest.fixture
def scenario(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path/'codex'))
    for key, value in dict(APP_URL='https://odoo.example.test', DB_NAME='UAT', APP_USER='operator', APP_PASSWORD='placeholder').items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)
    report = make_report(tmp_path)
    record = report['records'][0]
    comparison = {'expected_count': 1, 'expected_values': {'state': 'installed'}}
    evidence = dict(kind='odoo', reference='odoo://ir.module.module', trace_id='review-proof', span_id='mismatch-query', model='ir.module.module', comparison=comparison)
    record['evidence_refs'] = [evidence]
    for req in record['requirements']:
        req['evidence_refs'] = [evidence]
        req['verification_target'] = 'configuration'
    context = {**report['basis'], 'question_id': record['question_id'], 'answer_revision': record['answer_revision']}
    store = TraceStore(tmp_path)
    def query(span, state):
        store.append('review-proof', dict(event='odoo.read', status='ok', tool='dy_odoo_record_search_read', operation='search_read', model='ir.module.module', span_id=span, trace_context=context, domain=[['name', '=', span]], **compare_records(comparison, [{'state': state}])))
        store.append('review-proof', dict(event='tool.end', status='ok', tool='dy_odoo_record_search_read', span_id=span))
        record['verified_at'] = datetime.now(timezone.utc).isoformat()
    return tmp_path, report, evidence, query

def test_explicit_mismatching_span_rejected_even_if_other_span_passes(scenario):
    root, report, evidence, query = scenario
    query('mismatch-query', 'uninstalled')
    assert not validate_inspection(root, report)['valid']
    query('other-passed-query', 'installed')
    result = validate_inspection(root, report)
    assert not result['valid'], '引用 mismatch-query，但借用 other-passed-query 后错误通过'

def test_nonexistent_span_is_rejected(scenario):
    root, report, evidence, query = scenario
    query('real-passed-query', 'installed')
    evidence['span_id'] = 'never-existed'
    result = validate_inspection(root, report)
    assert not result['valid'], '不存在的 span_id 仍通过'

def test_correct_passed_span_unaffected_by_later_other_query(scenario):
    root, report, evidence, query = scenario
    query('correct-query', 'installed')
    evidence['span_id'] = 'correct-query'
    assert validate_inspection(root, report)['valid']
    query('other-mismatch-query', 'uninstalled')
    result = validate_inspection(root, report)
    assert result['valid'], result['errors']

def test_save_entry_gate_rejects_mismatching_reference(scenario):
    from dybot.superpowers.engine.reports import _validate_entries
    root, report, evidence, query = scenario
    query('mismatch-query', 'uninstalled')
    query('other-passed-query', 'installed')
    with pytest.raises(ValueError, match='证据|配置|依据'):
        _validate_entries(root, [report])


@pytest.mark.parametrize('span_id', [None, '', '   ', 1, []])
def test_explicit_invalid_span_is_rejected(scenario, span_id):
    root, report, evidence, query = scenario
    query('real-passed-query', 'installed')
    evidence['span_id'] = span_id
    assert not validate_inspection(root, report)['valid']


def test_duplicate_read_events_for_explicit_span_are_rejected(scenario):
    root, report, evidence, query = scenario
    evidence['span_id'] = 'duplicate-query'
    query('duplicate-query', 'installed')
    query('duplicate-query', 'installed')
    assert not validate_inspection(root, report)['valid']


def test_legacy_reference_without_span_accepts_one_matching_query(scenario):
    root, report, evidence, query = scenario
    del evidence['span_id']
    query('single-query', 'installed')
    result = validate_inspection(root, report)
    assert result['valid'], result['errors']


def test_legacy_reference_without_span_rejects_ambiguous_queries(scenario):
    root, report, evidence, query = scenario
    del evidence['span_id']
    query('first-query', 'installed')
    query('second-query', 'installed')
    assert not validate_inspection(root, report)['valid']


def test_repeated_evidence_is_read_once_per_validation(scenario, monkeypatch):
    root, report, evidence, query = scenario
    query('correct-query', 'installed')
    evidence['span_id'] = 'correct-query'
    original_read = TraceStore.read
    reads = []

    def count_reads(store, trace_id):
        if trace_id == 'review-proof':
            reads.append(trace_id)
        return original_read(store, trace_id)

    monkeypatch.setattr(TraceStore, 'read', count_reads)
    assert validate_inspection(root, report)['valid']
    assert reads == ['review-proof']
    query('correct-query', 'installed')
    assert not validate_inspection(root, report)['valid']
    assert reads == ['review-proof', 'review-proof']
