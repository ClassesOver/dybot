"""巡检只把真实业务字段展开为要求，模板标记保留可核验审计。"""
from copy import deepcopy

import pytest

from dybot.superpowers.engine.inspection import validate_inspection
from dybot.superpowers.engine.inspection_prepare import prepare_inspection
from dybot.superpowers.engine.qa_basis import attachment_detail_checks
from template_qa_helpers import make_report
from test_qa_attachment_details import uploaded_details


@pytest.mark.parametrize('marker', ['示例', '填写指引', '任意导航备注', False, 0])
def test_navigation_marked_rows_are_not_business_requirements(marker):
    attachment = dict(reference='附件.xlsx', sha256='a' * 64, details=[dict(sheet='清单', rows=[
        {'名称': '模板配置', '数量': 1, '返回调研清单': marker},
        {'名称': '示例业务名称', '数量': 0, '启用': False, '返回调研清单': None}])])
    before = deepcopy(attachment)
    checks = attachment_detail_checks([attachment])
    assert [(c['source_ref']['row'], c['source_ref']['field'], c['expected_value']) for c in checks] == [
        (2, '名称', '示例业务名称'), (2, '数量', 0), (2, '启用', False)]
    assert attachment == before


def test_business_column_or_text_cannot_mark_a_row_as_example():
    attachment = dict(reference='附件.xlsx', sha256='a' * 64, details=[dict(sheet='清单', rows=[
        {'业务编号': '示例', '名称': '填写指引', '数量': 0, '启用': False},
        {'业务编号': 0, '名称': '模板示例', '数量': 0, '启用': False}])])
    checks = attachment_detail_checks([attachment])
    assert len(checks) == 8
    assert [(c['source_ref']['field'], c['expected_value']) for c in checks[:4]] == [
        ('业务编号', '示例'), ('名称', '填写指引'), ('数量', 0), ('启用', False)]


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.delenv('DB_NAME', raising=False)
    monkeypatch.delenv('DY_ODOO_ENVIRONMENT', raising=False)
    state = uploaded_details(tmp_path, rows=[['填写指引', '角色样例'], [None, '正式角色', None, None, None, False]])
    report = make_report(tmp_path, state=state)
    prepared = prepare_inspection(tmp_path, state['module'], state['scope_id'], 'UAT')
    item = next(item for item in prepared['items'] if item['attachments'])
    record = next(record for record in report['records'] if record['question_id'] == item['question_id'])
    attachment = item['attachments'][0]
    record['requirements'] = [dict(requirement_id='附件汇总', text=attachment['requirements'][0],
        result='未检查', evidence_refs=[], source_refs=[{key: attachment[key] for key in ('reference', 'sha256')} | {'kind': 'attachment'}])]
    record['requirements'].extend(dict(requirement_id=check['requirement_id'], text=check['text'],
        source_refs=[check['source_ref']], result='未检查', evidence_refs=[]) for check in item['detail_checks'])
    return report, item, record


def test_prepare_and_validation_return_same_verified_exclusion_audit(tmp_path, prepared):
    report, item, _ = prepared
    assert [(c['source_ref']['row'], c['expected_value']) for c in item['detail_checks']] == [(2, '正式角色'), (2, False)]
    excluded = item['detail_exclusions']
    assert len(excluded) == 2
    assert {c['expected_value'] for c in excluded} == {'填写指引', '角色样例'}
    for entry in excluded:
        assert entry['exclusion_reason'] == 'template_navigation_row'
        assert entry['marker_source_ref'] == {**entry['source_ref'], 'field': '返回调研清单'}
        assert entry['marker_value'] == '填写指引'
    result = validate_inspection(tmp_path, report)
    assert result['valid'], result['errors']
    assert result['attachment_detail_exclusions'] == [dict(question_id=item['question_id'], **entry) for entry in excluded]


def test_navigation_example_cannot_be_reintroduced_as_unchecked_requirement(tmp_path, prepared):
    report, item, record = prepared
    source = {**item['detail_checks'][0]['source_ref'], 'row': 1, 'field': '角色名称 *'}
    record['requirements'].append(dict(requirement_id='错误样例', text='003｜角色分工清单 第1行 角色名称 *："角色样例"',
        source_refs=[source], result='未检查', evidence_refs=[]))
    result = validate_inspection(tmp_path, report)
    assert not result['valid']
    assert any('示例' in error['message'] for error in result['errors'])


def test_fake_exclusion_audit_cannot_hide_a_real_business_field(tmp_path, prepared):
    report, item, record = prepared
    omitted = record['requirements'].pop()
    record['detail_exclusions'] = [omitted]
    report['attachment_detail_exclusions'] = [dict(question_id=item['question_id'], **omitted)]
    result = validate_inspection(tmp_path, report)
    assert not result['valid']
    assert any('非空字段' in error['message'] for error in result['errors'])
