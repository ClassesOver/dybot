"""巡检明细沿用上传物理首列规则，并保留真实未决。"""
import hashlib
from pathlib import Path

import pytest
from openpyxl import Workbook

from dybot.superpowers.engine import qa_basis, qa_imports, qa_store
from dybot.superpowers.engine.qa_templates import load_template
from test_completion_read_projection import old_snapshot


def test_reordered_navigation_column_business_row_keeps_inspection_checks(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template('expense')
    name = '003｜角色分工清单'
    attachment = next(a for a in template['attachments'] if a['name'] == name)
    question = next(q for q in template['questions'] if name in q['attachment_names'])
    headers = list(attachment['headers'])
    headers[0], headers[1] = headers[1], headers[0]
    row = ['正式岗位' if h == '角色名称 *' else '返回' if h == '返回调研清单' else '正式权限' if '*' in h else None for h in headers]
    book = Workbook()
    book.active.title = name
    book.active.append(headers)
    book.active.append(row)
    source = tmp_path / '重排列材料.xlsx'
    book.save(source)
    book.close()
    imported = qa_imports.import_upload(tmp_path, source, module='expense', mode='attachment_only')
    assert imported['attachments'][0]['row_count'] == 1
    bindings = [dict(attachment_id=imported['attachments'][0]['attachment_id'], question_ids=[question['question_id']], action='replace')]
    answers = [dict(question_id=question['question_id'], answer='岗位和权限已经确认', research_complete=True, expected_revision=None)]
    card = qa_imports.prepare_confirmation(tmp_path, imported['import_id'], bindings, scope='独立审查', scope_id=None, answers=answers)
    assert card['completion'][0]['complete']
    state = qa_store.commit_qa(tmp_path, 'expense', scope='独立审查', template_revision=template['revision'], answers=answers, batch_id='独立审查', confirmed=True, import_id=imported['import_id'], attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])
    assert state['records'][0]['research_complete']
    bound = state['uploaded_attachments'][question['question_id']]
    basis = qa_basis.attachment_detail_basis(bound)
    assert any(c['expected_value'] == '正式岗位' for c in basis['checks']), basis


def test_projection_keeps_real_conflicts(tmp_path, monkeypatch):
    state = old_snapshot(tmp_path, monkeypatch)
    directory = Path(state['path']).parent
    memory = qa_store._read_json(directory / 'memory.json')
    memory['records'][0]['completion_review']['conflicts'] = ['真实未决冲突']
    projected = qa_store._completion_view(load_template('expense'), memory, directory)
    assert not projected['records'][0]['research_complete']
    assert '真实未决冲突' in projected['records'][0]['completion']['gaps']


def test_external_attachment_no_snapshot_preserves_required_material_gap(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    template = load_template('expense')
    question = next(q for q in template['questions'] if q['attachment_policy'] == 'required')
    source = tmp_path / '外部材料.txt'
    source.write_text('独立审查材料', encoding='utf-8')
    answers = [dict(question_id=question['question_id'], answer='业务要求已经确认', research_complete=True, expected_revision=None, attachments=[dict(reference=source.name, sha256=hashlib.sha256(source.read_bytes()).hexdigest(), requirements=['按确认要求执行'])])]
    state = qa_store.commit_qa(tmp_path, 'expense', scope='外部材料独立审查', template_revision=template['revision'], answers=answers, batch_id='外部材料', confirmed=True)
    assert not state['attachment_bindings']
    assert not state['records'][0]['research_complete']
    assert any('材料待提供' in gap for gap in state['records'][0]['completion']['gaps'])
    disk = qa_store._read_json(Path(state['path']).parent / 'memory.json')
    assert disk['records'][0]['completion'] == state['records'][0]['completion']


@pytest.mark.parametrize('headers,marker_field,excluded', [
    (['返回调研清单', '名称', '数量', '启用'], '返回调研清单', True),
    (['名称', '返回调研清单', '数量', '启用'], '返回调研清单', False),
    (['返回调研清单', '名称', '返回调研清单', '数量', '启用'], '返回调研清单（A列）', True),
])
def test_physical_header_controls_exclusion_after_row_keys_are_sorted(headers, marker_field, excluded):
    row = {'名称': '正式岗位', '数量': 0, '启用': False, marker_field: '填写指引'}
    if headers.count('返回调研清单') > 1:
        row['返回调研清单（C列）'] = None
    attachment = dict(reference='材料.xlsx', sha256='a' * 64, details=[dict(
        sheet='清单', headers=headers, rows=[dict(sorted(row.items()))])])
    result = qa_basis.attachment_detail_basis([attachment])
    if excluded:
        assert result['checks'] == []
        assert {entry['marker_source_ref']['field'] for entry in result['exclusions']} == {marker_field}
    else:
        assert result['exclusions'] == []
        values = {entry['source_ref']['field']: entry['expected_value'] for entry in result['checks']}
        assert values['名称'] == '正式岗位'
        assert values['数量'] == 0
        assert values['启用'] is False
