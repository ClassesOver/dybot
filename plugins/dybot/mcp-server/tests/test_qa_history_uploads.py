"""历史模板和旧上传仅迁入候选，禁止复用旧确认。"""
from copy import deepcopy
import json

import pytest
from openpyxl import Workbook, load_workbook

from dybot.superpowers.engine import qa_templates, qa_imports, qa_workbook, qa_store

OLD = '69d483f0b1bd91fa2649927bb676402050455cb93cc4a8dcf648feb42de0b51d'
NINE = '7955790fc8c1c9a33fe1189cfebc932870f12c330247d83a5ec89449b2fb10f5'
GROUPED = 'dec6c4cdd436b37386a972088067f1c21f2f20c4b61804e73464874674652c9e'


def history(revision=OLD):
    return qa_templates.load_template_revision('expense', revision)


def raw_book(path, template, answer='旧回答'):
    book = Workbook()
    sheet = book.active
    sheet.title = '调研清单'
    for row in template['layout']['rows']:
        sheet.append(row)
    for col, header in enumerate(template['layout']['headers'], 1):
        sheet.cell(template['layout']['header_row'], col, header)
    sheet.cell(template['questions'][0]['row'], qa_workbook.answer_column(template), answer)
    book.save(path)
    return path


def historical_source(template):
    """历史登记须使用其自身表头，不能套用当前模板的附件列。"""
    book = Workbook()
    book.active.title = template['title']
    for row in template['layout']['rows']:
        book.active.append(row)
    for col, header in enumerate(template['layout']['headers'], 1):
        book.active.cell(template['layout']['header_row'], col, header)
    for attachment in template['attachments']:
        book.create_sheet(attachment['name']).append(attachment['headers'])
    return book


def test_history_is_separate_from_current_catalog_and_returns_copies():
    old = history()
    assert old['revision'] == OLD
    assert qa_templates.template_modules() == ('expense', 'general-ledger')
    old['questions'].clear()
    assert len(history()['questions']) == 36
    with pytest.raises(ValueError, match='未知.*修订'):
        history('unknown')


def test_fingerprints_and_layout_do_not_change_question_meaning():
    old = history()
    new = deepcopy(old)
    assert all(qa_templates.question_compatible(old, new, q['question_id']) for q in old['questions'])
    changed = deepcopy(old)
    changed['questions'][0]['row'] = 999
    changed['questions'][0]['reference_answer'] = '只改示例'
    changed['attachments'][0]['example_row_hashes'] = ['任意示例']
    changed['attachments'][0]['columns'] = [{'column': 99}]
    assert qa_templates.question_compatible(changed, new, old['questions'][0]['question_id'])
    for field in ('question', 'extraction_guide', 'config_item', 'config_path', 'attachment_instruction'):
        changed = deepcopy(old)
        changed['questions'][0][field] += '实质修改'
        assert not qa_templates.question_compatible(changed, new, old['questions'][0]['question_id'])
    changed = deepcopy(old)
    changed['questions'].append(deepcopy(changed['questions'][0]))
    assert not qa_templates.question_compatible(changed, new, old['questions'][0]['question_id'])


def test_unregistered_nine_column_excel_reads_historical_answer_column(tmp_path):
    template = history(NINE)
    path = raw_book(tmp_path / '九列.xlsx', template)
    raw = path.read_bytes()
    result = qa_imports.import_upload(tmp_path, path, module='expense')
    assert result['template_revision'] == qa_templates.load_template('expense')['revision']
    assert result['migration']['source_revision'] == NINE
    assert result['migration']['registration'] == 'unregistered'
    assert result['can_write_confirmed'] is False
    qid = template['questions'][0]['question_id']
    matching = [a for a in result['answers'] if a['question_id'] == qid]
    retained = [a for a in result['migration']['pending'] if a['question_id'] == qid]
    assert (matching or retained)[0]['answer'] == '旧回答'
    assert path.read_bytes() == raw


def test_grouped_questions_preserve_original_answer_without_guessing_split(tmp_path):
    template = history(GROUPED)
    path = raw_book(tmp_path / '归并.xlsx', template)
    result = qa_imports.import_upload(tmp_path, path, module='expense')
    assert result['answers'] == []
    assert result['migration']['pending'][0]['question_id'] == 'DY-EXP-01'
    assert result['migration']['pending'][0]['answer'] == '旧回答'
    assert result['migration']['pending'][0]['question'] == template['questions'][0]['question']


def test_unknown_structure_is_not_silently_parsed_as_latest(tmp_path):
    template = qa_templates.load_template('expense')
    path = raw_book(tmp_path / '未知.xlsx', template)
    book = load_workbook(path)
    book.active.cell(template['layout']['header_row'], 8, '不认识的列')
    book.save(path)
    with pytest.raises(ValueError, match='未知|歧义|无法.*匹配'):
        qa_imports.import_upload(tmp_path, path, module='expense')


def test_old_registered_upload_rejects_foreign_workspace_and_unknown_revision(tmp_path):
    template = history()
    path = raw_book(tmp_path / '伪造.xlsx', template)
    book = load_workbook(path)
    book.create_sheet(qa_workbook.META_SHEET)['A1'] = json.dumps({
        'module': 'expense', 'template_revision': OLD, 'workspace_id': '别的工作区'})
    book.save(path)
    with pytest.raises(ValueError, match='工作区|登记'):
        qa_imports.import_upload(tmp_path, path)


def test_registered_old_upload_uses_historical_registration(tmp_path, monkeypatch):
    old = history()
    with monkeypatch.context() as patch:
        patch.setattr(qa_store, 'load_template', lambda module: old)
        patch.setattr(qa_templates, 'load_template', lambda module: old)
        patch.setattr(qa_workbook, '_source_workbook', lambda module: historical_source(old))
        exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    path = exported['path']
    book = load_workbook(path)
    book.worksheets[0].cell(old['questions'][0]['row'], qa_workbook.answer_column(old), '修改后候选')
    book.save(path)
    result = qa_imports.import_upload(tmp_path, path)
    assert result['answers'][0]['answer'] == '修改后候选'
    assert result['migration']['registration'] == 'verified'
    assert result['migration']['source_revision'] == OLD


def test_historical_snapshot_never_rebuilds_using_current_source(tmp_path, monkeypatch):
    old = history()
    metadata = {'module': 'expense', 'template_revision': OLD}
    path = tmp_path / '历史正式.xlsx'
    monkeypatch.setattr(qa_workbook, '_source_workbook', lambda _: historical_source(old))
    baseline = qa_workbook.build_workbook(path, old, [], metadata)
    monkeypatch.setattr(qa_workbook, '_source_workbook', lambda *_: pytest.fail('不能加载当前底稿'))
    assert qa_workbook.verify_snapshot(path, old, [], metadata, registered_baseline=baseline) == baseline
    book = load_workbook(path)
    book.worksheets[0].cell(old['questions'][0]['row'], qa_workbook.answer_column(old), '与记忆冲突')
    book.save(path)
    bad_baseline = qa_workbook.describe(book)
    with pytest.raises(ValueError, match='记忆|答案'):
        qa_workbook.verify_snapshot(path, old, [], metadata, registered_baseline=bad_baseline)


def test_registered_historical_parser_returns_latest_candidates(tmp_path, monkeypatch):
    old = history()
    with monkeypatch.context() as patch:
        patch.setattr(qa_store, 'load_template', lambda module: old)
        patch.setattr(qa_templates, 'load_template', lambda module: old)
        patch.setattr(qa_workbook, '_source_workbook', lambda module: historical_source(old))
        exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(exported['path'])
    book.worksheets[0].cell(old['questions'][0]['row'], qa_workbook.answer_column(old), '旧下载修改')
    book.save(exported['path'])
    result = qa_store.parse_qa_workbook(tmp_path, exported['path'])
    assert result['template_revision'] == qa_templates.load_template('expense')['revision']
    assert result['answers'][0]['answer'] == '旧下载修改'
    assert result['migration']['source_revision'] == OLD


def test_migrate_import_rebuilds_csv_with_stable_sheet_and_preserves_stale_reference(tmp_path, monkeypatch):
    old = history()
    path = tmp_path / '人员清单.csv'
    path.write_text('姓名,值\n脱敏人员,0\n', encoding='utf-8')
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda module: old)
        imported = qa_imports.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    old_path = qa_imports.load_import(tmp_path, imported['import_id'])['directory']
    before = {p.name: p.read_bytes() for p in old_path.iterdir() if p.is_file()}
    result = qa_imports.migrate_import(tmp_path, imported['import_id'])
    assert result['import_id'] != imported['import_id']
    assert result['attachments'][0]['sheet'] == '人员清单'
    assert result['migration']['attachment_id_map'] == {
        imported['attachments'][0]['attachment_id']: result['attachments'][0]['attachment_id']}
    assert before == {p.name: p.read_bytes() for p in old_path.iterdir() if p.is_file()}
    assert qa_imports.migrate_import(tmp_path, imported['import_id'])['import_id'] == result['import_id']


@pytest.mark.parametrize('with_material', [False, True])
def test_migrated_upload_does_not_rebase_onto_newer_formal_answer(tmp_path, monkeypatch, with_material):
    old = history()
    current = qa_templates.load_template('expense')
    qid = current['questions'][0]['question_id']
    first = qa_store.commit_qa(tmp_path, 'expense', scope='本期', template_revision=current['revision'],
        answers=[dict(question_id=qid, answer='首次确认', research_complete=False, expected_revision=None)],
        batch_id='首次', confirmed=True)
    path = raw_book(tmp_path / '旧上传.xlsx', old, '上传中的修改')
    if with_material:
        book = load_workbook(path)
        book.create_sheet('随附清单').append(['名称', '实际值'])
        book.save(path)
        book.close()
    with monkeypatch.context() as patch:
        patch.setattr(qa_imports, 'load_template', lambda module: old)
        imported = qa_imports.import_upload(tmp_path, path, module='expense')
    previous = first['records'][0]['revision']
    qa_store.commit_qa(tmp_path, 'expense', scope='本期', scope_id=first['scope_id'], template_revision=current['revision'],
        answers=[dict(question_id=qid, answer='后来已确认', research_complete=False, expected_revision=previous)],
        batch_id='更新', confirmed=True)
    migrated = qa_imports.migrate_import(tmp_path, imported['import_id'])
    assert migrated['answers'][0]['expected_revision'] == previous
    assert qid in migrated['migration']['conflicts']
    preview = qa_imports.prepare_confirmation(tmp_path, migrated['import_id'], [], scope='本期',
        scope_id=first['scope_id'], answers=migrated['answers'])
    with pytest.raises(ValueError, match='修订|冲突'):
        qa_store.commit_qa(tmp_path, 'expense', scope='本期', scope_id=first['scope_id'],
            template_revision=current['revision'], answers=migrated['answers'], batch_id='旧上传不能覆盖',
            confirmed=True, import_id=migrated['import_id'], attachment_bindings=[],
            confirmation_digest=preview['confirmation_digest'])
    assert qa_store.read_qa(tmp_path, 'expense')['records'][0]['answer'] == '后来已确认'


def test_historical_attachment_requirements_must_match_memory(tmp_path, monkeypatch):
    old = history()
    qid = old['questions'][0]['question_id']
    records = [dict(question_id=qid, answer='已确认', research_complete=False, attachments=[{
        'reference': '材料.xlsx', 'sha256': 'a' * 64, 'requirements': ['原已确认材料要求']}])]
    metadata = {'module': 'expense', 'template_revision': OLD}
    path = tmp_path / '历史附件.xlsx'
    monkeypatch.setattr(qa_workbook, '_source_workbook', lambda _: historical_source(old))
    baseline = qa_workbook.build_workbook(path, old, records, metadata)
    records[0]['attachments'][0]['requirements'] = ['与工作簿不一致的新要求']
    with pytest.raises(ValueError, match='附件|记忆'):
        qa_workbook.verify_snapshot(path, old, records, metadata, registered_baseline=baseline)


def test_registered_grouped_excel_reads_legacy_revision_column(tmp_path):
    old = history(GROUPED)
    path = raw_book(tmp_path / '归并旧下载.xlsx', old, '原确认回答')
    book = load_workbook(path)
    header = old['layout']['header_row']
    column = len(old['layout']['headers']) + 1
    book.active.cell(header, column, '本轮补充或修订')
    book.active.cell(header, column + 1, '调研状态')
    export_id = 'a' * 32
    metadata = qa_store._metadata(tmp_path, old, None, None, export_id)
    book.create_sheet(qa_workbook.META_SHEET)['A1'] = json.dumps(metadata)
    book.create_sheet(qa_workbook.LINKS_SHEET).append(['sheet', 'row', 'question_id', 'reference', 'sha256'])
    book.create_sheet(qa_workbook.MATERIALS_SHEET).append(qa_workbook.MATERIAL_HEADERS)
    book.save(path)
    baseline = qa_workbook.describe(book)
    registry = qa_store._base(tmp_path, 'expense') / 'exports' / (export_id + '.json')
    registry.parent.mkdir(parents=True)
    registry.write_text(qa_store._json(qa_store._envelope(dict(metadata=metadata, baseline=baseline,
        revisions={}, completeness={}, scope=None))), encoding='utf-8')
    book.active.cell(old['questions'][0]['row'], column, '本轮旧版修改')
    book.save(path)
    result = qa_imports.import_upload(tmp_path, path, module='expense')
    assert result['migration']['pending'][0]['answer'] == '本轮旧版修改'


@pytest.mark.parametrize('revision', [NINE, GROUPED])
def test_real_older_formal_snapshot_migrates_without_latest_layout(tmp_path, revision):
    from dybot.superpowers.engine.qa_migrations import ensure_migrated
    old = history(revision)
    scope = '历史院/一期'
    sid = qa_store._digest(scope.encode())[:16]
    version = 'b' * 32
    directory = qa_store._scope_dir(tmp_path, 'expense', sid, revision) / 'versions' / version
    directory.mkdir(parents=True)
    qid = old['questions'][0]['question_id']
    record = dict(question_id=qid, answer='旧正式已确认', research_complete=False, revision='c' * 64,
                  confirmed_at='2026-10-01T00:00:00+00:00', confirmed_by='原确认人', attachments=[{
                      'reference': '历史材料.xlsx', 'sha256': 'd' * 64, 'requirements': ['原材料要求']}])
    memory = dict(module='expense', template_revision=revision, scope=scope, scope_id=sid,
                  answer_version=version, records=[record], batches={})
    metadata = qa_store._metadata(tmp_path, old, sid, version, 'version-' + version)
    path = raw_book(directory / 'answers.xlsx', old, record['answer'])
    book = load_workbook(path)
    book.active.cell(old['questions'][0]['row'], qa_workbook.answer_column(old), record['answer'])
    if '状态' in old['layout']['headers']:
        book.active.cell(old['questions'][0]['row'], qa_workbook.status_column(old), '部分完成')
    book.create_sheet(qa_workbook.META_SHEET)['A1'] = json.dumps(metadata)
    links = book.create_sheet(qa_workbook.LINKS_SHEET)
    links.append(['sheet', 'row', 'question_id', 'reference', 'sha256'])
    links.append([qa_workbook.MATERIALS_SHEET, 2, qid, '历史材料.xlsx', 'd' * 64])
    materials = book.create_sheet(qa_workbook.MATERIALS_SHEET)
    materials.append(qa_workbook.MATERIAL_HEADERS)
    materials.append([old['questions'][0]['config_item'], old['questions'][0]['question'], '历史材料.xlsx', '原材料要求'])
    book.save(path)
    baseline = qa_workbook.describe(book)
    (directory / 'memory.json').write_text(qa_store._json(memory), encoding='utf-8')
    (directory / 'memory.md').write_text('历史记忆原文', encoding='utf-8')
    manifest = dict(metadata=metadata, baseline=baseline, revisions={qid: record['revision']},
        completeness={qid: False}, hashes={name: qa_store._file_digest(directory / name)
                                         for name in ('memory.json', 'memory.md', 'answers.xlsx')})
    manifest_path = directory / 'manifest.json'
    manifest_path.write_text(qa_store._json(qa_store._envelope(manifest)), encoding='utf-8')
    pointer = directory.parent.parent / 'current.json'
    pointer.write_text(qa_store._json(dict(answer_version=version, manifest_sha256=qa_store._file_digest(manifest_path))), encoding='utf-8')
    before = {p: p.read_bytes() for p in directory.iterdir()}
    result = ensure_migrated(tmp_path, 'expense')
    assert result['migration_status'] == 'pending_confirmation', result
    current = qa_store.read_qa(tmp_path, 'expense')
    assert current['migration_candidates'][0]['record'] == record
    assert current['migration_candidates'][0]['question'] == old['questions'][0]
    assert current['template_revision'] == qa_templates.load_template('expense')['revision']
    assert all(p.read_bytes() == raw for p, raw in before.items())
