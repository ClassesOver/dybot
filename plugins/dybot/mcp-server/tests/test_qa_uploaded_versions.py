"""上传附件的版本发布和内容保真回归。"""
from pathlib import Path
from copy import copy

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill

from dybot.superpowers.engine import qa_workbook, qa_store
from dybot.superpowers.engine.qa_templates import load_template


def source_book(path, title='自定义附件', value='用户上传内容'):
    book = Workbook()
    sheet = book.active
    sheet.title = title
    sheet.append(['应用名称', '说明', '链接'])
    sheet.append([value, '合并说明', None])
    sheet.merge_cells('B2:C2')
    sheet['A2'].font = Font(bold=True, color='FF112233')
    sheet['A2'].fill = PatternFill('solid', fgColor='FFABCDEF')
    sheet['A2'].hyperlink = 'https://example.org/app'
    sheet.row_dimensions[2].height = 32
    sheet.column_dimensions['A'].width = 44
    sheet.freeze_panes = 'A2'
    sheet.print_area = 'A1:C2'
    book.save(path)
    return path


def test_copy_uploaded_sheet_preserves_content_and_layout(tmp_path):
    source = source_book(tmp_path / 'source.xlsx')
    template = load_template('expense')
    destination = tmp_path / 'answers.xlsx'
    entry = dict(workbook_path=str(source), source_sheet='自定义附件', sheet='自定义附件',
                 attachment_id='附件一', question_ids=[template['questions'][0]['question_id']],
                 import_id='导入一', source_sha256=qa_store._file_digest(source), data_region='A1:C2')
    qa_workbook.build_workbook(destination, template, [], {'version_label': 'V001'}, uploaded_sheets=[entry])
    expected = qa_workbook.describe(load_workbook(source))[0]
    actual = next(p for p in qa_workbook.describe(load_workbook(destination)) if p['name'] == '自定义附件')
    # 合并占位格 C2 的默认字体不参与渲染；有效样式由 B2 决定。
    expected['styles'][1][2] = actual['styles'][1][2]
    assert actual == expected
    book = load_workbook(destination)
    assert book['_dy_attachments'].sheet_state == 'veryHidden'
    assert list(book['_dy_attachments'].values)[1][0:3] == ('附件一', template['questions'][0]['question_id'], '自定义附件')


def test_model_details_cannot_create_official_attachment(tmp_path):
    path = tmp_path / 'material.txt'
    path.write_text('上传原文', encoding='utf-8')
    template = load_template('expense')
    question = next(item for item in template['questions'] if '003｜角色分工清单' in item['attachment_names'])
    answer = dict(question_id=question['question_id'], answer='已确认',
                  expected_revision=None, research_complete=True,
                  attachments=[dict(reference=path.name, sha256=qa_store._file_digest(path), requirements=['说明'],
                                    details=[dict(sheet='003｜角色分工清单', rows=[{'返回调研清单': 1}])])])
    with pytest.raises(ValueError, match='上传|只读'):
        qa_store.commit_qa(tmp_path, 'expense', scope='测试院区', template_revision=template['revision'],
                           answers=[answer], batch_id='禁止模型附件', confirmed=True)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None


def import_case(root, title='自定义附件', value='用户上传内容', prior=None):
    from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
    template = load_template('expense')
    uploaded = import_upload(root, source_book(root / 'upload.xlsx', title, value), module='expense', mode='attachment_only')
    answers = [dict(question_id=template['questions'][0]['question_id'], answer='按上传清单安装',
                    research_complete=True, expected_revision=prior['records'][0]['revision'] if prior else None)]
    bindings = [dict(attachment_id=uploaded['attachments'][0]['attachment_id'],
                     question_ids=[answers[0]['question_id']], action='replace')]
    args = dict(scope='测试院区', scope_id=prior['scope_id'] if prior else None, answers=answers)
    card = prepare_confirmation(root, uploaded['import_id'], bindings, **args)
    return dict(**args, template_revision=template['revision'], import_id=uploaded['import_id'],
                attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'],
                confirmed=True, batch_id='上传批次')


def test_upload_publication_snapshot_export_and_retry(tmp_path):
    args = import_case(tmp_path)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None
    result = qa_store.commit_qa(tmp_path, 'expense', **args)
    version = Path(result['path']).parent
    assert (version / 'attachment-snapshot.json').is_file()
    assert (version / 'source-manifest.json').is_file()
    memory = qa_store._read_json(version / 'memory.json')
    assert memory['workbook_sha256'] == qa_store._file_digest(Path(result['path']))
    assert memory['attachment_bindings'][0]['source_sha256']
    assert load_workbook(result['path'])['自定义附件']['A2'].value == '用户上传内容'
    exported = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    assert Path(exported['path']).read_bytes() == Path(result['path']).read_bytes()
    retried = qa_store.commit_qa(tmp_path, 'expense', **{**args, 'batch_id': '网络重试另一批次'})
    assert retried['idempotent'] and retried['answer_version'] == result['answer_version']


def test_failed_publish_keeps_pointer_and_import(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_imports import load_import
    args = import_case(tmp_path)
    original = qa_workbook.build_workbook
    def fail(*args, **kwargs):
        raise OSError('模拟磁盘失败')
    monkeypatch.setattr(qa_workbook, 'build_workbook', fail)
    with pytest.raises(OSError, match='模拟'):
        qa_store.commit_qa(tmp_path, 'expense', **args)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None
    assert load_import(tmp_path, args['import_id'])
    monkeypatch.setattr(qa_workbook, 'build_workbook', original)
    assert qa_store.commit_qa(tmp_path, 'expense', **args)['stored']


def test_upload_changes_leave_old_version_and_preserve_on_answer_save(tmp_path):
    first = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    args = import_case(tmp_path, value='修订上传内容', prior=first)
    second = qa_store.commit_qa(tmp_path, 'expense', **{**args, 'batch_id': '第二版'})
    assert second['version_number'] == first['version_number'] + 1
    assert load_workbook(first['path'])['自定义附件']['A2'].value == '用户上传内容'
    assert load_workbook(second['path'])['自定义附件']['A2'].value == '修订上传内容'
    answer = dict(question_id=second['records'][0]['question_id'], answer='仅修订文字',
                  research_complete=True, expected_revision=second['records'][0]['revision'])
    third = qa_store.commit_qa(tmp_path, 'expense', scope='测试院区', template_revision=args['template_revision'],
                               answers=[answer], batch_id='文字版本', confirmed=True)
    assert load_workbook(third['path'])['自定义附件']['A2'].value == '修订上传内容'
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] == third['answer_version']


def test_mcp_upload_preview_confirm_and_save(tmp_path, monkeypatch):
    import server
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    path = source_book(tmp_path / '清单.xlsx')
    imported, error = server.execute_engine_tool('dy_research_answers_import', dict(trace_id='upload-test', path=str(path),
                                 module='expense', mode='attachment_only'), tmp_path)
    assert error is None
    template = load_template('expense')
    request = dict(trace_id='upload-test', module='expense', batch_id='MCP附件', confirmed=False,
                   scope='测试院区', template_revision=template['revision'], import_id=imported['import_id'],
                   answers=[dict(question_id=template['questions'][0]['question_id'], answer='使用上传清单',
                                 research_complete=True, expected_revision=None)],
                   attachment_bindings=[dict(attachment_id=imported['attachments'][0]['attachment_id'],
                                              question_ids=[template['questions'][0]['question_id']], action='replace')])
    card, error = server.execute_engine_tool('dy_research_answers_save', request, tmp_path)
    assert error is None and card['confirmation_digest']
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None
    saved, error = server.execute_engine_tool('dy_research_answers_save',
        {**request, 'confirmed': True, 'confirmation_digest': card['confirmation_digest']}, tmp_path)
    assert error is None and saved['stored']


@pytest.mark.parametrize('action', ['append', 'new_sheet', 'reject'])
def test_same_name_sheet_policy(tmp_path, action):
    from dybot.superpowers.engine.qa_imports import prepare_confirmation
    args = import_case(tmp_path, title='003｜角色分工清单')
    args['attachment_bindings'][0]['action'] = action
    if action == 'reject':
        with pytest.raises(ValueError, match='冲突'):
            prepare_confirmation(tmp_path, args['import_id'], args['attachment_bindings'],
                                 scope=args['scope'], scope_id=None, answers=args['answers'])
        return
    card = prepare_confirmation(tmp_path, args['import_id'], args['attachment_bindings'],
                                scope=args['scope'], scope_id=None, answers=args['answers'])
    args['confirmation_digest'] = card['confirmation_digest']
    result = qa_store.commit_qa(tmp_path, 'expense', **args)
    book = load_workbook(result['path'])
    assert '003｜角色分工清单' in book.sheetnames
    assert book['003｜角色分工清单_V001']['A2'].value == '用户上传内容'
    assert card['confirmation_card']['attachments'][0]['target_sheet'] == '003｜角色分工清单_V001'


@pytest.mark.parametrize('mutation', ['digest', 'answer', 'source'])
def test_changed_confirmation_or_upload_never_publishes(tmp_path, mutation):
    from dybot.superpowers.engine.qa_imports import load_import
    args = import_case(tmp_path)
    if mutation == 'digest':
        args['confirmation_digest'] = '0' * 64
    elif mutation == 'answer':
        args['answers'][0]['answer'] = '确认后更改'
    else:
        loaded = load_import(tmp_path, args['import_id'])
        loaded['source_path'].write_bytes(b'changed')
    with pytest.raises(ValueError, match='摘要'):
        qa_store.commit_qa(tmp_path, 'expense', **args)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None
    assert not list(tmp_path.glob('.dy_superpowers/modules/**/versions/*/manifest.json'))


def test_pointer_failure_retains_previous_version_and_import(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_imports import load_import
    first = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    args = {**import_case(tmp_path, value='候选新值', prior=first), 'batch_id': '失败第二版'}
    write = qa_store.atomic_write
    def fail_pointer(path, *args, **kwargs):
        if Path(path).name == 'current.json':
            raise OSError('模拟指针发布失败')
        return write(path, *args, **kwargs)
    monkeypatch.setattr(qa_store, 'atomic_write', fail_pointer)
    with pytest.raises(OSError, match='指针'):
        qa_store.commit_qa(tmp_path, 'expense', **args)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] == first['answer_version']
    assert len(list(tmp_path.glob('.dy_superpowers/modules/**/versions/*/manifest.json'))) == 1
    assert load_import(tmp_path, args['import_id'])


@pytest.mark.parametrize('target', ['answers.xlsx', 'attachment-snapshot.json', 'source-manifest.json'])
def test_published_artifact_tampering_is_detected(tmp_path, target):
    result = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    path = Path(result['path']).with_name(target)
    if target.endswith('.xlsx'):
        book = load_workbook(path)
        book['_dy_attachments']['B2'] = '篡改关联'
        book.save(path)
    else:
        path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='摘要'):
        qa_store.read_qa(tmp_path, 'expense')


def test_csv_and_multi_question_binding_publish_in_same_version(tmp_path):
    from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
    template = load_template('expense')
    path = tmp_path / '清单.csv'
    path.write_text('应用名称,数量\n上传应用,0\n', encoding='utf-8-sig')
    imported = import_upload(tmp_path, path, module='expense', mode='attachment_only')
    answers = [dict(question_id=q['question_id'], answer='按上传清单执行', research_complete=True,
                    expected_revision=None) for q in template['questions'][:2]]
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[a['question_id'] for a in answers], action='replace')]
    card = prepare_confirmation(tmp_path, imported['import_id'], bindings, scope='测试院区', scope_id=None, answers=answers)
    result = qa_store.commit_qa(tmp_path, 'expense', scope='测试院区', template_revision=template['revision'],
        answers=answers, batch_id='CSV确认', confirmed=True, import_id=imported['import_id'],
        attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])
    book = load_workbook(result['path'])
    assert list(book['清单'].values) == [('应用名称', '数量'), ('上传应用', '0')]
    assert [row[1] for row in list(book['_dy_attachments'].values)[1:]] == [a['question_id'] for a in answers]
    for q in template['questions'][:2]:
        assert book.worksheets[0].cell(q['row'], qa_workbook.answer_column(template)).value == '按上传清单执行'


def test_upload_dimension_styles_survive_cross_workbook_copy(tmp_path):
    source = source_book(tmp_path / 'dimensions.xlsx')
    book = load_workbook(source)
    sheet = book.active
    sheet.column_dimensions['A'].font = Font(bold=True, color='FFFF0000')
    sheet.row_dimensions[2].fill = PatternFill('solid', fgColor='FF00FF00')
    book.save(source)
    destination = tmp_path / 'output.xlsx'
    qa_workbook.build_workbook(destination, load_template('expense'), [], {'version_label': 'V001'},
        uploaded_sheets=[dict(workbook_path=str(source), source_sheet=sheet.title, sheet=sheet.title,
                              question_ids=['DY-EXP-01-1'], attachment_id='test', data_region='A2:C2',
                              source_sha256=qa_store._file_digest(source), import_id='test')])
    actual = load_workbook(destination)[sheet.title]
    assert copy(actual.column_dimensions['A'].font) == copy(sheet.column_dimensions['A'].font)
    assert copy(actual.row_dimensions[2].fill) == copy(sheet.row_dimensions[2].fill)


def test_uploaded_attachment_is_available_to_inspection(tmp_path, monkeypatch):
    from dybot.superpowers.engine.inspection_prepare import prepare_inspection
    monkeypatch.delenv('DB_NAME', raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)
    result = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    prepared = prepare_inspection(tmp_path, 'expense', result['scope_id'], 'test')
    item = prepared['items'][0]
    assert item['readiness'] == 'research_ready'
    assert item['attachments'] and item['detail_checks']
    assert any(check['expected_value'] == '用户上传内容' for check in item['detail_checks'])
    attachment = item['attachments'][0]
    assert qa_store._file_digest(tmp_path / attachment['reference']) == attachment['sha256']


def test_source_replacement_between_validation_and_copy_is_rejected(tmp_path, monkeypatch):
    from dybot.superpowers.engine.qa_imports import load_import
    args = import_case(tmp_path)
    source = load_import(tmp_path, args['import_id'])['workbook_path']
    build = qa_workbook.build_workbook
    def replace_before_copy(*positional, **keywords):
        source_book(source, value='校验后替换内容')
        return build(*positional, **keywords)
    monkeypatch.setattr(qa_workbook, 'build_workbook', replace_before_copy)
    with pytest.raises(ValueError, match='摘要'):
        qa_store.commit_qa(tmp_path, 'expense', **args)
    assert qa_store.read_qa(tmp_path, 'expense')['answer_version'] is None


def test_upload_receipt_retains_original_version_after_later_edits(tmp_path):
    from dybot.superpowers.engine import qa_save_control
    args = import_case(tmp_path)
    first = qa_store.commit_qa(tmp_path, 'expense', **args)
    answer = dict(question_id=first['records'][0]['question_id'], answer='后续文本',
                  research_complete=True, expected_revision=first['records'][0]['revision'])
    second = qa_store.commit_qa(tmp_path, 'expense', scope='测试院区', template_revision=args['template_revision'],
        answers=[answer], batch_id='后续批次', confirmed=True)
    replay = qa_store.commit_qa(tmp_path, 'expense', **args)
    receipt = qa_save_control._receipt(tmp_path, 'expense', qa_store._digest(args['batch_id'].encode()))
    assert replay['answer_version'] == first['answer_version'] != second['answer_version']
    assert receipt['answer_version'] == replay['answer_version']


def test_mapping_cannot_disagree_with_bindings_even_after_rehash(tmp_path):
    result = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    path = Path(result['path'])
    book = load_workbook(path)
    book['_dy_attachments']['B2'] = 'DY-EXP-01-2'
    book.save(path)
    baseline = qa_workbook.describe(load_workbook(path))
    snapshot_path = path.with_name('attachment-snapshot.json')
    snapshot = qa_store._read_json(snapshot_path)
    snapshot['mapping'] = next(page for page in baseline if page['name'] == '_dy_attachments')
    snapshot_path.write_text(qa_store._json(snapshot))
    memory_path = path.with_name('memory.json')
    memory = qa_store._read_json(memory_path)
    memory.update(workbook_sha256=qa_store._file_digest(path), attachment_snapshot_sha256=qa_store._file_digest(snapshot_path))
    memory_path.write_text(qa_store._json(memory))
    manifest_path = path.with_name('manifest.json')
    manifest = qa_store._open_envelope(manifest_path)
    manifest['baseline'] = baseline
    manifest['hashes'] = {name: qa_store._file_digest(path.with_name(name)) for name in manifest['hashes']}
    manifest_path.write_text(qa_store._json(qa_store._envelope(manifest)))
    pointer = path.parent.parent.parent / 'current.json'
    pointer.write_text(qa_store._json(dict(answer_version=result['answer_version'], manifest_sha256=qa_store._file_digest(manifest_path))))
    with pytest.raises(ValueError, match='映射|关联'):
        qa_store.read_qa(tmp_path, 'expense')


def test_uploaded_source_is_not_independent_inspection_evidence(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from dybot.superpowers.engine.qa_basis import answer_items, attachment_detail_checks
    from template_qa_helpers import make_report
    from test_template_inspection import validate
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    for key in ('APP_URL', 'APP_USER', 'APP_PASSWORD', 'DB_NAME', 'DY_ODOO_ENVIRONMENT'):
        monkeypatch.delenv(key, raising=False)
    state = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    projected = [answer for _, answer, _ in answer_items(state) if answer]
    report = make_report(tmp_path, state={**state, 'records': projected})
    record = report['records'][0]
    for check in attachment_detail_checks(projected[0]['attachments']):
        record['requirements'].append(dict(requirement_id=check['requirement_id'], text=check['text'],
            source_refs=[check['source_ref']], verification_target='document', result='通过',
            evidence_refs=record['evidence_refs']))
    assert validate(tmp_path, report)['valid']
    evidence = dict(kind='document', reference='upload.xlsx', sha256=qa_store._file_digest(tmp_path / 'upload.xlsx'),
                    observed_at=datetime.now(timezone.utc).isoformat())
    record['evidence_refs'] = [evidence]
    for requirement in record['requirements']:
        requirement['evidence_refs'] = [evidence]
    record['verified_at'] = datetime.now(timezone.utc).isoformat()
    assert not validate(tmp_path, report)['valid']
