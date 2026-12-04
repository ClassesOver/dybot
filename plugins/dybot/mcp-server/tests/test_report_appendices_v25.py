"""V2.5 附录备注完整保留已知事实，长度不阻断导出。"""
from pathlib import Path

import pytest
from openpyxl import load_workbook

from dybot.superpowers.engine import report_appendices, report_summary, qa_store
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.trace import TraceStore
from template_qa_helpers import make_report
from test_report_appendices import build, configuration


def inspection_cell(sheet, row, header):
    header_row = load_template('expense')['layout']['header_row']
    column = next(cell.column for cell in sheet[header_row] if cell.value == header)
    return sheet.cell(row, column)


@pytest.mark.parametrize(('result', 'reason'), [
    ('通过', '通过：2026年度12期已按确认规则配置'),
    ('不通过', '不通过：2026年度缺少2期；修正后复核'),
    ('待调研确认', '待调研确认：尚未明确适用科室清单'),
    ('无需配置', '无需配置：已确认本期无需外币核算'),
])
def test_remark_removes_only_status_prefix_without_inventing_facts(result, reason):
    expected = reason.split('：', 1)[1]
    assert report_appendices._remark('Q1', result, reason, []) == expected


@pytest.mark.parametrize('length', [19, 20, 50, 65, 66, 160])
def test_remark_length_counts_trimmed_visible_characters(length):
    reason = '2026年' + '甲' * (length - 5)
    assert report_appendices._remark('Q1', '通过', '  ' + reason + '  ', []) == reason


def test_long_combined_remark_preserves_facts_and_evidence_boundary():
    reason = '已核对本院报表目录及允许医院关系，目标分配查询为空，但这不证明系统无报表；'
    gap = '未分配记录是否共享、总账适用关系及业务使用要求尚未核实。'
    expected = reason + '附件取证：' + gap
    assert len(expected) > 65
    items = [dict(sheet='报表清单', status='未知', reason=gap)]
    assert report_appendices._remark('Q2026', '待调研确认', reason, items) == expected


def test_remark_deduplicates_exact_facts_and_preserves_error_and_range():
    items = [
        dict(sheet='2026期间', status='未知', reason='读取失败：服务端错误'),
        dict(sheet='2026期间补充', status='未知', reason='读取失败：服务端错误'),
        dict(sheet='2025期间', status='存在', reason='已核实系统配置'),
    ]
    remark = report_appendices._remark('Q1', '待调研确认', '2026年度2期未核验；2026年度2期未核验', items)
    assert remark == '2026年度2期未核验；附件取证：2026期间、2026期间补充：读取失败：服务端错误'
    assert '权限不足' not in remark and '未配置' not in remark


def test_same_unknown_reason_across_all_pages_is_written_once():
    items = [dict(sheet=name, status='未知', reason='字段映射尚未确认') for name in ('配置甲', '配置乙')]
    assert report_appendices._remark('Q1', '待调研确认', '字段映射尚未确认', items) == '字段映射尚未确认'


def test_remark_keeps_sentence_boundary_without_extra_semicolon():
    items = [dict(sheet='配置附件', status='未知', reason='读取失败：服务端错误')]
    assert report_appendices._remark('Q1', '待调研确认', '2026年度2期尚未核验。', items) == (
        '2026年度2期尚未核验。附件取证：读取失败：服务端错误')


def test_remark_deduplicates_same_fact_with_sentence_ending():
    items = [dict(sheet='配置附件', status='未知', reason='字段映射尚未确认')]
    assert report_appendices._remark('Q1', '待调研确认', '字段映射尚未确认。', items) == '字段映射尚未确认。'


@pytest.mark.parametrize('result', ['通过', '无需配置'])
def test_no_generic_configuration_caveat_is_added_to_verified_conclusion(result):
    items = [dict(sheet='配置附件', status='未知', reason='尚未取得并核实完整系统配置')]
    assert report_appendices._remark('Q1', result, '按确认要求核对', items) == '按确认要求核对'


def test_complete_real_query_is_independent_of_question_conclusion(tmp_path, monkeypatch):
    result = '待调研确认'
    original_init = TraceStore.__init__
    monkeypatch.setattr(TraceStore, '__init__', lambda self, workspace, *args, **kwargs:
                        original_init(self, workspace, root=tmp_path / 'trace-root'))
    report, state, question, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实系统项'}])
    record = next(r for r in report['records'] if r['question_id'] == question['question_id'])
    record.update(result=result, reason='适用规则待确认，系统已读取')
    built = build(tmp_path, report)
    assert built['verified_configuration'][question['question_id']]['status'] == '存在'
    book = load_workbook(tmp_path / 'stage' / built['configuration_workbook'])
    assert any(cell.value == '真实系统项' for row in book[attachment['name']] for cell in row)
    assert inspection_cell(book.worksheets[0], question['row'], '检查结果').value == result


def test_appendix_new_columns_use_yahei_and_wrap_without_changing_a(tmp_path):
    report = make_report(tmp_path)
    state = qa_store.read_qa(tmp_path, 'expense')
    result = build(tmp_path, report)
    assert (tmp_path / 'stage' / result['research_workbook']).read_bytes() == Path(state['path']).read_bytes()
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    sheet = book.worksheets[0]
    template = load_template('expense')
    for row in [template['layout']['header_row'], *[q['row'] for q in template['questions']]]:
        for header in ('检查结果', '配置项统计状态', '备注', '配置采集说明'):
            cell = inspection_cell(sheet, row, header)
            assert cell.font.name == '微软雅黑'
            assert cell.font.scheme is None
            assert cell.alignment.wrap_text


def test_shared_configuration_status_and_unknown_reason_match_preflight(tmp_path):
    report = make_report(tmp_path)
    state = qa_store.read_inspection_qa(tmp_path, 'expense', report['basis']['scope_id'])
    first = report['records'][0]
    first.update(result='无需配置', configuration_requirement=dict(required=False, reason='本期无需配置',
                 source_refs=[dict(kind='answer', question_id=first['question_id'], revision=first['answer_revision'])]))
    built = build(tmp_path, report)
    evidence = report_appendices.preflight_evidence(tmp_path, report, state)
    preview = report_summary.preflight_content(state, report, evidence['verified_configuration'])['preview']
    questions = load_template('expense')['questions']
    group = [q for q in questions if q['check_order'] == questions[0]['check_order']]
    assert len(group) > 1
    book = load_workbook(tmp_path / 'stage' / built['configuration_workbook'])
    try:
        for q in group:
            expected = preview['question_results'][q['question_id']]
            sheet, row = book.worksheets[0], q['row']
            assert inspection_cell(sheet, row, '检查结果').value == expected['result'] == (
                '无需配置' if q['question_id'] == first['question_id'] else '待调研确认')
            assert inspection_cell(sheet, row, '配置项统计状态').value == expected['category'] == '未配置—待调研'
            explanation = inspection_cell(sheet, row, '配置采集说明').value
            assert '配置存在性待核实：' in explanation and '未关联已核实的系统配置附件' in explanation
    finally:
        book.close()


def test_long_note_is_exported_in_full_with_wrapping(tmp_path):
    report = make_report(tmp_path)
    record = report['records'][0]
    reason = '已核对正式范围与系统字段；' + '具体差异及尚未核实的关联范围需要完整披露。' * 12
    record['reason'] = reason
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    row = load_template('expense')['questions'][0]['row']
    cell = inspection_cell(book.worksheets[0], row, '备注')
    assert len(cell.value) > 65
    assert cell.value == reason
    assert cell.alignment.wrap_text
    required_lines = (len(reason) * 2 + 62) // 63
    assert book.worksheets[0].row_dimensions[row].height >= min(409, required_lines * 15)
    assert record['reason'] == reason
    book.close()


@pytest.mark.parametrize('legacy', ['未知', '未检查', '不适用', '部分通过', '待确认'])
def test_appendix_rejects_legacy_question_result(tmp_path, legacy):
    report = make_report(tmp_path)
    report['records'][0]['result'] = legacy
    with pytest.raises(ValueError, match='题级检查结果'):
        build(tmp_path, report)


def test_any_verified_configuration_proves_presence_even_with_unverified_other_page(tmp_path, monkeypatch):
    original_init = TraceStore.__init__
    monkeypatch.setattr(TraceStore, '__init__', lambda self, workspace, *args, **kwargs:
                        original_init(self, workspace, root=tmp_path / 'trace-root'))
    report, state, question, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实系统项'}])
    # 模拟同题额外关联的上传业务页，配置存在性不依赖全部页完整。
    original_pages = report_appendices._business_pages
    def pages(book, template):
        result = original_pages(book, template)
        extra = next(page for name, page in result.items() if name not in question['attachment_names'])
        extra['question_ids'].append(question['question_id'])
        return result
    monkeypatch.setattr(report_appendices, '_business_pages', pages)
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '存在'
    assert '尚未取得' in result['verified_configuration'][question['question_id']]['reason']


@pytest.mark.parametrize(('rows', 'status'), [([{'id': 1, 'name': '系统项'}], '存在'), ([], '空')])
def test_presence_uses_verified_query_without_workbook_mapping(tmp_path, monkeypatch, rows, status):
    original_init = TraceStore.__init__
    monkeypatch.setattr(TraceStore, '__init__', lambda self, workspace, *args, **kwargs:
                        original_init(self, workspace, root=tmp_path / 'trace-root'))
    report, _, question, attachment = configuration(tmp_path, monkeypatch, rows)
    entry = report.pop('configuration_attachments')[0]
    report['configuration_evidence'] = [dict(question_id=question['question_id'], pages=entry['pages'], query_review=entry['query_review'])]
    record = next(r for r in report['records'] if r['question_id'] == question['question_id'])
    record.update(result='待调研确认', reason='系统已读取；适用规则待明确')
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == status
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert not any(c.value == '系统项' for row in book[attachment['name']] for c in row)
    remark = inspection_cell(book.worksheets[0], question['row'], '备注').value
    assert '尚未取得并核实完整系统配置' not in remark
    assert inspection_cell(book.worksheets[0], question['row'], '检查结果').value == '待调研确认'


def test_explicit_unmapped_columns_do_not_hide_verified_configuration(tmp_path, monkeypatch):
    report, state, question, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实系统项'}])
    entry = report['configuration_attachments'][0]
    omitted = next(iter(entry['field_mapping']))
    del entry['field_mapping'][omitted]
    entry['unmapped_columns'] = {omitted: '该列为调研说明，没有对应系统字段'}
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '存在'


    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    sheet = book[attachment['name']]
    assert any(c.value == '真实系统项' for row in sheet for c in row)
    header = next(c for row in sheet for c in row if c.comment)
    assert header.comment.text == entry['unmapped_columns'][omitted]
    assert sheet.cell(header.row + 1, header.column).value is None
    remark = inspection_cell(book.worksheets[0], question['row'], '备注').value
    assert '附件未映射列留空' in remark
    explanation = inspection_cell(book.worksheets[0], question['row'], '配置采集说明').value
    assert f'{omitted}：{entry["unmapped_columns"][omitted]}' in explanation
    assert (tmp_path / 'stage' / result['research_workbook']).read_bytes() == Path(state['path']).read_bytes()


@pytest.mark.parametrize('target_rows, expected', [([], '空'), ([{'id': 2, 'name': '目标配置'}], '存在')])
def test_target_presence_does_not_use_other_configuration_inventory(tmp_path, monkeypatch, target_rows, expected):
    from test_report_appendices import evidence
    original_init = TraceStore.__init__
    monkeypatch.setattr(TraceStore, '__init__', lambda self, workspace, *args, **kwargs:
                        original_init(self, workspace, root=tmp_path / 'trace-root'))
    report, state, question, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '其他结构的配置'}])
    target = evidence(tmp_path, report, state, target_rows, span='target-read')
    report['configuration_evidence'] = [dict(question_id=question['question_id'], pages=[target],
        query_review=report['configuration_attachments'][0]['query_review'])]
    result = build(tmp_path, report)
    verified = result['verified_configuration'][question['question_id']]
    assert verified['status'] == expected
    assert any(item['status'] == '存在' for item in verified['observations'])


@pytest.mark.parametrize('damage', ['missing_reason', 'blank_reason', 'extra_column', 'overlap', 'forged_rows', 'pagination'])
def test_partial_mapping_keeps_mapping_and_evidence_guards(tmp_path, monkeypatch, damage):
    report, _, question, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实系统项'}])
    entry = report['configuration_attachments'][0]
    omitted = next(iter(entry['field_mapping']))
    del entry['field_mapping'][omitted]
    entry['unmapped_columns'] = {omitted: '原表说明列，无对应系统字段'}
    if damage == 'missing_reason':
        entry['unmapped_columns'] = {}
    elif damage == 'blank_reason':
        entry['unmapped_columns'][omitted] = ' '
    elif damage == 'extra_column':
        entry['unmapped_columns']['不存在的列'] = '不能增加列'
    elif damage == 'overlap':
        entry['field_mapping'][omitted] = 'name'
    elif damage == 'forged_rows':
        entry['pages'][0]['rows'][0]['name'] = '伪造值'
    else:
        entry['pages'].append(entry['pages'][0])
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '未知'
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert not any(c.value in {'真实系统项', '伪造值'} for row in book[attachment['name']] for c in row)


@pytest.mark.parametrize('tamper', ['rows', 'trace', 'scope', 'pagination'])
def test_independent_presence_does_not_bypass_evidence_checks(tmp_path, monkeypatch, tamper):
    original_init = TraceStore.__init__
    monkeypatch.setattr(TraceStore, '__init__', lambda self, workspace, *args, **kwargs:
                        original_init(self, workspace, root=tmp_path / 'trace-root'))
    report, _, question, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '系统项'}])
    entry = report.pop('configuration_attachments')[0]
    report['configuration_evidence'] = [dict(question_id=question['question_id'], pages=entry['pages'], query_review=entry['query_review'])]
    if tamper == 'rows':
        entry['pages'][0]['rows'][0]['name'] = '伪造值'
    elif tamper == 'trace':
        entry['pages'][0]['evidence_ref']['trace_id'] = 'missing'
    elif tamper == 'scope':
        report['basis']['environment'] = 'other'
    else:
        entry['pages'].append(entry['pages'][0])
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '未知'


def test_attachment_failure_is_scoped_separately_from_question_conclusion():
    items = [dict(sheet='角色', status='未知', reason='系统查询时间不在本次答卷确认与核验时间之间')]
    assert report_appendices._remark('Q1', '不通过', '已证实缺少两类角色。', items) == (
        '已证实缺少两类角色。附件取证：系统查询时间不在本次答卷确认与核验时间之间')


def test_attachment_mapping_gap_does_not_look_like_unresolved_applicability():
    items = [dict(sheet='权限', status='未知', reason='业务附件列映射尚未核实')]
    assert report_appendices._remark('Q1', '无需配置', '本期无需新增授权。', items) == (
        '本期无需新增授权。附件取证：业务附件列映射尚未核实')
