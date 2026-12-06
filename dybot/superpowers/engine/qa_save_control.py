"""Cross-process research save control and cancellation state."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import os
import uuid

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

from . import qa_store as qa
from .storage import record_lock


# asyncio.to_thread 会复制上下文；宿主取消只影响该调用自己的工作线程。
cancel_signal = ContextVar('research_cancel_signal', default=None)


def _path(root, module, batch_id):
    qa.load_template(module)
    if not isinstance(batch_id, str) or not batch_id.strip():
        raise ValueError('保存批次不能为空')
    qa._safe_text(batch_id, '批次标识')
    key = qa._digest(batch_id.encode())
    return key, qa._path(root, '.dy_superpowers', 'research-saves', module, key + '.json')


def _load(path):
    return qa._open_envelope(path) if path.is_file() else None


@contextmanager
def _owner(path):
    """独立于短控制锁；进程退出时由内核释放，不用 PID/超时猜测。"""
    owner_path = path.with_suffix('.owner')
    if owner_path.is_symlink():
        raise ValueError('保存控制锁文件不能是符号链接')
    owner_path.touch(exist_ok=True)
    if owner_path.is_symlink():
        raise ValueError('保存控制锁文件不能是符号链接')
    with owner_path.open('a+b') as handle:
        try:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if os.name != 'nt' and not isinstance(exc, BlockingIOError):
                raise
            yield False
        else:
            try:
                yield True
            finally:
                if os.name == 'nt':
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _receipt(root, module, key):
    template = qa.load_template(module)
    for memory, _, _ in qa._states(qa._workspace(root), template, verify_workbook=False):
        if key in memory.get('batches', {}):
            return dict(answer_version=memory['batches'][key].get('answer_version', memory['answer_version']), scope_id=memory['scope_id'],
                        payload_hash=memory['batches'][key]['payload_hash'])
    path = qa._path(root, '.dy_superpowers', 'modules', module, 'qa', 'batches', key + '.json')
    if path.is_file():
        receipt = qa._open_envelope(path)
        return {field: receipt.get(field) for field in ('answer_version', 'scope_id', 'payload_hash')}
    return None


def _refresh(root, module, key, path, value, *, owned=False):
    receipt = _receipt(root, module, key)
    if receipt is not None and receipt.get('payload_hash') == value.get('payload_hash'):
        value.update(status='saved', answer_version=receipt['answer_version'], scope_id=receipt['scope_id'])
    elif value['status'] in ('running', 'cancel_requested'):
        if owned:
            value['status'] = 'interrupted'
        else:
            with _owner(path) as available:
                if available:
                    value['status'] = 'interrupted'
    elif value['status'] == 'saved':
        value['status'] = 'interrupted'
    return value


@contextmanager
def attempt(root, module, batch_id, draft_id=None):
    key, path = _path(root, module, batch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _owner(path) as available:
        if not available:
            raise ValueError('同一保存批次仍在执行，请先查询状态')
        with record_lock(path):
            prior = _load(path)
            if prior:
                prior = _refresh(root, module, key, path, prior, owned=True)
            if prior and prior['status'] == 'saved':
                if prior.get('draft_id') != draft_id:
                    raise ValueError('同一批次不能更换草稿')
                value = prior
            else:
                value = dict(module=module, batch_id=batch_id, attempt_id=uuid.uuid4().hex,
                             status='running', draft_id=draft_id, error=None)
                qa._write_envelope(path, value)
        yield key, value['attempt_id']


def state(root, module, batch_id):
    key, path = _path(root, module, batch_id)
    if not path.exists():
        return dict(module=module, batch_id=batch_id, status='unknown', attempt_id=None)
    with record_lock(path):
        value = _refresh(root, module, key, path, _load(path))
    return {k: v for k, v in value.items() if k != 'error'}


def request_cancel(root, module, batch_id, attempt_id):
    key, path = _path(root, module, batch_id)
    if not path.exists():
        raise ValueError('保存尝试不存在')
    with record_lock(path):
        value = _load(path)
        if not value or value['attempt_id'] != attempt_id:
            raise ValueError('保存尝试已变化，请先查询当前状态')
        value = _refresh(root, module, key, path, value)
        if value['status'] == 'running':
            value['status'] = 'cancel_requested'
            qa._write_envelope(path, value)
        return {k: v for k, v in value.items() if k != 'error'}


def check_cancel(root, module, key, attempt_id):
    signal = cancel_signal.get()
    if signal is not None and signal.is_set():
        raise qa.SaveCancelled('调研保存已取消，候选草稿已保留')
    path = qa._path(root, '.dy_superpowers', 'research-saves', module, key + '.json')
    with record_lock(path):
        value = _load(path)
        if value and value['attempt_id'] == attempt_id and value['status'] == 'cancel_requested':
            raise qa.SaveCancelled('调研保存已取消，候选草稿已保留')


def bind_payload(root, module, key, attempt_id, payload_hash):
    """收据必须证明本次候选，不以同名的历史批次证明新内容已保存。"""
    path = qa._path(root, '.dy_superpowers', 'research-saves', module, key + '.json')
    with record_lock(path):
        value = _load(path)
        if not value or value['attempt_id'] != attempt_id:
            raise ValueError('保存尝试已变化')
        if value.get('payload_hash') not in (None, payload_hash):
            raise ValueError('同一批次标识不能提交不同内容')
        if value.get('payload_hash') is None:
            value['payload_hash'] = payload_hash
            qa._write_envelope(path, value)


@contextmanager
def publishing(root, module, key, attempt_id):
    """取消和发布串行化；发布后的辅助状态写入失败不能撤销正式收据。"""
    path = qa._path(root, '.dy_superpowers', 'research-saves', module, key + '.json')
    with record_lock(path):
        value = _load(path)
        if not value or value['attempt_id'] != attempt_id:
            raise ValueError('保存尝试已变化')
        signal = cancel_signal.get()
        if value['status'] == 'cancel_requested' or (signal is not None and signal.is_set()):
            raise qa.SaveCancelled('调研保存已取消，候选草稿已保留')
        def write():
            try:
                qa._write_envelope(path, value)
            except OSError:
                pass  # 仅在正式收据原子写入后调用；状态查询从收据恢复。
        yield value, write


def finish(root, module, key, attempt_id, status, *, version=None, error=None):
    path = qa._path(root, '.dy_superpowers', 'research-saves', module, key + '.json')
    with record_lock(path):
        value = _load(path)
        if not value or value['attempt_id'] != attempt_id or value['status'] == 'saved':
            return
        value.update(status=status, answer_version=version, error=error)
        try:
            qa._write_envelope(path, value)
        except OSError:
            if status != 'saved':
                raise


def active_for_draft(root, module, draft_id):
    directory = qa._path(root, '.dy_superpowers', 'research-saves', module)
    if directory.exists():
        for path in directory.glob('*.json'):
            if path.is_symlink():
                continue
            with record_lock(path):
                value = _load(path)
                if value and value.get('draft_id') == draft_id:
                    with _owner(path) as available:
                        if not available:
                            return True
    return False
