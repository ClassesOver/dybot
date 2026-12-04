"""确认批次内的附件字段明细与同步答卷，不接触真实业务。"""
import hashlib
import math
from datetime import datetime

import pytest
from openpyxl import Workbook, load_workbook

from mcp_helpers import call_tool
from legacy_qa_helpers import install_legacy_snapshot
from dybot.superpowers.engine.qa_imports import import_upload, prepare_confirmation
from dybot.superpowers.engine.qa_store import commit_qa, export_qa, parse_qa_workbook, read_qa
from dybot.superpowers.engine.qa_templates import load_template


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def _bound(root, name='材料.txt', *, app='实时附件提取的应用', row=None):
    path = root / name
    path.write_text('原附件包含需提取的配置及无关私密内容，不能自动复制全文', encoding='utf-8')
    return dict(reference=name, sha256=hashlib.sha256(path.read_bytes()).hexdigest(), requirements=['本期应用按确认清单安装'],
        details=[dict(sheet='003｜角色分工清单', rows=[row or {'角色名称 *': app, '适用公司': '甲院'}])])


def _answer(bound, index=7, revision=None, text='本期启用对应应用'):
    return dict(question_id=load_template('expense')['questions'][index]['question_id'], answer=text,
        research_complete=False, expected_revision=revision, attachments=[bound])


def _save(root, answers, batch='首次', confirmed=True):
    return commit_qa(root, 'expense', scope='甲院/一期', template_revision=load_template('expense')['revision'],
        answers=answers, batch_id=batch, confirmed=confirmed)


def uploaded_details(root, *, module='expense', page='003｜角色分工清单', rows=None, extra_sheets=()):
    template = load_template(module)
    spec = next(item for item in template['attachments'] if item['name'] == page)
    question = next(item for item in template['questions'] if page in item['attachment_names'])
    book = Workbook()
    book.remove(book.active)
    for name, values in [(page, rows or [[None, '实时附件提取的角色', '权限组', '甲院', 'user-a', False, None]]), *extra_sheets]:
        sheet = book.create_sheet(name)
        sheet.append(spec['headers'])
        for row in values:
            sheet.append(row)
        for row in sheet:
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith('='):
                    cell.data_type = 's'
    source = root / '用户原始材料.xlsx'
    book.save(source)
    book.close()
    imported = import_upload(root, source, module=module, mode='attachment_only')
    answers = [dict(question_id=question['question_id'], answer='已确认岗位清单，其余业务要素待补',
                    research_complete=False, expected_revision=None)]
    bindings = [dict(attachment_id=item['attachment_id'], question_ids=[question['question_id']],
                     action='replace' if index == 0 else 'new_sheet')
                for index, item in enumerate(imported['attachments'])]
    card = prepare_confirmation(root, imported['import_id'], bindings, scope='甲院/一期', scope_id=None, answers=answers)
    return commit_qa(root, module, scope='甲院/一期', template_revision=template['revision'], answers=answers,
                     batch_id='用户上传确认', confirmed=True, import_id=imported['import_id'],
                     attachment_bindings=bindings, confirmation_digest=card['confirmation_digest'])


def _business_rows(path, sheet='003｜角色分工清单'):
    book = load_workbook(path)
    try:
        return list(book[sheet].iter_rows(min_row=2, values_only=True))
    finally:
        book.close()


def test_model_attachment_details_mcp_save_is_rejected_without_publication(tmp_path):
    bound = _bound(tmp_path)
    response = call_tool('dy_research_answers_save', dict(
        trace_id='details-save', module='expense', scope='甲院/一期', template_revision=load_template('expense')['revision'],
        answers=[_answer(bound)], batch_id='实时回答附件', confirmed=True), tmp_path)
    assert 'error' in response, response
    assert read_qa(tmp_path, 'expense')['records'] == []
    assert not list((tmp_path / '.dy_superpowers').rglob('current.json'))


def test_uploaded_attachment_read_trace_does_not_record_details(tmp_path):
    import json
    import server
    uploaded_details(tmp_path)
    _, error = server.execute_engine_tool('dy_module_memory_read', {'trace_id': 'read-attached', 'module': 'expense'}, tmp_path)
    assert error is None
    events = [json.loads(line) for path in tmp_path.rglob('*.jsonl') for line in path.read_text().splitlines()]
    trace = json.dumps(events, ensure_ascii=False)
    assert '实时附件提取的角色' not in trace
    reads = [event for event in events if event.get('event') == 'memory.module.read']
    assert reads
    assert all('details' not in event.get('research_content', '') for event in reads)


def test_shared_sheet_keeps_each_question_attachment_row_and_candidate_binding(tmp_path):
    state = uploaded_details(tmp_path, rows=[[None, '甲问题角色'], [None, '甲问题第二角色']],
                             extra_sheets=[('乙清单', [[None, '乙问题角色']]), ('丙清单', [[None, '同题另一附件角色']])])
    qid = state['records'][0]['question_id']
    details = state['uploaded_attachments'][qid][0]['details']
    assert len(details) == 3
    assert [row['角色名称 *'] for page in details for row in page['rows']] == [
        '甲问题角色', '甲问题第二角色', '乙问题角色', '同题另一附件角色']
    exported = export_qa(tmp_path, 'expense', confirmed=True)
    target = details[1]['sheet']
    book = load_workbook(exported['path'])
    book[target].cell(2, 2, '乙问题候选修改')
    book.save(exported['path'])
    book.close()
    parsed = parse_qa_workbook(tmp_path, exported['path'])
    assert not parsed['can_write_confirmed'] and parsed['answers'] == []
    assert parsed['attachment_changes'][0]['question_ids'] == [qid]
    assert parsed['attachment_changes'][0]['before'] == '乙问题角色'
    assert read_qa(tmp_path, 'expense')['answer_version'] == state['answer_version']
    assert read_qa(tmp_path, 'expense')['uploaded_attachments'] == state['uploaded_attachments']
    assert _business_rows(state['path'], target)[0][1] == '乙问题角色'


def test_uploaded_details_preserved_and_model_edits_or_clears_are_rejected(tmp_path):
    first = uploaded_details(tmp_path)
    prior = first['records'][0]
    answer = dict(question_id=prior['question_id'], answer='仅修订文字，其余待补',
                  research_complete=False, expected_revision=prior['revision'])
    preserved = _save(tmp_path, [answer], '保留附件')
    qid = prior['question_id']
    assert preserved['attachment_bindings'] == first['attachment_bindings']
    assert preserved['uploaded_attachments'][qid][0]['details'] == first['uploaded_attachments'][qid][0]['details']
    for details in ([dict(sheet='003｜角色分工清单', rows=[{'角色名称 *': '模型新明细'}])], []):
        bound = _bound(tmp_path)
        bound['details'] = details
        with pytest.raises(ValueError, match='只读'):
            _save(tmp_path, [_answer(bound, revision=preserved['records'][0]['revision'])], '拒绝模型明细')
        assert read_qa(tmp_path, 'expense')['answer_version'] == preserved['answer_version']
    assert _business_rows(first['path'])[0][1] == '实时附件提取的角色'


def test_legacy_attachment_snapshot_is_rejected(tmp_path):
    with pytest.raises(ValueError, match='旧|不支持'):
        install_legacy_snapshot(tmp_path, [_answer(_bound(tmp_path))])


@pytest.mark.parametrize('mutation', ['wrong_sheet', 'unknown_column', 'object', 'nan', 'sensitive', 'unconfirmed'])
def test_details_invalid_or_unconfirmed_batch_never_publishes(tmp_path, mutation):
    bound = _bound(tmp_path)
    if mutation == 'wrong_sheet':
        bound['details'][0]['sheet'] = '02_公司'
    elif mutation == 'unknown_column':
        bound['details'][0]['rows'][0]['未知字段'] = '越界内容'
    elif mutation == 'object':
        bound['details'][0]['rows'][0]['序号'] = {'嵌套': '不允许'}
    elif mutation == 'nan':
        bound['details'][0]['rows'][0]['序号'] = math.nan
    elif mutation == 'sensitive':
        bound['details'][0]['rows'][0]['角色名称 *'] = '13812345678'
    with pytest.raises(ValueError):
        _save(tmp_path, [_answer(bound)], confirmed=mutation != 'unconfirmed')
    assert read_qa(tmp_path, 'expense')['records'] == []


def test_attachment_binding_without_details_does_not_create_business_facts(tmp_path):
    bound = _bound(tmp_path)
    del bound['details']
    state = _save(tmp_path, [_answer(bound)])
    assert state['records'][0]['attachments'] == [bound]
    assert not state['uploaded_attachments']
    assert all(row[1] != '实时附件提取的应用' for row in _business_rows(state['path']))


def test_general_ledger_details_keep_iso_date_json_scalars_and_formula_like_text(tmp_path):
    page = '009｜会计年度与分配公司清单'
    state = uploaded_details(tmp_path, module='general-ledger', page=page,
        rows=[[None, '基础结构', '=2026', '2026年度', 'EX01', True, datetime(2026, 1, 1)]])
    rows = _business_rows(state['path'], page)
    assert rows[0][1:6] == ('基础结构', '=2026', '2026年度', 'EX01', True)
    book = load_workbook(state['path'])
    assert book[page]['C2'].data_type == 's'
    book.close()
    qid = state['records'][0]['question_id']
    details = read_qa(tmp_path, 'general-ledger')['uploaded_attachments'][qid][0]['details'][0]['rows'][0]
    assert details['年度编码 *'] == '=2026'
    assert details['是否首选年度'] is True
    assert details['列G'] == '2026-01-01T00:00:00'


def test_detail_blank_text_and_finite_scalar_values_have_stable_snapshot(tmp_path):
    state = uploaded_details(tmp_path, rows=[[None, 1.25, '', None, None, False]])
    qid = state['records'][0]['question_id']
    details = read_qa(tmp_path, 'expense')['uploaded_attachments'][qid][0]['details'][0]['rows'][0]
    assert details['返回调研清单'] is None
    assert details['角色名称 *'] == 1.25
    assert details['关联权限组 *'] is None
    assert details['适用公司'] is None
    assert details['用户授权开始日期'] is False
    assert _business_rows(state['path'])[0][:6] == (None, 1.25, None, None, None, False)
