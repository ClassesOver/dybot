"""已发布上传不会从留存的旧快照重复迁移。"""
from pathlib import Path

import pytest

from dybot.superpowers.engine import qa_imports, qa_migrations, qa_store, qa_templates

from migration_helpers import historical_workbook

OLD = '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d'


def old_csv(root, monkeypatch):
    source = root / '旧上传.csv'
    source.write_text('项目,值\n当前配置,0\n', encoding='utf-8')
    template = qa_templates.load_template_revision('expense', OLD)
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda _: template)
        result = qa_imports.import_upload(root, source, module='expense', mode='attachment_only')
    return template, result


def bindings(imported):
    return [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                 question_ids=['DY-EXP-01-1'], action='new_sheet')]


def answers():
    return [dict(question_id='DY-EXP-01-1', answer='本期需要', research_complete=False,
                 expected_revision=None)]


def test_saved_migrated_import_is_not_rebuilt_from_retained_old_snapshot(tmp_path, monkeypatch):
    _, imported = old_csv(tmp_path, monkeypatch)
    old_dir = qa_imports.load_import(tmp_path, imported['import_id'])['directory']
    original = {p.name: p.read_bytes() for p in old_dir.iterdir()}
    first = qa_migrations.ensure_migrated(tmp_path, 'expense')
    rebuilt_id = first['import_migrations'][0]['import_id']
    rebuilt = qa_imports.load_import(tmp_path, rebuilt_id)['candidates']
    chosen = bindings(rebuilt)
    card = qa_imports.prepare_confirmation(tmp_path, rebuilt_id, chosen,
        scope='本期', scope_id=None, answers=answers())
    qa_store.commit_qa(tmp_path, 'expense', scope='本期',
        template_revision=qa_templates.load_template('expense')['revision'], answers=answers(),
        import_id=rebuilt_id, attachment_bindings=chosen, confirmation_digest=card['confirmation_digest'],
        batch_id='确认新版上传', confirmed=True)
    assert not (old_dir.parent / rebuilt_id).exists()
    second = qa_migrations.ensure_migrated(tmp_path, 'expense')
    assert second['import_migrations'] == [], second
    assert not (old_dir.parent / rebuilt_id).exists()
    assert original == {p.name: p.read_bytes() for p in old_dir.iterdir()}


def test_old_formal_batch_receipt_skips_retained_old_upload(tmp_path, monkeypatch):
    template, imported = old_csv(tmp_path, monkeypatch)
    uploaded = [dict(import_id=imported['import_id'], attachment_bindings=bindings(imported))]
    with monkeypatch.context() as patch:
        patch.setattr(qa_store.qa_workbook, '_source_workbook', lambda _: historical_workbook(template))
        for module in (qa_imports, qa_store, qa_templates):
            patch.setattr(module, 'load_template', lambda _: template)
        card = qa_imports.prepare_batch(tmp_path, 'expense', uploaded,
            scope='历史一期', scope_id=None, answers=answers())
        state = qa_store.commit_qa(tmp_path, 'expense', scope='历史一期',
            template_revision=OLD, answers=answers(), uploads=uploaded,
            upload_confirmation_digest=card['confirmation_digest'], batch_id='旧批量正式', confirmed=True)
    old_dir = qa_imports.load_import(tmp_path, imported['import_id'])['directory']
    assert Path(state['path']).is_file() and old_dir.is_dir()
    result = qa_migrations.ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] != 'blocked', result
    assert result['import_migrations'] == [], result
    assert old_dir.is_dir()
    current = qa_store.read_qa(tmp_path, 'expense')
    assert imported['import_id'] not in qa_store._read_json(Path(current['path']).with_name('memory.json'))['imports']


def test_unverifiable_old_import_does_not_block_other_imports(tmp_path, monkeypatch):
    _, first = old_csv(tmp_path, monkeypatch)
    source = tmp_path / '另一份旧上传.csv'
    source.write_text('项目,值\n另一项,1\n', encoding='utf-8')
    template = qa_templates.load_template_revision('expense', OLD)
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda _: template)
        second = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    broken_id, valid_id = sorted([first['import_id'], second['import_id']])
    migrate = qa_imports.migrate_import

    def migrate_with_missing_registration(workspace, import_id):
        if import_id == broken_id:
            raise qa_imports.ImportRegistrationError('QA 版本或登记文件缺失：manifest.json')
        return migrate(workspace, import_id)

    monkeypatch.setattr(qa_imports, 'migrate_import', migrate_with_missing_registration)
    result = qa_migrations.ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] == 'pending_confirmation'
    assert result['import_migration_errors'] == [dict(module='expense', import_id=broken_id,
        reason='QA 版本或登记文件缺失：manifest.json')]
    assert [item['source_import_id'] for item in result['import_migrations']] == [valid_id]
    assert qa_imports.load_import(tmp_path, broken_id)['manifest']['template_revision'] == OLD
    assert qa_imports.load_import(tmp_path, result['import_migrations'][0]['import_id'])['candidates']['can_write_confirmed'] is False


def test_import_write_failure_blocks_migration(tmp_path, monkeypatch):
    old_csv(tmp_path, monkeypatch)
    def fail_write(*args, **kwargs):
        raise OSError('写入失败')
    monkeypatch.setattr(qa_imports, 'migrate_import', fail_write)
    result = qa_migrations.ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] == 'blocked'
    assert result['blocking_reasons'][0]['reason'] == '写入失败'


@pytest.mark.parametrize('damage', ['missing', 'tampered'])
def test_invalid_historical_manifest_is_reported_and_other_import_migrates(tmp_path, monkeypatch, damage):
    template = qa_templates.load_template_revision('expense', OLD)
    with monkeypatch.context() as patch:
        patch.setattr(qa_store.qa_workbook, '_source_workbook', lambda _: historical_workbook(template))
        for module in (qa_imports, qa_store, qa_templates):
            patch.setattr(module, 'load_template', lambda _: template)
        saved = qa_store.commit_qa(tmp_path, 'expense', scope='历史一期', template_revision=OLD,
            answers=answers(), batch_id='历史答卷', confirmed=True)
        imported = qa_imports.import_upload(tmp_path, saved['path'], module='expense',
            scope_id=saved['scope_id'])
    version_dir = Path(saved['path']).parent
    (version_dir.parent.parent / 'current.json').unlink()
    manifest = version_dir / 'manifest.json'
    if damage == 'missing':
        manifest.unlink()
    else:
        manifest.write_text('{}', encoding='utf-8')
    _, valid = old_csv(tmp_path, monkeypatch)

    result = qa_migrations.ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] == 'pending_confirmation'
    assert result['import_migration_errors'][0]['import_id'] == imported['import_id']
    if damage == 'missing':
        assert 'manifest.json' in result['import_migration_errors'][0]['reason']
    assert [item['source_import_id'] for item in result['import_migrations']] == [valid['import_id']]
    assert qa_imports.load_import(tmp_path, imported['import_id'])['manifest']['template_revision'] == OLD
