"""附录 B 每页采集状态、名单来源与关联字段合同。"""
import pytest
from dybot.superpowers.engine import report_appendices as api


def test_collection_requires_every_current_page():
    with pytest.raises(ValueError, match='缺少'):
        api._collection_entries([], {'配置': {}})


@pytest.mark.parametrize('entry', [
    {'sheet': '配置'},
    {'sheet': '配置', 'collection_status': 'empty', 'collection_reason': ''},
    {'sheet': '配置', 'collection_status': 'invented', 'collection_reason': '错误'},
])
def test_collection_rejects_missing_and_unknown_status(entry):
    with pytest.raises(ValueError, match='采集'):
        api._collection_entries([entry], {'配置': {}})


def test_no_list_is_only_allowed_for_people_pages():
    with pytest.raises(ValueError, match='名单'):
        api._collection_entries([dict(sheet='期间', collection_status='no_list', collection_reason='未提供')],
                                {'期间': {'business_kind': 'configuration'}})


def test_selection_checks_current_answer_and_exact_match():
    state = {'records': [dict(question_id='Q', revision=2, answer='员工编号 E1')], 'uploaded_attachments': {}}
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=2, quote='员工编号 E1')],
                     items=[dict(identifier=dict(type='code', field='code', value='E1'), matched_ids=[1])])
    page = dict(question_ids=['Q'])
    api._verify_selection(None, selection, page, state, [{'id': 1, 'code': 'E1'}])
    with pytest.raises(ValueError, match='匹配'):
        api._verify_selection(None, selection, page, state, [{'id': 1, 'code': 'E2'}])
    selection['source_refs'][0]['revision'] = 1
    with pytest.raises(ValueError, match='来源'):
        api._verify_selection(None, selection, page, state, [{'id': 1, 'code': 'E1'}])


def test_role_selection_matches_detail_rows_through_real_parent_name():
    state = {'records': [dict(question_id='Q', revision=1, answer='沿用总账超级用户角色')],
             'uploaded_attachments': {}}
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1,
                                       quote='总账超级用户')],
        items=[dict(identifier=dict(type='name', field='role_id.name', value='总账超级用户'),
                    matched_ids=[3, 9])])
    rows = [{'id': 3, 'role_id': [2, '总账超级用户']},
            {'id': 9, 'role_id': [2, '总账超级用户']}]
    api._verify_selection(None, selection, dict(question_ids=['Q']), state, rows)
    api._verify_selection_domain([['role_id.name', '=', '总账超级用户']], selection['items'])


def test_selection_exports_all_same_name_matches():
    state = {'records': [dict(question_id='Q', revision=1, answer='姓名：张三')], 'uploaded_attachments': {}}
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='姓名：张三')],
        items=[dict(identifier=dict(type='name', field='name', value='张三'), matched_ids=[1])])
    with pytest.raises(ValueError, match='匹配'):
        api._verify_selection(None, selection, dict(question_ids=['Q']), state,
                              [{'id': 1, 'name': '张三'}, {'id': 2, 'name': '张三'}])


def test_relation_mapping_joins_by_ids_and_preserves_real_names():
    spec = dict(query='departments', relation_field='department_ids', target_field='name')
    assert api._mapped_value({'department_ids': [2, 1]}, spec,
        {'departments': [{'id': 1, 'name': '内科'}, {'id': 2, 'name': '外科'}]}) == '外科、内科'
    with pytest.raises(ValueError, match='关联'):
        api._mapped_value({'department_ids': [3]}, spec, {'departments': []})


def test_name_selection_cannot_downgrade_declared_number():
    state = {'records': [dict(question_id='Q', revision=1, answer='编号 E1，姓名张三')], 'uploaded_attachments': {}}
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='张三')],
        items=[dict(identifier=dict(type='name', field='name', value='张三'),
                    alternate_identifiers=[dict(type='code', field='code', value='E1')], matched_ids=[1])])
    with pytest.raises(ValueError, match='降级'):
        api._verify_selection(None, selection, dict(question_ids=['Q']), state, [{'id': 1, 'name': '张三'}])


def test_selection_rejects_query_narrowed_to_one_duplicate_id():
    with pytest.raises(ValueError, match='筛选'):
        api._verify_selection_domain([['id', '=', 1]], [dict(identifier=dict(type='name', field='name', value='张三'))])


def test_empty_status_requires_real_zero_row_query(tmp_path, monkeypatch):
    from test_report_appendices import configuration, build
    report, _, _, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实项'}])
    report['configuration_attachments'][0].update(collection_status='empty', collection_reason='声称为空')
    with pytest.raises(ValueError, match='行数'):
        build(tmp_path, report)


def test_associated_queries_have_same_digest_guard(tmp_path, monkeypatch):
    from test_report_appendices import configuration, evidence, build
    report, state, question, _ = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实项', 'department_ids': [2]}])
    entry = report['configuration_attachments'][0]
    first = next(iter(entry['field_mapping']))
    entry['field_mapping'][first] = dict(query='departments', relation_field='department_ids', target_field='name')
    related_page = evidence(tmp_path, report, state, [{'id': 2, 'name': '外科'}], span='related')
    entry['related_queries'] = {'departments': dict(pages=[related_page])}
    related_page['rows'][0]['name'] = '伪造科室'
    result = build(tmp_path, report)
    assert result['verified_configuration'][question['question_id']]['status'] == '未知'
    assert '关联查询' in result['verified_configuration'][question['question_id']]['reason']


def test_non_list_state_never_exports_supplied_query_rows():
    entry = dict(collection_status='query_failed', collection_reason='服务端失败', pages=[dict(rows=[{'id': 1}])])
    assert api._collected_rows(None, entry, {}, {}, {}) == (None, '系统查询失败：服务端失败', {})


def test_no_list_cannot_hide_existing_formal_answer():
    with pytest.raises(ValueError, match='来源'):
        api._verify_no_list(None, dict(selection=dict(source_refs=[], items=[])),
                            dict(question_ids=['Q']), dict(records=[dict(question_id='Q', revision=1, answer='张三、李四')]))


def test_malformed_page_is_revision_error_not_attribute_error(tmp_path, monkeypatch):
    from test_report_appendices import configuration, build
    report, _, _, _ = configuration(tmp_path, monkeypatch, [])
    report['configuration_attachments'][0]['pages'] = ['不是分页对象']
    with pytest.raises(ValueError, match='分页'):
        build(tmp_path, report)


def test_number_source_must_be_whole_identifier_not_substring():
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='编号 E100')],
        items=[dict(identifier=dict(type='code', field='code', value='E1'), matched_ids=[1])])
    with pytest.raises(ValueError, match='原文'):
        api._verify_selection(None, selection, dict(question_ids=['Q']),
            dict(records=[dict(question_id='Q', revision=1, answer='编号 E100')]), [{'id': 1, 'code': 'E1'}])


def test_name_field_cannot_be_disguised_as_number():
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='编号 E1，姓名张三')],
        items=[dict(identifier=dict(type='code', field='name', value='张三'), matched_ids=[1])])
    with pytest.raises(ValueError, match='标识'):
        api._verify_selection(None, selection, dict(question_ids=['Q']),
            dict(records=[dict(question_id='Q', revision=1, answer='编号 E1，姓名张三')]), [{'id': 1, 'name': '张三'}])


def test_mixed_identifiers_do_not_force_name_only_person_to_use_others_number():
    state = dict(records=[dict(question_id='Q', revision=1, answer='编号 E1，姓名张三；姓名李四')])
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='编号 E1，姓名张三；姓名李四')],
        items=[dict(identifier=dict(type='code', field='code', value='E1'), matched_ids=[1]),
               dict(identifier=dict(type='name', field='name', value='李四'), matched_ids=[2])])
    api._verify_selection(None, selection, dict(question_ids=['Q']), state,
        [{'id': 1, 'code': 'E1', 'name': '张三'}, {'id': 2, 'code': False, 'name': '李四'}])


def test_no_list_validates_sources_without_guessing_sentence_meaning():
    state = dict(records=[dict(question_id='Q', revision=1, answer='本期暂不提供人员明细')])
    entry = dict(selection=dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='本期暂不提供人员明细')], items=[]))
    api._verify_no_list(None, entry, dict(question_ids=['Q']), state)


@pytest.mark.parametrize('field', ['id', 'name', 'login', 'code', 'employee_code', 'employee_id.name'])
def test_project_scope_cannot_narrow_identity_matches(field):
    items = [dict(identifier=dict(type='code', field='employee_code', value='E1'))]
    scope = [[field, '=', 1]]
    with pytest.raises(ValueError, match='范围.*标识'):
        api._verify_selection_domain(scope + [['employee_code', '=', 'E1']], items, scope)


@pytest.mark.parametrize('scope', [
    ['|', ['company_id', '=', 1]],
    [['company_id', 'python', '任意表达式']],
    [['company_id', '=', {'id': 1}]],
    [['company_id', '=', 1, '额外项']],
    [['company_id;id', '=', 1]],
])
def test_project_scope_domain_must_be_structurally_valid(scope):
    items = [dict(identifier=dict(type='name', field='name', value='张三'))]
    with pytest.raises(ValueError, match='范围.*结构'):
        api._verify_selection_domain(scope + [['name', '=', '张三']], items, scope)


def test_project_scope_accepts_company_and_shared_records():
    scope = ['|', ['company_id', '=', 7], ['company_id', '=', False]]
    items = [dict(identifier=dict(type='name', field='name', value='张三'))]
    api._verify_selection_domain(scope + [['name', '=', '张三']], items, scope)


def test_project_scope_source_must_match_registered_scope():
    state = dict(scope_id='current', scope='甲院/一期')
    api._verify_scope_sources(None, [dict(kind='scope', scope_id='current', scope='甲院/一期')], {}, state)
    with pytest.raises(ValueError, match='范围来源'):
        api._verify_scope_sources(None, [dict(kind='scope', scope_id='other', scope='甲院/一期')], {}, state)
    with pytest.raises(ValueError, match='范围来源'):
        api._verify_scope_sources(None, [], {}, state)


def test_scope_may_reference_current_company_question_outside_staff_page():
    state = dict(records=[dict(question_id='COMPANY', revision=1, answer='本期公司ID为7')])
    api._verify_scope_sources(None, [dict(kind='answer', question_id='COMPANY', revision=1, quote='本期公司ID为7')],
                              dict(question_ids=['STAFF']), state)


def test_collection_does_not_trust_id_filter_disguised_as_registered_scope(monkeypatch):
    rows = [{'id': 1, 'name': '张三'}]
    monkeypatch.setattr(api, '_verified_rows', lambda *args, **kwargs: (rows, '已核实系统配置'))
    class Store:
        def __init__(self, root):
            pass
        def read(self, trace):
            return [dict(event='odoo.read', span_id='read', domain=[['id', '=', 1], ['name', '=', '张三']])]
    monkeypatch.setattr(api, 'TraceStore', Store)
    state = dict(scope_id='scope', scope='甲院', records=[dict(question_id='Q', revision=1, answer='姓名张三')])
    selection = dict(source_refs=[dict(kind='answer', question_id='Q', revision=1, quote='姓名张三')],
                     items=[dict(identifier=dict(type='name', field='name', value='张三'), matched_ids=[1])],
                     scope_domain=[['id', '=', 1]], scope_source_refs=[dict(kind='scope', scope_id='scope', scope='甲院')])
    entry = dict(collection_status='collected', selection=selection,
                 pages=[dict(evidence_ref=dict(trace_id='trace', span_id='read'))])
    with pytest.raises(ValueError, match='范围.*标识'):
        api._collected_rows(None, entry, dict(business_kind='employee', question_ids=['Q']), {}, state)


def test_project_scope_cannot_use_declared_alternate_identifier_field():
    items = [dict(identifier=dict(type='code', field='code', value='E1'),
                  alternate_identifiers=[dict(type='login', field='user_login', value='u1')])]
    scope = [['user_login', '=', 'u1']]
    with pytest.raises(ValueError, match='范围.*标识'):
        api._verify_selection_domain(scope + [['code', '=', 'E1']], items, scope)


def test_clear_attachment_deletes_instruction_rows_before_writing_configuration():
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill
    from dybot.superpowers.engine.report_appendices import _clear_page
    sheet = Workbook().active
    sheet.append(['返回调研清单', '配置名称'])
    sheet.append(['填写指引', '请填写名称'])
    sheet.append(['示例', '参考配置'])
    sheet.append([None, '历史填报'])
    sheet.row_dimensions[2].height = 90
    sheet.row_dimensions[3].hidden = True
    sheet['B2'].fill = PatternFill('solid', fgColor='FFFF00')
    sheet.merge_cells('B3:C3')
    page = dict(header_row=1, columns=[dict(column=1, header='返回调研清单'),
                                      dict(column=2, header='配置名称')])
    _clear_page(sheet, page)
    assert sheet.max_row == 1
    assert not sheet.merged_cells.ranges
    assert not any(row > 1 for row in sheet.row_dimensions)
    sheet.append([None, '真实系统配置'])
    assert sheet['B2'].fill.patternType is None
    assert sheet.row_dimensions[2].height is None
    assert not sheet.row_dimensions[2].hidden
    assert sheet['B2'].value == '真实系统配置'


def test_only_template_002_and_003_use_research_lists():
    from openpyxl import Workbook
    from dybot.superpowers.engine import qa_workbook
    book = Workbook()
    book.remove(book.active)
    attachments = []
    for name in ('002｜员工与用户清单', '003｜角色分工清单', '017｜员工角色权限配置'):
        sheet = book.create_sheet(name)
        sheet.append(['员工编号', '员工姓名', '角色'])
        attachments.append(dict(name=name, headers=['员工编号', '员工姓名', '角色']))
    extra = book.create_sheet('员工补充配置')
    extra.append(['员工编号', '员工姓名'])
    registry = book.create_sheet(qa_workbook.ATTACHMENTS_SHEET)
    registry.append(['编号', '题号', '页名', '范围'])
    registry.append(['A1', 'Q1', extra.title, 'A2:B2'])
    pages = api._business_pages(book, dict(attachments=attachments, questions=[]))
    assert pages['002｜员工与用户清单']['business_kind'] == 'employee'
    assert pages['003｜角色分工清单']['business_kind'] == 'role'
    assert pages['017｜员工角色权限配置']['business_kind'] == 'configuration'
    assert pages['员工补充配置']['business_kind'] == 'configuration'
