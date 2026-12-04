"""报告导航按题目归属修复，旧正式答卷与导入登记保持完整。"""
import json
from copy import deepcopy
from pathlib import Path

import pytest
from openpyxl import load_workbook
from openpyxl.utils.cell import quote_sheetname
from openpyxl.worksheet.hyperlink import Hyperlink

from dybot.superpowers.engine import qa_store, qa_workbook, report_appendices
from dybot.superpowers.engine.qa_templates import load_template
from template_qa_helpers import make_report, save_answers


@pytest.mark.parametrize('forward_link', [True, False])
def test_navigation_uses_question_attachment_when_display_name_differs(forward_link):
    template = load_template('general-ledger')
    book = qa_workbook._source_workbook('general-ledger')
    try:
        main = book.worksheets[0]
        main['G7'] = '总账职责分工（显示名称）'
        if not forward_link:
            main['G7'].hyperlink = None
        book['003｜角色分工清单']['A1'].hyperlink = "#'旧版总账调研表'!G99"
        qa_workbook._repair_navigation_links(book, template)
        assert main['G7'].value == '总账职责分工（显示名称）'
        assert main['G7'].hyperlink.location == "'003｜角色分工清单'!B1"
        assert main['G7'].hyperlink.target is None
        link = book['003｜角色分工清单']['A1'].hyperlink
        assert link.location == "'调研清单'!G7"
        assert link.target is None
    finally:
        book.close()


@pytest.mark.parametrize('module,targets', [
    ('expense', {'001｜公司清单': 'G8', '002｜员工与用户清单': 'G10',
                 '003｜角色分工清单': 'G9', '015｜个税清单': 'G28'}),
    ('general-ledger', {'011｜外币与各日期汇率清单': 'G16', '029｜差异调节科目映射清单': 'G37',
                       '032｜通用转账组合清单': 'G40', '033｜期初通用转账参数清单': 'G41',
                       '034｜通用转账模板清单': 'G42'}),
])
@pytest.mark.parametrize('uploaded', [False, True])
def test_legacy_formal_export_repairs_navigation_and_registers_importable_copy(
        tmp_path, monkeypatch, module, targets, uploaded):
    source_workbook = qa_workbook._source_workbook
    def legacy_source(selected_module):
        book = source_workbook(selected_module)
        for name in targets:
            book[name]['A1'].hyperlink = "#'旧版调研清单'!G99"
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', legacy_source)
    with monkeypatch.context() as legacy:
        legacy.setattr(qa_workbook, '_repair_navigation_links', lambda book, template: None)
        state = _save_uploaded_answer(tmp_path, module) if uploaded else None
        report = make_report(tmp_path, module, state=state)
        if uploaded:
            for name in ('自定义附件', qa_workbook.MATERIALS_SHEET):
                if not any(entry['sheet'] == name for entry in report['configuration_attachments']):
                    report['configuration_attachments'].append(dict(sheet=name,
                        collection_status='incomplete', collection_reason='上传材料没有本轮系统取证'))
    state = qa_store.read_qa(tmp_path, module)
    original = Path(state['path'])
    snapshots = {path: path.read_bytes() for path in original.parent.iterdir() if path.is_file()}
    result = report_appendices.build_appendices(tmp_path, module, report, tmp_path / 'stage', '巡检')
    for key, title in [('research_workbook', '调研清单'), ('configuration_workbook', '巡检清单')]:
        book = load_workbook(tmp_path / 'stage' / result[key])
        try:
            for name, coordinate in targets.items():
                navigation = next(cell for row in book[name] for cell in row if cell.value == '返回调研清单')
                assert navigation.hyperlink.location == f"'{title}'!{coordinate}"
                assert navigation.hyperlink.target is None
        finally:
            book.close()
    assert all(path.read_bytes() == content for path, content in snapshots.items())
    assert len(result['pending_registrations']) == 1
    pending = result['pending_registrations'][0]
    registry = tmp_path / pending['path']
    assert not registry.exists()
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(pending['content'], encoding='utf-8')
    exported = tmp_path / 'stage' / result['research_workbook']
    book = load_workbook(exported)
    try:
        assert qa_workbook.describe(book) == json.loads(pending['content'])['data']['baseline']
    finally:
        book.close()
    parsed = qa_store.parse_qa_workbook(tmp_path, exported)
    assert parsed['base_version'] == state['answer_version']
    assert parsed['answers'] == []
    assert parsed['attachment_changes'] == []
    if uploaded:
        book = load_workbook(exported)
        try:
            assert book['自定义附件']['A2'].value == '用户上传内容'
            mapping = list(book[qa_workbook.ATTACHMENTS_SHEET].values)
            assert mapping[1][2] == '自定义附件'
            assert book[qa_workbook.ATTACHMENTS_SHEET].sheet_state == 'veryHidden'
        finally:
            book.close()
    book = load_workbook(exported)
    question = load_template(module)['questions'][0]
    book.worksheets[0].cell(question['row'], qa_workbook.answer_column(load_template(module)), '本轮修订答案')
    book.save(exported)
    book.close()
    parsed = qa_store.parse_qa_workbook(tmp_path, exported)
    assert parsed['answers'] == [dict(question_id=question['question_id'], answer='本轮修订答案',
        research_complete=True, expected_revision=state['records'][0]['revision'])]


def test_export_projects_current_completion_without_rewriting_formal_snapshot(tmp_path, monkeypatch):
    state = save_answers(tmp_path, count=2, complete=False)
    report = make_report(tmp_path, state=state)
    state = qa_store.read_inspection_qa(tmp_path, 'expense', state['scope_id'])
    original = Path(state['path'])
    original_content = original.read_bytes()
    state['records'][0]['research_complete'] = True
    monkeypatch.setattr(qa_store, 'read_inspection_qa', lambda *args, **kwargs: state)
    result = report_appendices.build_appendices(tmp_path, 'expense', report, tmp_path / 'stage', '巡检')
    template = load_template('expense')
    for key in ('research_workbook', 'configuration_workbook'):
        book = load_workbook(tmp_path / 'stage' / result[key])
        try:
            assert book.worksheets[0].cell(template['questions'][0]['row'],
                qa_workbook.status_column(template)).value == '已完成'
            assert book.worksheets[0].cell(template['questions'][1]['row'],
                qa_workbook.status_column(template)).value == '部分完成'
        finally:
            book.close()
    assert original.read_bytes() == original_content
    assert len(result['pending_registrations']) == 1


@pytest.mark.parametrize('module,target', [('expense', 'G8'), ('general-ledger', 'G3')])
def test_download_repairs_legacy_navigation_and_preserves_uploaded_binding(tmp_path, monkeypatch, module, target):
    source_workbook = qa_workbook._source_workbook
    def legacy_source(selected_module):
        book = source_workbook(selected_module)
        book['001｜公司清单']['A1'].hyperlink = "#'旧版调研清单'!G99"
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', legacy_source)
    with monkeypatch.context() as legacy:
        legacy.setattr(qa_workbook, '_repair_navigation_links', lambda book, template: None)
        state = _save_uploaded_answer(tmp_path, module)
    original = Path(state['path'])
    snapshots = {path: path.read_bytes() for path in original.parent.iterdir() if path.is_file()}
    downloaded = qa_store.export_qa(tmp_path, module, confirmed=True)
    book = load_workbook(downloaded['path'])
    try:
        link = book['001｜公司清单']['A1'].hyperlink
        assert link.location == f"'调研清单'!{target}"
        assert link.target is None
        assert book['自定义附件']['A2'].value == '用户上传内容'
        assert list(book[qa_workbook.ATTACHMENTS_SHEET].values)[1][2] == '自定义附件'
        metadata = json.loads(book[qa_workbook.META_SHEET]['A1'].value)
        assert not metadata['export_id'].startswith('version-')
        registry = qa_store._base(tmp_path, module) / 'exports' / (metadata['export_id'] + '.json')
        assert qa_store._open_envelope(registry)['baseline'] == qa_workbook.describe(book)
    finally:
        book.close()
    parsed = qa_store.parse_qa_workbook(tmp_path, downloaded['path'])
    assert parsed['base_version'] == state['answer_version']
    assert parsed['answers'] == [] and parsed['attachment_changes'] == []
    assert all(path.read_bytes() == content for path, content in snapshots.items())


def test_download_projects_completion_without_changing_formal_snapshot(tmp_path, monkeypatch):
    state = save_answers(tmp_path, count=2, complete=False)
    original = Path(state['path'])
    original_content = original.read_bytes()
    state['records'][0]['research_complete'] = True
    monkeypatch.setattr(qa_store, 'read_qa', lambda *args, **kwargs: state)
    result = qa_store.export_qa(tmp_path, 'expense', confirmed=True)
    book = load_workbook(result['path'])
    template = load_template('expense')
    try:
        assert book.worksheets[0].cell(template['questions'][0]['row'],
            qa_workbook.status_column(template)).value == '已完成'
        assert book.worksheets[0].cell(template['questions'][1]['row'],
            qa_workbook.status_column(template)).value == '部分完成'
    finally:
        book.close()
    assert original.read_bytes() == original_content
    parsed = qa_store.parse_qa_workbook(tmp_path, result['path'])
    assert parsed['answers'] == [] and parsed['attachment_changes'] == []


def _save_uploaded_answer(root, module):
    from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
    from test_qa_uploaded_versions import source_book
    template = load_template(module)
    imported = import_upload(root, source_book(root / 'upload.xlsx'), module=module, mode='attachment_only')
    answers = [dict(question_id=template['questions'][0]['question_id'], answer='按上传清单安装',
                    research_complete=True, expected_revision=None)]
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'],
                     question_ids=[answers[0]['question_id']], action='replace')]
    card = prepare_confirmation(root, imported['import_id'], bindings, scope='甲院/一期', scope_id=None, answers=answers)
    return qa_store.commit_qa(root, module, scope='甲院/一期', answers=answers,
        template_revision=template['revision'], import_id=imported['import_id'],
        attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'],
        confirmed=True, batch_id='上传导航回归')


def _legacy_display_only_repair(book, template):
    main = book.worksheets[0]
    column = template['layout']['headers'].index('附件清单链接') + 1
    for attachment in template['attachments']:
        name = attachment['name']
        rows = [row for row in range(2, main.max_row + 1) if main.cell(row, column).value == name]
        if not rows:
            continue
        for row in rows:
            cell = main.cell(row, column)
            old = cell.hyperlink
            cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f'{quote_sheetname(name)}!B1',
                tooltip=old.tooltip if old else None, display=old.display if old else None)
        cell = book[name]['A1']
        old = cell.hyperlink
        cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"{quote_sheetname(main.title)}!G{rows[0]}",
            tooltip=old.tooltip if old else None, display=old.display if old else None)


@pytest.mark.parametrize('damage', [None, 'answer', 'link', 'tooltip'])
def test_partial_legacy_navigation_snapshot_remains_strict(tmp_path, monkeypatch, damage):
    template = load_template('general-ledger')
    source_workbook = qa_workbook._source_workbook
    def legacy_source(module):
        book = source_workbook(module)
        book['001｜公司清单']['A1'].hyperlink = "#'旧版调研清单'!G99"
        book['003｜角色分工清单']['A1'].hyperlink = "#'旧版调研清单'!G99"
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', legacy_source)
    path = tmp_path / 'answers.xlsx'
    metadata = {'version_label': 'V001'}
    with monkeypatch.context() as legacy:
        legacy.setattr(qa_workbook, '_repair_navigation_links', _legacy_display_only_repair)
        baseline = qa_workbook.build_workbook(path, template, [], metadata, uploaded_sheets=[])
    snapshot = {'bindings': [], 'sheets': [], 'sheet_order': [page['name'] for page in baseline],
                'mapping': deepcopy(next(page for page in baseline if page['name'] == qa_workbook.ATTACHMENTS_SHEET))}
    book = load_workbook(path)
    if damage == 'answer':
        book.worksheets[0]['F7'] = '未确认的正文改动'
    elif damage == 'link':
        book['003｜角色分工清单']['A1'].hyperlink.target = "#'另外一个未知页面'!A1"
    elif damage == 'tooltip':
        book['003｜角色分工清单']['A1'].hyperlink.tooltip = '未确认的提示改动'
    if damage:
        book.save(path)
    book.close()
    before = path.read_bytes()
    if damage:
        with pytest.raises(ValueError, match='不一致'):
            qa_workbook.verify_snapshot(path, template, [], metadata, baseline, snapshot)
    else:
        assert qa_workbook.verify_snapshot(path, template, [], metadata, baseline, snapshot) == baseline
    assert path.read_bytes() == before
