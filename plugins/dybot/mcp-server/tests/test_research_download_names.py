"""下载日序号独立于答卷版本、范围和首次保存时间。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest

from dybot.superpowers.engine import qa_store
from template_qa_helpers import save_answers


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        value = datetime.fromisoformat('2026-11-06T15:59:59+00:00')

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz)

    monkeypatch.setattr(qa_store, 'datetime', Clock)
    return Clock


@pytest.mark.parametrize(('module', 'title'), [
    ('general-ledger', '总账调研清单'), ('expense', '费用调研清单'),
])
def test_blank_download_uses_shanghai_date_and_resets_after_midnight(tmp_path, clock, module, title):
    first = qa_store.export_qa(tmp_path, module, confirmed=True)
    content = Path(first['path']).read_bytes()
    assert Path(first['path']).name == f'{title}_20261106_001.xlsx'
    second = qa_store.export_qa(tmp_path, module, confirmed=True)
    assert Path(second['path']).name == f'{title}_20261106_002.xlsx'
    clock.value = datetime.fromisoformat('2026-11-06T16:00:00+00:00')
    third = qa_store.export_qa(tmp_path, module, confirmed=True)
    assert Path(third['path']).name == f'{title}_20261107_001.xlsx'
    assert Path(first['path']).read_bytes() == content


def test_blank_and_published_versions_share_download_sequence(tmp_path, clock):
    blank = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    first = save_answers(tmp_path, complete=False, answer='首版答案')
    download = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    second = save_answers(tmp_path, complete=False, answer='修改答案')
    revised = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    assert [Path(result['path']).name for result in (blank, download, revised)] == [
        f'费用调研清单_20261106_{serial:03d}.xlsx' for serial in range(1, 4)]
    assert Path(download['path']).read_bytes() == Path(first['path']).read_bytes()
    assert Path(revised['path']).read_bytes() == Path(second['path']).read_bytes()
    assert download['version_number'] == 1 and revised['version_number'] == 2
    assert download['version_created_at'] == first['version_created_at']
    clock.value = datetime.fromisoformat('2026-11-07T16:00:00+00:00')
    later = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    assert Path(later['path']).name == '费用调研清单_20261108_001.xlsx'
    assert later['version_label'] == revised['version_label']
    assert Path(later['path']).read_bytes() == Path(second['path']).read_bytes()


def test_different_scopes_share_module_sequence(tmp_path, clock):
    one = save_answers(tmp_path, scope='甲公司', complete=False)
    two = save_answers(tmp_path, scope='乙公司', complete=False)
    downloads = qa_store.export_qa(tmp_path, 'expense', confirmed=True)['files']
    assert {Path(result['path']).name for result in downloads} == {
        '费用调研清单_20261106_001.xlsx', '费用调研清单_20261106_002.xlsx'}
    assert {result['scope_id'] for result in downloads} == {one['scope_id'], two['scope_id']}


def test_concurrent_downloads_allocate_distinct_daily_sequence(tmp_path, clock):
    first = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    content = Path(first['path']).read_bytes()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: qa_store.export_qa(tmp_path, 'expense', confirmed=True), range(3)))
    assert {Path(result['path']).name for result in results} == {
        f'费用调研清单_20261106_{serial:03d}.xlsx' for serial in range(2, 5)}
    assert Path(first['path']).read_bytes() == content


def test_daily_sequence_extends_beyond_999_and_preserves_old_names(tmp_path, clock):
    directory = tmp_path / '.dy_superpowers/research/expense'
    directory.mkdir(parents=True)
    previous = directory / '费用调研清单_20261106_999.xlsx'
    legacy = directory / '费用调研清单_V000_20261106_235959_001.xlsx'
    previous.write_bytes(b'previous-download')
    legacy.write_bytes(b'legacy-download')
    result = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    assert Path(result['path']).name == '费用调研清单_20261106_1000.xlsx'
    assert previous.read_bytes() == b'previous-download'
    assert legacy.read_bytes() == b'legacy-download'


def test_modules_have_independent_daily_sequences(tmp_path, clock):
    for module, title in [('expense', '费用调研清单'), ('general-ledger', '总账调研清单')]:
        result = qa_store.export_qa(tmp_path, module, confirmed=True)
        assert Path(result['path']).name == f'{title}_20261106_001.xlsx'
