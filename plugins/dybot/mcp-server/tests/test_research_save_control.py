"""保存取消、原子发布和收据恢复；屏障控制竞争，不依赖长 sleep。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import multiprocessing

import pytest
import server
from dybot.superpowers.engine import qa_store, qa_workbook
from dybot.superpowers.engine.qa_templates import load_template
from template_qa_helpers import save_answers


@pytest.fixture(autouse=True)
def isolated_trace(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def _hold_attempt(root, ready):
    from dybot.superpowers.engine import qa_save_control
    with qa_save_control.attempt(root, 'expense', '控制批次'):
        ready.set()
        Event().wait(30)


def test_process_exit_is_detected_by_owner_lock_and_retry_is_safe(tmp_path):
    context = multiprocessing.get_context('fork')
    ready = context.Event()
    process = context.Process(target=_hold_attempt, args=(tmp_path, ready))
    process.start()
    try:
        assert ready.wait(10)
        assert control(tmp_path)['status'] == 'running'
    finally:
        process.terminate()
        process.join(10)
    assert control(tmp_path)['status'] == 'interrupted'
    assert save(tmp_path)[1] is None


def test_failure_writing_state_after_publication_recovers_receipt(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_save_control
    original = qa_save_control._write
    def fail_success(path, value):
        if value['status'] == 'saved':
            raise OSError('模拟发布后状态写入失败')
        return original(path, value)
    monkeypatch.setattr(qa_save_control, '_write', fail_success)
    result, error = save(tmp_path)
    assert error is None, error
    assert result['answer_version']
    assert control(tmp_path)['status'] == 'saved'


def test_duplicate_workers_do_not_share_attempt(tmp_path):
    from dybot.superpowers.engine import qa_save_control
    with qa_save_control.attempt(tmp_path, 'expense', '控制批次'):
        result, error = save(tmp_path)
        assert result is None and error and '执行' in error['message']


def test_cancelled_no_change_batch_does_not_publish_receipt(tmp_path, monkeypatch):
    from dybot.superpowers.engine import qa_save_control
    assert save(tmp_path)[1] is None
    original = qa_save_control.publishing
    def cancel_before_gate(root, module, key, attempt_id):
        qa_save_control.request_cancel(root, module, '新批次', attempt_id)
        return original(root, module, key, attempt_id)
    monkeypatch.setattr(qa_save_control, 'publishing', cancel_before_gate)
    template = load_template('expense')
    current = qa_store.read_qa(tmp_path, 'expense')
    result, error = server.execute_engine_tool('dy_research_answers_save', dict(trace_id='no-change', module='expense',
        scope='当前项目', template_revision=template['revision'], batch_id='新批次', confirmed=True,
        answers=[dict(question_id=current['records'][0]['question_id'], answer=current['records'][0]['answer'],
                      research_complete=False, expected_revision=current['records'][0]['revision'])]), tmp_path)
    assert error is None and result['status'] == 'cancelled'
    assert control(tmp_path, batch='新批次')['status'] == 'cancelled'


def save(root, batch='控制批次'):
    t = load_template('expense')
    return server.execute_engine_tool('dy_research_answers_save', dict(trace_id='control-save', module='expense',
        scope='当前项目', template_revision=t['revision'], batch_id=batch, confirmed=True,
        answers=[dict(question_id=t['questions'][0]['question_id'], answer='本期启用移动报销',
                      research_complete=False, expected_revision=None)]), root)


def control(root, action='status', batch='控制批次', **extra):
    result, error = server.execute_engine_tool('dy_research_save_control', dict(trace_id='control-state',
        module='expense', batch_id=batch, action=action, **extra), root)
    assert error is None, error
    return result


def test_unknown_batch_is_not_failed_or_cancelled(tmp_path):
    result = control(tmp_path)
    assert result['status'] == 'unknown' and result['attempt_id'] is None
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []


def test_save_stages_use_local_trace_without_attachment_rows(tmp_path):
    import json
    assert save(tmp_path)[1] is None
    events = [json.loads(line) for path in (tmp_path / 'codex').rglob('*.jsonl')
              for line in path.read_text().splitlines()]
    stages = {event['stage'] for event in events if event.get('event') == 'research.save.stage'}
    assert {'lock_wait', 'read', 'attachments', 'workbook', 'verify', 'publish'} <= stages
    assert all(event['duration_ms'] >= 0 for event in events if event.get('event') == 'research.save.stage')


def test_cancel_during_generation_prevents_publication(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    original = qa_workbook.build_workbook
    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)
    monkeypatch.setattr(qa_workbook, 'build_workbook', blocked)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(save, tmp_path)
        try:
            assert entered.wait(10)
            state = control(tmp_path)
            assert state['status'] == 'running'
            cancelled = control(tmp_path, action='cancel', attempt_id=state['attempt_id'])
            assert cancelled['status'] == 'cancel_requested'
        finally:
            release.set()
        result, error = future.result(timeout=20)
    assert error is None and result['status'] == 'cancelled'
    assert control(tmp_path)['status'] == 'cancelled'
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []


def test_cancel_while_waiting_for_publication_lock(tmp_path):
    with ThreadPoolExecutor() as pool:
        with qa_store.publication_lock(tmp_path, 'expense'):
            future = pool.submit(save, tmp_path)
            # 状态文件出现后即可取消，控制调用不应等模块锁。
            from time import monotonic
            deadline = monotonic() + 5
            state = control(tmp_path)
            while state['attempt_id'] is None and monotonic() < deadline:
                Event().wait(.01)
                state = control(tmp_path)
            assert state['attempt_id']
            control(tmp_path, action='cancel', attempt_id=state['attempt_id'])
            result, error = future.result(timeout=5)
            assert error is None and result['status'] == 'cancelled'
    assert qa_store.read_qa(tmp_path, 'expense')['records'] == []


def test_published_batch_cannot_be_reported_cancelled_and_replay_is_idempotent(tmp_path):
    saved, error = save(tmp_path)
    assert error is None, error
    status = control(tmp_path)
    assert status['status'] == 'saved'
    assert control(tmp_path, action='cancel', attempt_id=status['attempt_id'])['status'] == 'saved'
    replay, error = save(tmp_path)
    assert error is None and replay['idempotent']
    assert replay['answer_version'] == saved['answer_version']


def test_control_checks_published_files_without_rebuilding_workbook(tmp_path, monkeypatch):
    assert save(tmp_path)[1] is None
    monkeypatch.setattr(qa_workbook, '_make_book', lambda *a: pytest.fail('取消控制不能重建工作簿'))
    state = control(tmp_path)
    assert state['status'] == 'saved'
    assert control(tmp_path, action='cancel', attempt_id=state['attempt_id'])['status'] == 'saved'


def test_stale_cancel_does_not_target_new_attempt(tmp_path, monkeypatch):
    original = qa_workbook.build_workbook
    def failed(*a, **k):
        raise ValueError('模拟生成失败')
    monkeypatch.setattr(qa_workbook, 'build_workbook', failed)
    assert save(tmp_path)[1]
    first = control(tmp_path)
    monkeypatch.setattr(qa_workbook, 'build_workbook', original)
    assert save(tmp_path)[1] is None
    second = control(tmp_path)
    assert first['attempt_id'] != second['attempt_id']
    result, error = server.execute_engine_tool('dy_research_save_control', dict(trace_id='old-cancel',
        module='expense', batch_id='控制批次', action='cancel', attempt_id=first['attempt_id']), tmp_path)
    assert result is None and error and '尝试' in error['message']


def test_snapshot_optimization_keeps_verification_and_reduces_builds(tmp_path, monkeypatch):
    calls = []
    original = qa_workbook._make_book
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(qa_workbook, '_make_book', counted)
    template = load_template('expense')
    qid = template['questions'][0]['question_id']
    def commit(answer, batch, revision):
        return qa_store.commit_qa(tmp_path, 'expense', scope='当前项目', template_revision=template['revision'],
            answers=[dict(question_id=qid, answer=answer, research_complete=False, expected_revision=revision)],
            batch_id=batch, confirmed=True)
    saved = commit('业务答案', '初次', None)
    assert len(calls) == 2  # 一次生成，一次独立语义核验。
    calls.clear()
    commit('修订后的业务答案', '更新', saved['records'][0]['revision'])
    assert len(calls) == 3  # 旧快照核验、新建、独立新快照核验。
    from pathlib import Path
    file = Path(saved['path']).with_name('memory.json')
    file.write_text(file.read_text() + '被修改')
    # 直接读取旧版仍必须拒绝摘要变化，不能用性能缓存放过。
    with pytest.raises(ValueError):
        qa_store._snapshot(tmp_path, load_template('expense'), saved['scope_id'], version=saved['answer_version'])
