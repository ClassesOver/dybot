"""交付保存复用已验证快照，转换不占全局锁，发布仍复核最新依据。"""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from dybot.superpowers.engine import inspection, qa_store, reports, report_word
from template_qa_helpers import prepared_report
from test_delivery_report import configured_test_environment, converter


@pytest.fixture(autouse=True)
def isolated_trace_root(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


@pytest.mark.parametrize('modules', [('expense', 'general-ledger'), ('general-ledger', 'expense')])
def test_delivery_gate_is_independent_of_module_order(tmp_path, monkeypatch, converter, modules):
    items = [prepared_report(tmp_path, module) for module in modules]
    original = reports._validate_entries

    def validated_gates(workspace, entries, **kwargs):
        # 保留完整依据校验，只隔离两种模块结论组合的汇总行为。
        values = original(workspace, entries, **kwargs)
        for report, validation in zip(entries, values):
            validation['gate'] = '不适用' if report['basis']['module'] == 'expense' else '通过'
        return values

    monkeypatch.setattr(reports, '_validate_entries', validated_gates)
    saved = reports.save_delivery(tmp_path, items, project_name='汇总顺序测试')
    assert saved['gate'] == '通过'
    assert (tmp_path / saved['word_path']).is_file()
    assert '总账模块' in reports.read_report(tmp_path, 'system', saved['report_id'])


def test_delivery_reads_qa_once_for_generation_and_once_for_publication(tmp_path, monkeypatch, converter):
    report = prepared_report(tmp_path)
    original = qa_store.read_inspection_qa
    reads = []

    def counted(*args, **kwargs):
        state = original(*args, **kwargs)
        reads.append(state['answer_version'])
        return state

    monkeypatch.setattr(qa_store, 'read_inspection_qa', counted)
    monkeypatch.setattr(inspection, 'read_inspection_qa', counted)
    saved = reports.save_delivery(tmp_path, [report], project_name='快照复用测试')
    assert reads == [report['basis']['answer_version']] * 2
    assert saved['saved']
    assert '附录A' in reports.read_report(tmp_path, 'expense', saved['report_id'])


def test_conversion_does_not_hold_workspace_publish_lock(tmp_path, monkeypatch, converter):
    import fcntl
    report = prepared_report(tmp_path)

    def unlocked_conversion(source, directory):
        lock_path = tmp_path / '.dy_superpowers' / 'reports' / 'publish.lock'
        with lock_path.open('a+') as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pytest.fail('Word/PDF 转换期间不应占用工作区全局发布锁')
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return converter(source, directory)

    monkeypatch.setattr(report_word, 'convert_word', unlocked_conversion)
    saved = reports.save_delivery(tmp_path, [report], project_name='转换锁测试')
    assert saved['saved'] and Path(tmp_path / saved['pdf_path']).is_file()


def test_different_modules_can_convert_before_either_is_published(tmp_path, monkeypatch, converter):
    items = [prepared_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    conversions = Barrier(2, timeout=30)

    def concurrent_conversion(source, directory):
        # 两模块必须同时到达转换阶段；超时只用于暴露意外串行或死锁。
        conversions.wait()
        return converter(source, directory)

    monkeypatch.setattr(report_word, 'convert_word', concurrent_conversion)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda report: reports.save_delivery(
            tmp_path, [report], project_name='并行保存测试'), items))
    assert {result['module'] for result in results} == {'expense', 'general-ledger'}
    assert len({result['word_path'] for result in results}) == 2
    for result in results:
        assert (tmp_path / result['pdf_path']).is_file()
        assert '附录B' in reports.read_report(tmp_path, result['module'], result['report_id'])
