"""上传别名导航和导出失败清理须保留正式版本与可回填性。"""
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_store, qa_workbook, report_appendices
from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
from dybot.superpowers.engine.qa_templates import load_template
from template_qa_helpers import make_report, save_answers


@pytest.fixture(autouse=True)
def isolated_trace_root(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


@pytest.mark.parametrize('action', ['append', 'new_sheet'])
@pytest.mark.parametrize('legacy', [False, True])
def test_uploaded_alias_returns_to_bound_question_in_export_and_appendices(tmp_path, monkeypatch, action, legacy):
    template = load_template('expense')
    name = '001｜公司清单'
    source = qa_workbook._source_workbook('expense')
    upload = Workbook()
    qa_workbook._copy_uploaded_sheet(source[name], upload, name)
    del upload['Sheet']
    path = tmp_path / 'upload.xlsx'
    upload.save(path)
    upload.close()
    source.close()
    imported = import_upload(tmp_path, path, module='expense', mode='attachment_only')
    item = next(item for item in imported['attachments'] if item['sheet'] == name)
    answers = [dict(question_id='DY-EXP-02-1', answer='按上传公司清单确认',
                    research_complete=False, expected_revision=None)]
    bindings = [dict(attachment_id=item['attachment_id'], question_ids=['DY-EXP-02-1'], action=action)]
    card = prepare_confirmation(tmp_path, imported['import_id'], bindings,
                                scope='甲院', scope_id=None, answers=answers)
    with monkeypatch.context() as before_fix:
        if legacy:
            before_fix.setattr(qa_workbook, '_repair_navigation_links', lambda *args, **kwargs: None)
        state = qa_store.commit_qa(tmp_path, 'expense', scope='甲院', answers=answers,
            template_revision=template['revision'], import_id=imported['import_id'],
            attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'],
            confirmed=True, batch_id='别名回归')
    formal = Path(state['path'])
    snapshots = {path: path.read_bytes() for path in formal.parent.iterdir() if path.is_file()}
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    report = make_report(tmp_path, state=state)
    alias = '001｜公司清单_V001'
    report['configuration_attachments'].extend([
        dict(sheet=alias, collection_status='incomplete', collection_reason='未取证'),
        dict(sheet=qa_workbook.MATERIALS_SHEET, collection_status='incomplete', collection_reason='未取证')])
    for entry in report['configuration_attachments']:
        entry['collection_reason'] = '未取证'
    for record in report['records']:
        record['reason'] = '待确认'
    built = report_appendices.build_appendices(tmp_path, 'expense', report, tmp_path / 'stage', '别名报告')
    outputs = [(Path(exported['path']), '调研清单'),
               (tmp_path / 'stage' / built['research_workbook'], '调研清单'),
               (tmp_path / 'stage' / built['configuration_workbook'], '巡检清单')]
    if not legacy:
        outputs.append((formal, '调研清单'))
    for path, main in outputs:
        book = load_workbook(path)
        try:
            link = book[alias]['A1'].hyperlink
            assert link.location == f"'{main}'!G8"
            assert link.target is None
            assert book[main]['G8'].hyperlink.location == "'001｜公司清单'!B1"
        finally:
            book.close()
    for pending in built['pending_registrations']:
        registry = tmp_path / pending['path']
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(pending['content'], encoding='utf-8')
    for path in (exported['path'], tmp_path / 'stage' / built['research_workbook']):
        parsed = qa_store.parse_qa_workbook(tmp_path, path)
        assert parsed['answers'] == []
        assert parsed['attachment_changes'] == []
    assert all(path.read_bytes() == data for path, data in snapshots.items())


@pytest.mark.parametrize('formal_version', [False, True])
@pytest.mark.parametrize('failure', ['before_registry', 'after_registry'])
def test_failed_export_removes_only_current_download_and_registration(tmp_path, monkeypatch, formal_version, failure):
    if formal_version:
        with monkeypatch.context() as before_fix:
            before_fix.setattr(qa_workbook, '_repair_navigation_links', lambda *args, **kwargs: None)
            state = save_answers(tmp_path, complete=False)
        formal = Path(state['path'])
        snapshots = {path: path.read_bytes() for path in formal.parent.iterdir() if path.is_file()}
    else:
        snapshots = {}
    previous = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    directory = Path(previous['path']).parent
    registry_directory = qa_store._base(tmp_path, 'expense') / 'exports'
    before_files = {path: path.read_bytes() for directory in (directory, registry_directory)
                    for path in directory.iterdir() if path.is_file()}
    original_write = qa_store.atomic_write
    def fail_registry(path, content):
        if path.parent == registry_directory:
            if failure == 'after_registry':
                original_write(path, content)
            raise OSError('模拟导出登记失败')
        return original_write(path, content)
    with monkeypatch.context() as failed:
        failed.setattr(qa_store, 'atomic_write', fail_registry)
        with pytest.raises(OSError, match='模拟导出登记失败'):
            qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    after_files = {path: path.read_bytes() for directory in (directory, registry_directory)
                   for path in directory.iterdir() if path.is_file()}
    assert set(after_files) == set(before_files)
    assert all(after_files[path] == data for path, data in before_files.items())
    assert all(path.read_bytes() == data for path, data in snapshots.items())
    retried = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    assert Path(retried['path']).name.endswith('_002.xlsx')
    parsed = qa_store.parse_qa_workbook(tmp_path, retried['path'])
    assert parsed['answers'] == []
    assert parsed['attachment_changes'] == []
