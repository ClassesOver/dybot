"""模型声明的业务列与关联映射；导出器不推断业务结果。"""
import pytest
from dybot.superpowers.engine import report_appendices as api


def test_explicit_labels_preserve_false_zero_and_unknown_value():
    spec = {'field': 'enabled', 'labels': {'true': '是', 'false': '否'}}
    assert api._mapping_valid(spec)
    assert api._mapped_value({'enabled': False}, spec, {}) == '否'
    assert api._mapped_value({'enabled': True}, spec, {}) == '是'
    assert api._mapped_value({'amount': 0}, 'amount', {}) == 0
    assert api._mapped_value({'enabled': 'unknown'}, spec, {}) == 'unknown'


def test_selection_code_and_chinese_label_are_preserved_in_export(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    from test_report_appendices import configuration, build
    report, _, _, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'state': 'submitted'}])
    entry = report['configuration_attachments'][0]
    entry['field_mapping'] = {key: {'field': 'state', 'labels': {'submitted': '已提交'}}
                              for key in entry['field_mapping']}
    build(tmp_path, report)
    book = load_workbook(next(tmp_path.rglob('*附录B*.xlsx')))
    try:
        sheet = book[entry['sheet']]
        assert any(cell.value == '已提交（submitted）' for row in sheet for cell in row)
        assert entry['pages'][0]['rows'][0]['state'] == 'submitted'
    finally:
        book.close()
    assert api._mapped_value({'state': 'unknown'}, next(iter(entry['field_mapping'].values())), {}) == 'unknown'


def test_nested_relations_use_ids_and_keep_code_distinct_from_name():
    spec = {'query': 'lines', 'relation_field': 'line_ids', 'target_field': {
        'fields': {'员工': {'query': 'employees', 'relation_field': 'employee_id', 'target_field': 'name'},
                   '员工编码': {'query': 'employees', 'relation_field': 'employee_id', 'target_field': 'code'},
                   '允许查询': {'field': 'search', 'labels': {'true': '是', 'false': '否'}}},
        'separator': '；'}, 'separator': '\n'}
    assert api._mapping_valid(spec)
    queries = {'lines': [{'id': 3, 'employee_id': [9, '同名'], 'search': False},
                         {'id': 4, 'employee_id': [8, '同名'], 'search': True}],
               'employees': [{'id': 8, 'name': '同名', 'code': 'E08'}, {'id': 9, 'name': '同名', 'code': 'E09'}]}
    result = api._mapped_value({'line_ids': [3, 4]}, spec, queries)
    assert result == '员工：同名；员工编码：E09；允许查询：否\n员工：同名；员工编码：E08；允许查询：是'
    queries['employees'].pop()
    with pytest.raises(ValueError, match='employees / employee_id / 9'):
        api._mapped_value({'line_ids': [3, 4]}, spec, queries)


def test_explicit_field_filter_and_count_do_not_guess_configuration_status():
    spec = {'query': 'lines', 'relation_field': 'line_ids', 'target_field': 'name',
            'where': {'visible': True}, 'separator': '、'}
    queries = {'lines': [{'id': 1, 'name': '金额', 'visible': True}, {'id': 2, 'name': '备注', 'visible': False}]}
    assert api._mapping_valid(spec)
    assert api._mapped_value({'line_ids': [1, 2]}, spec, queries) == '金额'
    assert api._mapped_value({'line_ids': [1, 2]}, {**spec, 'aggregate': 'count'}, queries) == 1
    assert api._mapped_value({'line_ids': []}, {**spec, 'aggregate': 'count'}, queries) == 0


def test_raw_relation_ids_cannot_be_presented_as_business_text():
    with pytest.raises(ValueError, match='关联'):
        api._mapped_value({'company_ids': [3, 9]}, 'company_ids', {})


def test_related_boolean_is_not_silently_removed():
    spec = {'query': 'heads', 'relation_field': 'head_id', 'target_field': 'resident'}
    assert api._mapped_value({'head_id': [1, '规则']}, spec, {'heads': [{'id': 1, 'resident': False}]}) == '否'


def test_nested_mapping_queries_require_real_evidence(tmp_path, monkeypatch):
    from test_report_appendices import configuration, evidence, build
    report, state, q, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'line_ids': [2]}])
    entry = report['configuration_attachments'][0]
    for key in entry['field_mapping']:
        entry['field_mapping'][key] = {'query': 'lines', 'relation_field': 'line_ids', 'target_field': {
            'query': 'targets', 'relation_field': 'target_id', 'target_field': 'code'}}
    entry['related_queries'] = {
        'lines': {'pages': [evidence(tmp_path, report, state, [{'id': 2, 'target_id': [3, '名称']}], span='lines')]},
        'targets': {'pages': [evidence(tmp_path, report, state, [{'id': 3, 'code': 'C03'}], span='targets')]}}
    entry['related_queries']['targets']['pages'][0]['rows'][0]['code'] = '伪造编码'
    result = build(tmp_path, report)
    assert result['verified_configuration'][q['question_id']]['status'] == '未知'
    assert '关联查询' in result['verified_configuration'][q['question_id']]['reason']


def test_relation_batches_keep_each_query_verified_and_reject_duplicate_ids(tmp_path, monkeypatch):
    from test_report_appendices import configuration, evidence, build
    report, state, q, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'target_ids': [2, 3]}])
    entry = report['configuration_attachments'][0]
    for key in entry['field_mapping']:
        entry['field_mapping'][key] = {'query': 'targets', 'relation_field': 'target_ids', 'target_field': 'name'}
    entry['related_queries'] = {'targets': {'batches': [
        {'pages': [evidence(tmp_path, report, state, [{'id': 2, 'name': '甲'}], span='batch-a')]},
        {'pages': [evidence(tmp_path, report, state, [{'id': 3, 'name': '乙'}], span='batch-b')]}]}}
    result = build(tmp_path, report)
    assert result['verified_configuration'][q['question_id']]['status'] == '存在'
    entry['related_queries']['targets']['batches'][1]['pages'] = [evidence(
        tmp_path, report, state, [{'id': 2, 'name': '甲'}], span='batch-duplicate')]
    with pytest.raises(ValueError, match='重复'):
        build(tmp_path, report)


def test_column_notes_are_validated_and_written(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    from test_report_appendices import configuration, build
    report, _, _, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实配置'}])
    entry = report['configuration_attachments'][0]
    key = next(iter(entry['field_mapping']))
    entry['column_notes'] = {key: '系统值为空不代表未取证。'}
    build(tmp_path, report)
    files = list(tmp_path.rglob('*附录B*.xlsx'))
    assert files
    book = load_workbook(files[0])
    assert any(c.comment and c.comment.text == entry['column_notes'][key]
               for row in book[entry['sheet']] for c in row)
    book.close()
    entry['column_notes'] = {'不存在的列': '说明'}
    with pytest.raises(ValueError, match='列说明'):
        build(tmp_path, report)


def test_business_cells_wrap_and_print_range_covers_export(tmp_path, monkeypatch):
    from openpyxl import load_workbook
    from test_report_appendices import configuration, build
    report, _, question, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '第一项\n第二项'}])
    entry = report['configuration_attachments'][0]
    build(tmp_path, report)
    book = load_workbook(next(tmp_path.rglob('*附录B*.xlsx')))
    sheet = book[entry['sheet']]
    cells = [c for row in sheet for c in row if c.value == '第一项\n第二项']
    assert cells and all(c.alignment.wrap_text and c.font.name == '微软雅黑' for c in cells)
    assert sheet.auto_filter.ref and sheet.print_area
    assert sheet.freeze_panes
    assert sheet.row_dimensions[cells[0].row].height >= 30
    navigation = next(c for row in sheet for c in row if c.value == '返回调研清单')
    assert navigation.hyperlink.location == f"'巡检清单'!G{question['row']}"
    assert navigation.hyperlink.target is None
    book.close()


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
@pytest.mark.parametrize('name', ['002｜员工与用户清单', '003｜角色分工清单'])
def test_empty_people_grid_preserves_template_body_style_without_example_content(module, name):
    from copy import copy
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from dybot.superpowers.engine import qa_workbook
    source_book = qa_workbook._source_workbook(module)
    source = source_book[name]
    sheet = Workbook().active
    sheet.title = name
    for row in source:
        for cell in row:
            sheet.cell(cell.row, cell.column, cell.value)._style = copy(cell._style)
    sheet['B3'].comment = Comment('历史资料', '测试')
    sheet['B3'].hyperlink = 'https://example.invalid'
    page = dict(header_row=1, columns=[dict(column=c.column, header=c.value) for c in source[1]])
    api._clear_page(sheet, page)
    api._restore_empty_list_grid(sheet, source, page)
    assert sheet.max_row == 3
    for row, template_row in [(2, 3), (3, 4)]:
        assert sheet.row_dimensions[row].height == source.row_dimensions[template_row].height
        assert not sheet.row_dimensions[row].hidden
        for col in range(1, source.max_column + 1):
            cell, expected = sheet.cell(row, col), source.cell(template_row, col)
            assert cell.value is None and cell.comment is None and cell.hyperlink is None
            assert cell.font == copy(expected.font)
            assert cell.fill == copy(expected.fill)
            assert cell.border == copy(expected.border)
            assert cell.alignment == copy(expected.alignment)
    source_book.close()


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_empty_people_grid_survives_export_without_changing_collection_status(tmp_path, module):
    from copy import copy
    from openpyxl import load_workbook
    from dybot.superpowers.engine import qa_workbook
    from dybot.superpowers.engine.qa_templates import load_template
    source = qa_workbook._source_workbook(module)
    pages = api._business_pages(source, load_template(module))
    pages.setdefault(qa_workbook.MATERIALS_SHEET, {})
    from template_qa_helpers import make_report
    report = make_report(tmp_path, module)
    report['configuration_attachments'] = [dict(sheet=name, collection_status='incomplete',
        collection_reason='尚未取得并核实完整系统配置') for name in pages]
    result = api.build_appendices(tmp_path, module, report, tmp_path / 'stage', '样式验证')
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    for name in api.LIST_SELECTION_SHEETS:
        sheet = book[name]
        if name == '003｜角色分工清单':
            assert sheet.max_row == 1
            assert sheet.auto_filter.ref.endswith('1')
            assert sheet.print_area.endswith('$1')
        else:
            assert sheet.max_row == 3
            assert sheet.auto_filter.ref.endswith('3')
            assert sheet.print_area.endswith('$3')
            for row in (2, 3):
                assert sheet.row_dimensions[row].height == 42
                for col in range(1, sheet.max_column + 1):
                    cell = sheet.cell(row, col)
                    assert cell.value is None
                    assert cell.border == copy(source[name].cell(row + 1, col).border)
        for qid in pages[name]['question_ids']:
            observation = next(item for item in result['verified_configuration'][qid]['observations']
                               if item.get('sheet') == name)
            assert observation['status'] == '未知'
            assert observation['collection_status'] == 'incomplete'
    book.close()
    source.close()


def test_empty_relation_labels_need_no_invented_target_query():
    mapping = {'field': 'user_ids', 'labels': {'[]': '未设置'}}
    assert api._mapping_valid(mapping)
    assert api._mapped_value({'user_ids': []}, mapping, {}) == '未设置'
    with pytest.raises(ValueError):
        api._mapped_value({'user_ids': [7]}, mapping, {})


@pytest.mark.parametrize('value,expected', [(True, '是'), (False, '否'), (None, '未设置'), ('', '未设置'), (0, 0), (2.5, 2.5), ('A01', 'A01')])
def test_scalar_values_have_business_display(value, expected):
    assert api._mapped_value({'value': value}, 'value', {}) == expected


@pytest.mark.parametrize('value,expected', [(True, '是'), (False, '否'), (1, '是'), (0, '否'), (None, '未设置')])
def test_declared_boolean_distinguishes_numeric_zero(value, expected):
    mapping = {'field': 'value', 'type': 'boolean'}
    assert api._mapping_valid(mapping)
    assert api._mapped_value({'value': value}, mapping, {}) == expected


@pytest.mark.parametrize('kind', ['date', 'datetime', 'many2one', 'many2many', 'one2many'])
def test_typed_unset_values_are_not_boolean_false(kind):
    mapping = {'field': 'value', 'type': kind}
    assert api._mapping_valid(mapping)
    assert api._mapped_value({'value': False}, mapping, {}) == '未设置'


@pytest.mark.parametrize('labels,expected,warning', [({'draft': '草稿'}, '草稿（draft）', False), ({}, 'draft', True), ({'draft': 'Draft'}, 'draft', True)])
def test_selection_labels_only_add_verified_chinese(labels, expected, warning):
    mapping = {'field': 'state', 'type': 'selection', 'labels': labels}
    assert api._mapping_valid(mapping)
    notes = []
    assert api._mapped_value({'state': 'draft'}, mapping, {}, warnings=notes) == expected
    assert bool(notes) is warning
    if warning:
        assert '中文含义待核实' in notes[0]


def test_selection_without_labels_preserves_raw_value():
    mapping = {'field': 'state', 'type': 'selection'}
    assert api._mapping_valid(mapping)
    notes = []
    assert api._mapped_value({'state': 'installed'}, mapping, {}, warnings=notes) == 'installed'
    assert notes and '中文含义待核实' in notes[0]


def test_relation_defaults_and_empty_values_do_not_need_target_query():
    assert api._mapped_value({'owner_id': [2, '真实名称']}, 'owner_id', {}) == '真实名称'
    assert api._mapped_value({'owner_id': False}, {'field': 'owner_id', 'display': 'name'}, {}) == '未设置'
    mapping = {'query': 'owners', 'relation_field': 'owner_ids', 'target_field': 'name'}
    for value in (False, None, []):
        assert api._mapped_value({'owner_ids': value}, mapping, {}) == '未设置'
    assert api._mapped_value({'owner_ids': [2, 2, 3]}, mapping,
        {'owners': [{'id': 2, 'name': '甲'}, {'id': 3, 'name': '乙'}]}) == '甲、乙'


def test_nested_selection_boolean_and_missing_label_warnings():
    mapping = {'query': 'lines', 'relation_field': 'line_ids', 'target_field': {
        'fields': {'状态': {'query': 'targets', 'relation_field': 'target_id',
            'target_field': {'field': 'state', 'labels': {'draft': '草稿'}}}, '启用': 'enabled'}, 'separator': '；'}}
    queries = {'lines': [{'id': 2, 'target_id': [3, '目标'], 'enabled': False}],
        'targets': [{'id': 3, 'state': 'draft'}]}
    notes = []
    assert api._mapped_value({'line_ids': [2]}, mapping, queries, warnings=notes) == '状态：草稿（draft）；启用：否'
    queries['targets'][0]['state'] = 'unknown'
    assert api._mapped_value({'line_ids': [2]}, mapping, queries, warnings=notes) == '状态：unknown；启用：否'
    assert notes and '中文含义待核实' in notes[0]


@pytest.mark.parametrize('labels', [{}, {'draft': '草稿'}, {'false': '未设置'}])
def test_unset_selection_is_not_negative_boolean(labels):
    assert api._mapped_value({'state': False}, {'field': 'state', 'labels': labels}, {}) == '未设置'


def test_legacy_selection_label_is_normalized_once():
    for label in ('draft（草稿）', '草稿（draft）'):
        assert api._mapped_value({'state': 'draft'}, {'field': 'state', 'labels': {'draft': label}}, {}) == '草稿（draft）'


def test_field_type_must_be_a_string():
    assert not api._mapping_valid({'field': 'value', 'type': []})


def test_explicit_relation_id_or_name_cannot_be_boolean_true():
    with pytest.raises(ValueError):
        api._mapped_value({'value': True}, {'field': 'value', 'display': 'name'}, {})
