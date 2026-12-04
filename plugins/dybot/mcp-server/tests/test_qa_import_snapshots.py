"""上传材料快照只生成候选，确认摘要锁定用户选择。"""
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from dybot.superpowers.engine import qa_workbook
from dybot.superpowers.engine.qa_templates import load_template


def _api():
    from dybot.superpowers.engine import qa_imports
    return qa_imports


def _upload(tmp_path, name='清单.xlsx'):
    book = Workbook()
    sheet = book.active
    sheet.title = '应用清单'
    sheet.append(['question_id', '应用名称', '链接'])
    sheet.append(['DY-EXP-01-1', 'mobile_expense', '说明'])
    sheet['B2'].font = Font(bold=True, color='FF0000')
    sheet['C2'].hyperlink = 'https://example.org/app'
    sheet.merge_cells('A4:C4')
    sheet['A4'] = '合并备注'
    sheet.freeze_panes = 'B2'
    sheet.print_area = 'A1:C4'
    sheet.row_dimensions[2].height = 32
    sheet.column_dimensions['B'].width = 30
    path = tmp_path / name
    book.save(path)
    return path


def test_attachment_snapshot_preserves_original_and_all_semantics(tmp_path):
    path = _upload(tmp_path)
    result = _api().import_upload(tmp_path, path, module='expense', mode='attachment_only')
    loaded = _api().load_import(tmp_path, result['import_id'])
    assert loaded['source_path'].read_bytes() == path.read_bytes()
    assert loaded['normalized']['sheets'] == qa_workbook.describe(load_workbook(path))
    assert result['answers'] == [] and result['can_write_confirmed'] is False
    attachment = result['attachments'][0]
    assert attachment['candidate_question_ids'][0] == 'DY-EXP-01-1'
    assert attachment['sheet'] == '应用清单'
    assert result['candidate_bindings'][0]['match_fields']
    assert not (tmp_path / '.dy_superpowers/modules').exists()


def test_csv_snapshot_keeps_raw_file_and_literal_cells(tmp_path):
    path = tmp_path / '上传.csv'
    path.write_text('question_id,应用名称\nDY-EXP-01-1,=恶意公式\n', encoding='utf-8-sig')
    result = _api().import_upload(tmp_path, path, module='expense', mode='attachment_only')
    loaded = _api().load_import(tmp_path, result['import_id'])
    assert loaded['source_path'].read_bytes() == path.read_bytes()
    book = load_workbook(loaded['workbook_path'])
    assert book.active['B2'].value == '=恶意公式'
    assert book.active['B2'].data_type == 's'


def test_full_workbook_extracts_fixed_question_ids_and_attachment_pages(tmp_path):
    template = load_template('expense')
    book = qa_workbook._source_workbook('expense')
    book.worksheets[0].cell(template['questions'][0]['row'], qa_workbook.answer_column(template), '需要移动报销')
    path = tmp_path / '答卷.xlsx'
    book.save(path)
    result = _api().import_upload(tmp_path, path, module='expense')
    assert result['answers'][0]['question_id'] == 'DY-EXP-01-1'
    assert result['answers'][0]['answer'] == '需要移动报销'
    assert result['attachments'][0]['sheet'] == template['attachments'][0]['name']


def test_full_workbook_import_preserves_completion_for_unchanged_answers(tmp_path):
    from dybot.superpowers.engine.qa_imports import import_upload
    from dybot.superpowers.engine.qa_store import commit_qa, export_qa

    template = load_template('general-ledger')
    question = template['questions'][0]
    saved = commit_qa(tmp_path, 'general-ledger', scope='甲院',
        template_revision=template['revision'], confirmed=True, batch_id='import-completion-base',
        answers=[dict(question_id=question['question_id'], answer='需要启用预算会计应用',
                      research_complete=True, expected_revision=None)])
    exported = export_qa(tmp_path, 'general-ledger', scope_id=saved['scope_id'], confirmed=True)

    unchanged = import_upload(tmp_path, exported['path'], module='general-ledger',
                              scope_id=saved['scope_id'], mode='full_workbook')
    assert unchanged['answers'][0]['research_complete'] is True
    resaved = commit_qa(tmp_path, 'general-ledger', scope='甲院', scope_id=saved['scope_id'],
        template_revision=template['revision'], confirmed=True, batch_id='import-completion-resave',
        answers=unchanged['answers'])
    assert resaved['records'][0]['research_complete'] is True

    book = load_workbook(exported['path'])
    book.active.cell(question['row'], qa_workbook.answer_column(template), '本轮修改后的答案')
    changed_path = tmp_path / 'changed-answer.xlsx'
    book.save(changed_path)
    book.close()
    changed = import_upload(tmp_path, changed_path, module='general-ledger',
                            scope_id=saved['scope_id'], mode='full_workbook')
    candidate = next(item for item in changed['answers'] if item['question_id'] == question['question_id'])
    assert candidate['research_complete'] is False


def test_context_produces_multiple_candidates_without_bindings(tmp_path):
    path = tmp_path / '未知.csv'
    path.write_text('名称,值\n任意,123\n', encoding='utf-8')
    result = _api().import_upload(tmp_path, path, module='expense', mode='attachment_only',
        context={'answered_question_ids': ['DY-EXP-01-1', 'DY-EXP-01-2']})
    assert result['attachments'][0]['candidate_question_ids'][:2] == ['DY-EXP-01-1', 'DY-EXP-01-2']
    assert 'attachment_bindings' not in result
    assert result['can_write_confirmed'] is False


def test_import_is_idempotent_and_snapshot_tampering_is_rejected(tmp_path):
    path = _upload(tmp_path)
    api = _api()
    first = api.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    second = api.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    assert first['import_id'] == second['import_id']
    loaded = api.load_import(tmp_path, first['import_id'])
    loaded['source_path'].write_bytes('被替换'.encode())
    with pytest.raises(ValueError, match='摘要'):
        api.load_import(tmp_path, first['import_id'])


def test_confirmation_digest_locks_answers_bindings_and_scope(tmp_path):
    api = _api()
    imported = api.import_upload(tmp_path, _upload(tmp_path), module='expense', mode='attachment_only')
    bindings = [{'attachment_id': imported['attachments'][0]['attachment_id'],
                 'question_ids': ['DY-EXP-01-1'], 'action': 'new_sheet'}]
    kwargs = dict(scope='甲院', scope_id=None, answers=[])
    card = api.prepare_confirmation(tmp_path, imported['import_id'], bindings, **kwargs)
    assert card['confirmation_digest'] == api.prepare_confirmation(tmp_path, imported['import_id'], bindings, **kwargs)['confirmation_digest']
    assert card['confirmation_digest'] != api.prepare_confirmation(tmp_path, imported['import_id'], bindings, **{**kwargs, 'scope': '乙院'})['confirmation_digest']
    assert card['confirmation_card']['attachments'][0]['preview']
    assert card['attachment_bindings'] == bindings
    with pytest.raises(ValueError, match='问题'):
        api.prepare_confirmation(tmp_path, imported['import_id'], [{**bindings[0], 'question_ids': []}], **kwargs)


def test_source_can_disappear_after_import_but_normalized_tampering_fails(tmp_path):
    api = _api()
    source = _upload(tmp_path)
    imported = api.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    source.unlink()
    loaded = api.load_import(tmp_path, imported['import_id'])
    path = loaded['directory'] / 'normalized.json'
    path.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='摘要'):
        api.load_import(tmp_path, imported['import_id'])


def test_confirmation_rejects_stale_version(tmp_path):
    from dybot.superpowers.engine.qa_store import commit_qa
    api = _api()
    imported = api.import_upload(tmp_path, _upload(tmp_path), module='expense', mode='attachment_only')
    commit_qa(tmp_path, 'expense', scope='甲院', template_revision=load_template('expense')['revision'],
        answers=[{'question_id': 'DY-EXP-01-1', 'answer': '确认需要', 'research_complete': True,
                  'expected_revision': None}], batch_id='并发保存', confirmed=True)
    with pytest.raises(ValueError, match='已变化'):
        api.prepare_confirmation(tmp_path, imported['import_id'], [], scope='甲院', scope_id=None, answers=[])


def test_manifest_describes_headers_regions_and_snapshot_checks(tmp_path):
    api = _api()
    imported = api.import_upload(tmp_path, _upload(tmp_path), module='expense', mode='attachment_only')
    page = api.load_import(tmp_path, imported['import_id'])['manifest']['sheets'][0]
    assert page['headers'] == ['question_id', '应用名称', '链接']
    assert page['data_region'] == 'A2:C4'
    assert page['snapshot_sha256']


def test_conflicting_fixed_question_ids_are_shown(tmp_path):
    api = _api()
    path = _upload(tmp_path)
    book = load_workbook(path)
    book.active['A3'] = 'DY-GL-99-9'
    book.save(path)
    imported = api.import_upload(tmp_path, path, module='expense', mode='attachment_only')
    assert any('DY-GL-99-9' in conflict for conflict in imported['attachments'][0]['conflicts'])


def test_header_only_csv_reports_zero_data_rows(tmp_path):
    source = tmp_path / '空清单.csv'
    source.write_text('名称,应用\n', encoding='utf-8')
    result = _api().import_upload(tmp_path, source, module='expense', mode='attachment_only')
    assert result['attachments'][0]['row_count'] == 0


def test_duplicate_attachment_contents_are_shown_on_confirmation(tmp_path):
    source = _upload(tmp_path)
    book = load_workbook(source)
    book.copy_worksheet(book.active).title = '另一份相同清单'
    book.save(source)
    result = _api().import_upload(tmp_path, source, module='expense', mode='attachment_only')
    assert all(any('重复' in conflict for conflict in item['conflicts']) for item in result['attachments'])


def test_system_material_page_is_not_an_attachment_candidate(tmp_path):
    source = _upload(tmp_path)
    book = load_workbook(source)
    book.create_sheet(qa_workbook.MATERIALS_SHEET).append(['系统生成内容'])
    book.save(source)
    result = _api().import_upload(tmp_path, source, module='expense', mode='attachment_only')
    assert [item['sheet'] for item in result['attachments']] == ['应用清单']


def test_confirmation_previews_target_name_and_rejects_sheet_conflict(tmp_path):
    source = _upload(tmp_path)
    book = load_workbook(source)
    book.active.title = '03_角色'
    book.save(source)
    api = _api()
    imported = api.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    binding = {'attachment_id': imported['attachments'][0]['attachment_id'],
               'question_ids': ['DY-EXP-01-1'], 'action': 'new_sheet'}
    card = api.prepare_confirmation(tmp_path, imported['import_id'], [binding], scope='甲院', scope_id=None, answers=[])
    assert card['confirmation_card']['attachments'][0]['target_sheet'] == '03_角色_V001'
    with pytest.raises(ValueError, match='附件已拒绝'):
        api.prepare_confirmation(tmp_path, imported['import_id'], [{**binding, 'action': 'reject'}],
                                 scope='甲院', scope_id=None, answers=[])


def test_csv_filename_with_excel_forbidden_characters_keeps_original_name(tmp_path):
    source = tmp_path / '院区[一].csv'
    source.write_text('名称,值\n应用,启用\n', encoding='utf-8')
    api = _api()
    result = api.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    loaded = api.load_import(tmp_path, result['import_id'])
    assert loaded['manifest']['source_filename'] == source.name
    assert load_workbook(loaded['workbook_path']).active.title == '院区_一_'


@pytest.mark.parametrize('answers', [[], [{'question_id': 'DY-EXP-01-1', 'answer': '  ',
                                         'research_complete': False, 'expected_revision': None}]])
def test_unbound_upload_without_answers_cannot_prepare_publication(tmp_path, answers):
    imported = _api().import_upload(tmp_path, _upload(tmp_path), module='expense', mode='attachment_only')
    with pytest.raises(ValueError, match='绑定|答案'):
        _api().prepare_confirmation(tmp_path, imported['import_id'], [], scope='甲院', scope_id=None, answers=answers)


def test_general_ledger_fixed_question_id_is_highest_candidate(tmp_path):
    path = tmp_path / '总账清单.csv'
    path.write_text('question_id,项目\nGL-2-009-1,测试授权\n', encoding='utf-8')
    imported = _api().import_upload(tmp_path, path, module='general-ledger', mode='attachment_only',
                                   context={'answered_question_ids': ['GL-1-001-1']})
    candidate = imported['candidate_bindings'][0]
    assert candidate['question_id'] == 'GL-2-009-1'
    assert candidate['confidence'] == 'high'
    assert '文件含固定题号' in candidate['match_reasons']


@pytest.mark.parametrize('sheet, replaces', [('应用清单', False), ('003｜角色分工清单', True)])
def test_confirmation_reports_actual_sheet_replacement(tmp_path, sheet, replaces):
    path = _upload(tmp_path)
    book = load_workbook(path)
    book.active.title = sheet
    book.save(path)
    imported = _api().import_upload(tmp_path, path, module='expense', mode='attachment_only')
    binding = dict(attachment_id=imported['attachments'][0]['attachment_id'],
                   question_ids=['DY-EXP-01-1'], action='replace')
    card = _api().prepare_confirmation(tmp_path, imported['import_id'], [binding], scope='甲院', scope_id=None, answers=[])
    page = card['confirmation_card']['attachments'][0]
    assert page['will_replace'] is replaces
    assert page['will_add_sheet'] is not replaces
