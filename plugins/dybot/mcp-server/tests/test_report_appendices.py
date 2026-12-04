"""巡检附录保真、导入隔离和真实完整系统取证回归。"""
import importlib
import importlib.util
import json
from datetime import datetime, timezone

import pytest
from openpyxl import load_workbook
from openpyxl.workbook.defined_name import DefinedName

from dybot.superpowers.engine import qa_store, qa_workbook, qa_imports
from dybot.superpowers.engine.qa_templates import load_template
from dybot.superpowers.engine.trace import TraceStore
from template_qa_helpers import make_report, save_answers


@pytest.fixture(autouse=True)
def isolated_trace_root(tmp_path, monkeypatch):
    # 临时工作区路径可能跨日期复用，不能读取用户目录中同名旧测试追踪。
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))


def api():
    assert importlib.util.find_spec('dybot.superpowers.engine.report_appendices'), '缺少巡检附录生成器'
    return importlib.import_module('dybot.superpowers.engine.report_appendices')


def build(root, report=None, **kwargs):
    # 旧格式回归显式补齐当前每页状态；合同缺页拒绝另有独立测试。
    report = report if report is not None else {}
    template = load_template('expense')
    state = qa_store.read_inspection_qa(root, 'expense', report.get('basis', {}).get('scope_id'),
        scope=report.get('scope') if report.get('basis', {}).get('scope_id') is None else None)
    book = qa_workbook._load(state['path']) if state.get('path') else qa_workbook._source_workbook('expense')
    pages = api()._business_pages(book, template)
    book.close()
    pages.setdefault(qa_workbook.MATERIALS_SHEET, {})
    entries = report.setdefault('configuration_attachments', [])
    existing = {entry['sheet'] for entry in entries}
    for entry in entries:
        entry.setdefault('collection_status', 'collected' if any(isinstance(part, dict) and part.get('rows') for part in entry.get('pages', [])) else 'empty')
        entry.setdefault('collection_reason', '按本轮真实查询采集')
    entries.extend(dict(sheet=name, collection_status='incomplete', collection_reason='尚未取得并核实完整系统配置')
                   for name in pages if name not in existing)
    if 'records' not in report:
        complete = make_report(root, state=state)
        report = {**complete, **report, 'basis': {**complete['basis'], **report.get('basis', {})}}
    stage = root / 'stage'
    stage.mkdir(exist_ok=True)
    return api().build_appendices(root, 'expense', report or {}, stage, '巡检', **kwargs)


def test_formal_a_is_byte_copy_and_b_preserves_original_question_columns(tmp_path):
    report = make_report(tmp_path)
    state = qa_store.read_qa(tmp_path, 'expense')
    before = set(tmp_path.rglob('*'))
    result = build(tmp_path, report)
    original = load_workbook(state['path'])
    a = tmp_path / 'stage' / result['research_workbook']
    b = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert a.read_bytes() == __import__('pathlib').Path(state['path']).read_bytes()
    assert b.worksheets[0].title == '巡检清单'
    width = original.worksheets[0].max_column
    expected = [list(row) for row in original.worksheets[0].values]
    expected[0][expected[0].index('状态')] = '调研状态'
    assert [[c.value for c in row] for row in b.worksheets[0].iter_rows(max_col=width)] == expected
    header = load_template('expense')['layout']['header_row']
    assert [b.worksheets[0].cell(header, width + i).value for i in (1, 2, 3, 4)] == ['检查结果', '配置项统计状态', '备注', '配置采集说明']
    assert result['pending_registrations'] == []
    assert result['answer_version'] == state['answer_version']
    assert not [p for p in set(tmp_path.rglob('*')) - before if 'research' in p.parts]


def test_company_unmapped_fields_preserve_verified_rows_and_visible_explanation(tmp_path, monkeypatch):
    report, state, question, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实公司'}])
    entry = report['configuration_attachments'][0]
    column = next(key for key in entry['field_mapping'] if '性质' in key)
    del entry['field_mapping'][column]
    entry['unmapped_columns'] = {column: '公司性质字段尚未定位，不能判断系统值为空'}
    entry.update(collection_status='collected', collection_reason='公司范围及完整查询已核实，性质列待定位')
    entry['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='已核实目标公司范围', access_reason='已核实读取权限',
        model_reason='公司菜单模型', relations_reason='本次映射无关联字段', domain=[],
        scope_source_refs=[dict(kind='scope', scope_id=state['scope_id'], scope=state['scope'])],
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    record = next(item for item in report['records'] if item['question_id'] == question['question_id'])
    record.update(result='待调研确认', reason='公司名称一致，性质字段待核实。')
    result = build(tmp_path, report)
    blockers = api().delivery_evidence_blockers(tmp_path, report, state)
    assert not any(item.get('sheet') == attachment['name'] for item in blockers)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert any(cell.value == '真实公司' for row in book[attachment['name']] for cell in row)
    main = book.worksheets[0]
    headers = [cell.value for cell in main[1]]
    row = next(row for row in main.iter_rows(min_row=2) if any(cell.value == question['question_id'] for cell in row))
    assert row[headers.index('检查结果')].value == '待调研确认'
    explanation = row[headers.index('配置采集说明')].value
    assert entry['collection_reason'] in explanation
    assert entry['unmapped_columns'][column] in explanation
    assert '$N$' in main.print_area
    assert '真实公司' not in ''.join(p.read_text() for p in tmp_path.rglob('*.jsonl'))
    entry['unmapped_columns'].pop(column)
    entry['field_mapping'][column] = 'missing_nature'
    preflight = api().preflight_evidence(tmp_path, report, state)
    issue = next(item for item in preflight['warnings'] if item.get('sheet') == attachment['name'])
    assert issue['column'] == column
    assert 'missing_nature' in issue['reason']



def test_incomplete_collection_reason_is_visible_without_inventing_rows(tmp_path, monkeypatch):
    report, _, question, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '不可导出'}])
    report['configuration_attachments'][0].update(collection_status='incomplete', collection_reason='公司范围尚未核实')
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert not any(cell.value == '不可导出' for row in book[attachment['name']] for cell in row)
    main = book.worksheets[0]
    headers = [cell.value for cell in main[1]]
    row = next(row for row in main.iter_rows(min_row=2) if any(cell.value == question['question_id'] for cell in row))
    assert '公司范围尚未核实' in row[headers.index('配置采集说明')].value


def test_empty_role_appendix_has_no_preformatted_blank_rows(tmp_path):
    result = build(tmp_path)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    sheet = book['003｜角色分工清单']
    assert sheet.max_row == 1
    assert sheet.print_area == "'003｜角色分工清单'!$A$1:$G$1"
    book.close()


def test_blank_a_registration_is_deferred_and_can_be_imported_after_publication(tmp_path):
    result = build(tmp_path, multiple=True)
    assert result['research_workbook'] == '巡检_附录A_费用调研清单.xlsx'
    assert result['configuration_workbook'] == '巡检_附录B_费用配置检查清单.xlsx'
    assert len(result['pending_registrations']) == 1
    pending = result['pending_registrations'][0]
    assert not (tmp_path / pending['path']).exists()
    registry = tmp_path / pending['path']
    registry.parent.mkdir(parents=True)
    registry.write_text(pending['content'], encoding='utf-8')
    path = tmp_path / 'stage' / result['research_workbook']
    assert qa_store.parse_qa_workbook(tmp_path, path)['answers'] == []


@pytest.mark.parametrize('mode', ['parse', 'full_workbook', 'attachment_only'])
def test_b_is_explicitly_rejected_by_every_qa_import_entry(tmp_path, mode):
    result = build(tmp_path)
    b = tmp_path / 'stage' / result['configuration_workbook']
    with pytest.raises(ValueError, match='巡检附件.*不能.*导入'):
        if mode == 'parse':
            qa_store.parse_qa_workbook(tmp_path, b)
        else:
            qa_imports.import_upload(tmp_path, b, module='expense', mode=mode)
    book = load_workbook(b)
    assert qa_workbook.META_SHEET not in book.sheetnames
    meta = json.loads(book['_dy_inspection']['A1'].value)
    assert meta['research_workbook'] == result['research_workbook']
    assert meta['module'] == 'expense'
    assert 'base_version' not in meta and 'export_id' not in meta


def test_business_attachments_keep_only_original_headers(tmp_path):
    result = build(tmp_path)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    template = load_template('expense')
    for attachment in template['attachments']:
        sheet = book[attachment['name']]
        cells = [cell.value for row in sheet for cell in row if cell.value is not None]
        assert cells == attachment['headers']
    assert book[qa_workbook.LINKS_SHEET].sheet_state == 'veryHidden'


def test_rename_updates_formula_names_internal_hyperlinks_and_rejects_collision(tmp_path, monkeypatch):
    source = qa_workbook._source_workbook
    def modified(module):
        book = source(module)
        name = book.worksheets[0].title
        book.create_sheet('引用')['A1'] = f"='{name}'!A1"
        book['引用']['A2'] = '跳转'
        book['引用']['A2'].hyperlink = f"#'{name}'!A1"
        book.defined_names.add(DefinedName('题目', attr_text=f"'{name}'!$A$1"))
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', modified)
    result = build(tmp_path)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert book['引用']['A1'].value == "='巡检清单'!A1"
    assert book['引用']['A2'].hyperlink.target == "#'巡检清单'!A1"
    assert book.defined_names['题目'].attr_text == "'巡检清单'!$A$1"
    def collision(module):
        book = source(module)
        book.create_sheet('巡检清单')
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', collision)
    with pytest.raises(ValueError, match='已有.*巡检清单'):
        build(tmp_path)


def test_appendix_navigation_preserves_question_cell_target(tmp_path):
    result = build(tmp_path)
    source = load_workbook(tmp_path / 'stage' / result['research_workbook'])
    appendix = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    try:
        expected = {}
        for sheet in source.worksheets[1:]:
            navigation = next((cell for row in sheet for cell in row
                               if cell.value == '返回调研清单' and cell.hyperlink), None)
            if navigation:
                target = navigation.hyperlink.location or navigation.hyperlink.target
                expected[sheet.title] = target.rsplit('!', 1)[-1]
        for name, target in expected.items():
            navigation = next(cell for row in appendix[name] for cell in row
                              if cell.value == '返回调研清单')
            assert navigation.hyperlink.ref == navigation.coordinate
            assert (navigation.hyperlink.location or navigation.hyperlink.target).endswith('!' + target)
    finally:
        source.close()
        appendix.close()


def evidence(root, report, state, rows, *, limit=2, offset=0, span='read-one', domain=None, active_test=True,
             model='x.configuration'):
    q = next(q for q in state['questions'] if q['attachment_names'])
    record = next(r for r in report['records'] if r['question_id'] == q['question_id'])
    answer = next(r for r in state['records'] if r['question_id'] == q['question_id'])
    context = dict(report['basis'], question_id=q['question_id'], answer_revision=answer['revision'])
    store = TraceStore(root)
    store.append('appendices', dict(event='odoo.read', status='ok', tool='dy_odoo_record_search_read',
        operation='search_read', model=model, span_id=span, trace_context=context,
        domain=[] if domain is None else domain, limit=limit, offset=offset, result_count=len(rows), count=len(rows),
        rows_sha256=api().rows_digest(rows), active_test=active_test))
    store.append('appendices', dict(event='tool.end', status='ok', tool='dy_odoo_record_search_read', span_id=span))
    record['verified_at'] = datetime.now(timezone.utc).isoformat()
    return dict(rows=rows, evidence_ref=dict(trace_id='appendices', span_id=span, model=model))


def configuration(root, monkeypatch, rows):
    template = load_template('expense')
    count = next(i for i,q in enumerate(template['questions'], 1) if q['attachment_names'])
    state = save_answers(root, count=count)
    report = make_report(root, state=state)
    identity = dict(configured=True, environment='UAT', connection_fingerprint='a' * 64)
    monkeypatch.setattr('dybot.superpowers.engine.qa_basis.configured_environment_info', lambda: identity)
    report['basis']['connection_fingerprint'] = 'a' * 64
    q = next(q for q in state['questions'] if q['attachment_names'])
    attachment = next(a for a in template['attachments'] if a['name'] in q['attachment_names'])
    header = attachment['headers'][0]
    # 映射使用所有物理列；用列名区分重复表头。
    book = qa_workbook._source_workbook('expense')
    _, columns = qa_workbook.attachment_columns(book[attachment['name']], attachment['headers'])
    report['configuration_attachments'] = [dict(sheet=attachment['name'],
        question_ids=[p['question_id'] for p in state['questions'] if attachment['name'] in p['attachment_names']],
        field_mapping={c['key']: 'name' for c in columns}, mapping_confirmed=True,
        pages=[evidence(root, report, state, rows)])]
    entry = report['configuration_attachments'][0]
    entry['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='测试当前范围已核实', access_reason='测试读取权限已核实',
        model_reason='测试菜单持久模型', relations_reason='测试声明关联关系', domain=[],
        scope_source_refs=[dict(kind='scope', scope_id=state['scope_id'], scope=state['scope'])],
        evidence_refs=[entry['pages'][0]['evidence_ref']])
    return report, state, q, attachment


@pytest.mark.parametrize('domain,active_test,expected', [
    ([['template_id', 'in', [1, 2]]], False, ['借款单、报销单', '未设置']),
    ([['template_id', 'in', [1]]], False, [None, None]),
    ([['template_id', 'in', [1, 2]], ['id', 'in', [11, 12]]], False, [None, None]),
    ([['template_id', 'in', [1, 2]]], True, [None, None]),
])
def test_reverse_relation_only_exports_after_complete_foreign_key_query(tmp_path, monkeypatch, domain, active_test, expected):
    report, state, _, attachment = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    entry['pages'] = [evidence(tmp_path, report, state,
        [{'id': 1, 'name': '已引用模板'}, {'id': 2, 'name': '未引用模板'}], limit=3, span='templates')]
    entry['query_review']['evidence_refs'] = [entry['pages'][0]['evidence_ref']]
    column = next(key for key in entry['field_mapping'] if '性质' in key)
    entry['field_mapping'][column] = dict(query='documentTypes', reverse_field='template_id', target_field='name')
    related = [{'id': 11, 'template_id': [1, '已引用模板'], 'name': '借款单'},
               {'id': 12, 'template_id': [1, '已引用模板'], 'name': '报销单'}]
    entry['related_queries'] = {'documentTypes': dict(pages=[
        evidence(tmp_path, report, state, related[:1], limit=1, domain=domain, active_test=active_test, span='types-1'),
        evidence(tmp_path, report, state, related[1:], limit=1, offset=1, domain=domain, active_test=active_test, span='types-2'),
        evidence(tmp_path, report, state, [], limit=1, offset=2, domain=domain, active_test=active_test, span='types-end'),
    ])}
    result = build(tmp_path, report)
    with (tmp_path / 'stage' / result['configuration_workbook']).open('rb') as stream:
        book = load_workbook(stream)
        sheet = book[attachment['name']]
        header = next(cell for row in sheet for cell in row if cell.value == column)
        assert [sheet.cell(header.row + i, header.column).value for i in (1, 2)] == expected
        assert any(cell.value == '已引用模板' for row in sheet for cell in row)
        if expected == [None, None]:
            assert '未覆盖' in header.comment.text
        book.close()


@pytest.mark.parametrize('parent_ids,active_test,has_details,expected', [
    ([1, 2], False, True, ['无明细规则']),
    ([1, 2], False, False, ['有明细规则', '无明细规则']),
    ([1], False, True, []),
    ([1, 2], True, True, []),
    ([1], False, False, []),
])
def test_parent_only_records_stay_out_of_detail_rows(tmp_path, monkeypatch, parent_ids, active_test, has_details, expected):
    report, state, question, attachment = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    head, detail = list(entry['field_mapping'])[1:3]
    entry['field_mapping'][head] = dict(query='heads', relation_field='head_id', target_field='name')
    entry['parent_only'] = dict(query='heads', relation_field='head_id')
    domain = [['head_id', 'in', parent_ids]]
    rows = [{'id': 11, 'head_id': [1, '有明细规则'], 'name': '真实明细'}] if has_details else []
    entry['pages'] = [evidence(tmp_path, report, state, rows, domain=domain,
                               active_test=active_test, span='details')]
    entry['query_review'].update(domain=domain, evidence_refs=[entry['pages'][0]['evidence_ref']])
    entry['related_queries'] = {'heads': dict(pages=[evidence(tmp_path, report, state,
        [{'id': 1, 'name': '有明细规则'}, {'id': 2, 'name': '无明细规则'}], limit=3, span='heads')])}
    result = build(tmp_path, report)
    check = api().preflight_evidence(tmp_path, report, state)
    page = next(p for p in check['pages'] if p['sheet'] == attachment['name'])
    assert page['exportable_row_count'] == len(rows)
    assert page['parent_only_count'] == len(expected)
    if expected:
        assert api()._configuration_delivery_candidate([page]) is True, page
    if not has_details:
        fact = result['verified_configuration'][question['question_id']]
        assert fact['status'] == ('存在' if expected else '未知')
        assert '明细' in fact['reason']
    if not expected:
        assert any(w['kind'] == 'parent_only' for w in page['warnings'])
    with (tmp_path / 'stage' / result['configuration_workbook']).open('rb') as stream:
        book = load_workbook(stream)
        sheet = book[attachment['name']]
        h = next(cell for row in sheet for cell in row if cell.value == head)
        d = next(cell for row in sheet for cell in row if cell.value == detail)
        labels = [row for row in sheet if row[0].value == '0 条明细']
        assert [row[h.column - 1].value for row in labels] == expected
        assert all(row[d.column - 1].value is None for row in labels)
        assert not any(cell.value == '无明细配置头' for row in sheet for cell in row)
        if has_details:
            assert sheet.cell(h.row + 1, h.column).value == '有明细规则'
            assert sheet.cell(d.row + 1, d.column).value == '真实明细'
        book.close()


@pytest.mark.parametrize('domain,expected', [
    ([['head_id', 'in', [1, 2]]], 2),
    ([['head_id', 'in', [1]]], 0),
])
def test_role_details_require_verified_complete_parent_set(tmp_path, monkeypatch, domain, expected):
    report, state, _, attachment = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    page = dict(business_kind='role', question_ids=entry['question_ids'],
                columns=[dict(key=key) for key in entry['field_mapping']])
    head = next(iter(entry['field_mapping']))
    entry['field_mapping'][head] = dict(query='heads', relation_field='head_id', target_field='name')
    entry['parent_only'] = dict(query='heads', relation_field='head_id')
    entry['selection'] = dict(source_refs=[], items=[
        dict(identifier=dict(type='name', field='name', value='角色甲'), matched_ids=[1]),
        dict(identifier=dict(type='name', field='name', value='角色乙'), matched_ids=[2])])
    entry['pages'] = [evidence(tmp_path, report, state, [
        {'id': 11, 'head_id': [1, '角色甲'], 'name': '用户一'},
        {'id': 12, 'head_id': [1, '角色甲'], 'name': '用户二'}], limit=3,
        domain=domain, active_test=False, span='role-details')]
    entry['related_queries'] = {'heads': dict(pages=[evidence(tmp_path, report, state,
        [{'id': 1, 'name': '角色甲'}, {'id': 2, 'name': '角色乙'}], limit=3,
        domain=['|', ['name', '=', '角色甲'], ['name', '=', '角色乙']],
        active_test=False, span='role-heads')])}
    entry.update(collection_status='collected', collection_reason='已读取角色及成员')
    monkeypatch.setattr(api(), '_selection_sources', lambda *args: ['角色甲 角色乙'])
    try:
        rows, _, queries = api()._collected_rows(tmp_path, entry, page, report, state)
    except ValueError:
        rows = None
    assert len(rows or []) == expected
    if rows:
        assert api()._parent_only_values(entry['parent_only'], rows, queries, {head: 'name'}) == [{head: '角色乙'}]


def test_workflow_projection_keeps_each_transition_with_its_source_activity():
    spec = dict(query='nodes', relation_field='activities', separator='\n', target_field={
        'fields': {'节点': 'name', '去向': {'query': 'edges', 'reverse_field': 'from_activity_id',
            'target_field': {'fields': {'目标': 'to_activity_id', '条件': 'domain_final'}, 'separator': ' '}}},
        'separator': '；',
    })
    queries = {'nodes': [{'id': 4, 'name': '科室审批'}, {'id': 7, 'name': '结束'}],
               'edges': [{'id': 9, 'from_activity_id': [4, '科室审批'],
                          'to_activity_id': [7, '结束'], 'domain_final': '金额小于限额'}],
               ('edges', 'from_activity_id'): {4, 7}}
    assert api()._mapped_value({'activities': [4, 7]}, spec, queries) == (
        '节点：科室审批；去向：目标：结束 条件：金额小于限额\n节点：结束；去向：未设置')


def test_root_mapping_follows_verified_parent_ids_and_rejects_missing_or_cyclic_paths():
    mapping = {'query': 'items', 'parent_field': 'parent_id', 'target_field': 'name'}
    rows = [{'id': 1, 'parent_id': False, 'name': '成本中心'},
            {'id': 2, 'parent_id': [1, '成本中心'], 'name': '部门'},
            {'id': 3, 'parent_id': [2, '部门'], 'name': '科室'}]
    assert api()._mapping_valid(mapping)
    assert api()._mapped_value(rows[0], mapping, {'items': rows}) == '成本中心'
    assert api()._mapped_value(rows[2], mapping, {'items': rows}) == '成本中心'
    with pytest.raises(ValueError, match='上级'):
        api()._mapped_value(rows[2], mapping, {'items': [rows[2]]})
    cycle = [{'id': 1, 'parent_id': [2, '部门'], 'name': '甲'},
             {'id': 2, 'parent_id': [1, '甲'], 'name': '乙'}]
    with pytest.raises(ValueError, match='循环'):
        api()._mapped_value(cycle[0], mapping, {'items': cycle})


def test_expanded_relations_export_each_combination_with_its_head(tmp_path, monkeypatch):
    heads = [{'id': 1, 'name': '授权甲', 'users': [1, 2], 'accounts': [10, 11, 12]},
             {'id': 2, 'name': '授权乙', 'users': [3], 'accounts': [12]},
             {'id': 3, 'name': '授权丙', 'users': [], 'accounts': [10]}]
    report, state, _, attachment = configuration(tmp_path, monkeypatch, heads)
    entry = report['configuration_attachments'][0]
    columns = list(entry['field_mapping'])
    entry['field_mapping'] = {column: 'name' for column in columns}
    entry['field_mapping'][columns[1]] = dict(query='users', relation_field='users', target_field='name')
    entry['field_mapping'][columns[2]] = dict(query='accounts', relation_field='accounts', target_field='code')
    entry['expand_relations'] = ['users', 'accounts']
    entry['pages'] = [evidence(tmp_path, report, state, heads, limit=3, span='expand-heads'),
                      evidence(tmp_path, report, state, [], limit=3, offset=3, span='expand-heads-empty')]
    entry['query_review']['evidence_refs'] = [page['evidence_ref'] for page in entry['pages']]
    entry['related_queries'] = {
        'users': {'pages': [evidence(tmp_path, report, state, [
            {'id': 1, 'name': '用户一'}, {'id': 2, 'name': '用户二'}, {'id': 3, 'name': '用户三'}],
            limit=4, span='expand-users')]},
        'accounts': {'pages': [evidence(tmp_path, report, state, [
            {'id': 10, 'code': '1001'}, {'id': 11, 'code': '1002'}, {'id': 12, 'code': '1003'}],
            limit=4, span='expand-accounts')]},
    }
    result = build(tmp_path, report)
    preflight = api().preflight_evidence(tmp_path, report, state)
    page = next(p for p in preflight['pages'] if p['sheet'] == attachment['name'])
    assert page['exportable_row_count'] == 8, page.get('reason')
    assert not any(warning['kind'] == 'expansion' for warning in page['warnings'])
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    sheet = book[attachment['name']]
    header = next(row for row in sheet if any(cell.value == columns[0] for cell in row))
    values = [(sheet.cell(i, 1).value, sheet.cell(i, 2).value, sheet.cell(i, 3).value)
              for i in range(header[0].row + 1, header[0].row + 9)]
    assert values == [('授权甲', user, code) for user in ('用户一', '用户二')
                      for code in ('1001', '1002', '1003')] + [('授权乙', '用户三', '1003'),
                      ('授权丙', '未设置', '1001')]

    entry['related_queries']['accounts'] = {'pages': [evidence(tmp_path, report, state, [
        {'id': 10, 'code': '1001'}, {'id': 11, 'code': '1002'}], limit=3, span='missing-account')]}
    preflight = api().preflight_evidence(tmp_path, report, state)
    page = next(p for p in preflight['pages'] if p['sheet'] == attachment['name'])
    assert page['status'] == 'blocked'
    assert '展开关联缺少完整映射或查询证据' in page['reason']


@pytest.mark.parametrize('rows,status', [([{'id': 1, 'name': '真实系统项'}], '存在'), ([], '空')])
def test_only_complete_context_and_digest_bound_real_rows_are_written(tmp_path, monkeypatch, rows, status):
    report, state, q, attachment = configuration(tmp_path, monkeypatch, rows)
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert result['verified_configuration'][q['question_id']]['status'] == status
    if rows:
        assert any(c.value == '真实系统项' for row in book[attachment['name']] for c in row)
    else:
        assert '已核实无配置' in result['verified_configuration'][q['question_id']]['reason']
    trace = ''.join(p.read_text() for p in tmp_path.rglob('*.jsonl'))
    assert '真实系统项' not in trace


@pytest.mark.parametrize('damage', ['forged', 'pagination', 'mapping', 'scope'])
def test_unverified_configuration_leaves_headers_with_question_reason(tmp_path, monkeypatch, damage):
    report, state, q, attachment = configuration(tmp_path, monkeypatch, [{'id': 1, 'name': '真实系统项'}])
    entry = report['configuration_attachments'][0]
    if damage == 'forged':
        entry['pages'][0]['rows'][0]['name'] = '伪造'
    elif damage == 'pagination':
        entry['pages'][0] = evidence(tmp_path, report, state, [{'id': 1, 'name': '甲'}, {'id': 2, 'name': '乙'}], span='full')
    elif damage == 'mapping':
        entry['mapping_confirmed'] = False
    elif damage == 'scope':
        report['basis']['scope_id'] = '0' * 16
    if damage == 'scope':
        with pytest.raises(ValueError, match='范围|依据'):
            build(tmp_path, report)
        return
    entry['complete'] = True
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert [c.value for row in book[attachment['name']] for c in row if c.value is not None] == attachment['headers']
    assert result['verified_configuration'][q['question_id']]['status'] == '未知'
    assert result['verified_configuration'][q['question_id']]['reason']


def test_query_trace_keeps_only_digest_of_real_rows(tmp_path):
    from dybot.superpowers.engine.tools.runtime import AuditedOdoo
    class Client:
        def search_read(self, *args, **kwargs):
            return [{'id': 1, 'name': '系统业务正文不得落追踪'}]
    store = TraceStore(tmp_path)
    client = AuditedOdoo(Client, store, {'trace_id': 'digest'}, 'dy_odoo_record_search_read', 'span')
    rows = client.search_read('x.configuration', [], ['name'], 100)
    event = next(e for e in store.read('digest') if e['event'] == 'odoo.read')
    assert event['rows_sha256'] == api().rows_digest(rows)
    assert '系统业务正文不得落追踪' not in str(store.read('digest'))


def test_full_pages_require_terminal_page_and_preserve_all_real_records(tmp_path, monkeypatch):
    report, state, q, attachment = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    entry['collection_status'] = 'collected'
    entry['pages'] = [
        evidence(tmp_path, report, state, [{'id': 1, 'name': '甲'}, {'id': 2, 'name': '乙'}], span='page-first'),
        evidence(tmp_path, report, state, [{'id': 3, 'name': '丙'}], offset=2, span='page-last'),
    ]
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert result['verified_configuration'][q['question_id']]['status'] == '存在'
    assert {'甲', '乙', '丙'} <= {c.value for row in book[attachment['name']] for c in row}


def test_blank_report_keeps_explicit_business_scope_without_formal_scope(tmp_path):
    template = load_template('expense')
    result = build(tmp_path, dict(scope='甲院/全院', basis=dict(module='expense', scope_id=None,
        answer_version=None, template_revision=template['revision'])))
    assert result['scope'] == '甲院/全院'
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    metadata = json.loads(book['_dy_inspection']['A1'].value)
    assert metadata['scope'] == '甲院/全院' and metadata['scope_id'] is None
    pending = result['pending_registrations'][0]
    assert json.loads(pending['content'])['data']['scope'] == '甲院/全院'


def test_missing_version_cannot_bypass_existing_formal_scope(tmp_path):
    state = save_answers(tmp_path)
    with pytest.raises(ValueError, match='范围|版本|依据'):
        build(tmp_path, dict(scope=state['scope'], basis=dict(module='expense', scope_id=None,
            answer_version=None, template_revision=state['template_revision'])))


def test_uploaded_business_sheet_stays_in_a_and_is_header_only_in_b(tmp_path):
    from test_qa_uploaded_versions import import_case
    state = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    result = build(tmp_path, make_report(tmp_path, state=state))
    a = load_workbook(tmp_path / 'stage' / result['research_workbook'])
    b = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert a['自定义附件']['A2'].value == '用户上传内容'
    assert [c.value for row in b['自定义附件'] for c in row if c.value is not None] == ['应用名称', '说明', '链接']
    assert b[qa_workbook.ATTACHMENTS_SHEET].sheet_state == 'veryHidden'
    assert b[qa_workbook.ATTACHMENTS_SHEET].max_row == 1
    qid = state['questions'][0]['question_id']
    assert '自定义附件' in result['verified_configuration'][qid]['sheets']


@pytest.mark.parametrize('existing_scope', [False, True])
def test_empty_qa_saves_unknown_presence_with_registered_blank_appendix(tmp_path, monkeypatch, existing_scope):
    from dybot.superpowers.engine import reports, report_word
    monkeypatch.setenv('FEISHU_CODEX_BOT_ID', 'bot-test')
    monkeypatch.setattr('dybot.superpowers.engine.tools.issue_tracking.resolve_module_owners',
                        lambda workspace, bot_id, modules, trace_id, store: {'expense': '刘媛'})
    if existing_scope:
        save_answers(tmp_path)
    template = load_template('expense')
    from dybot.superpowers.engine.qa_basis import configured_environment_info
    from test_report_summary_v25 import narrative
    report = dict(narrative=narrative(), scope='甲院/全院', basis=dict(module='expense', scope_id=None, answer_version=None,
        template_revision=template['revision'], environment='UAT',
        connection_fingerprint=configured_environment_info()['connection_fingerprint']),
        expected_checks=[dict(question_id=q['question_id']) for q in template['questions']],
        records=[dict(configuration_requirement=dict(required=None,reason='尚无确认需求',source_refs=[]), question_id=q['question_id'], answer_revision=None, result='待调研确认', reason='尚无确认答案',
            verification_method='待核验', verified_at=datetime.now(timezone.utc).isoformat(), requirements=[], evidence_refs=[])
            for q in template['questions']])
    report['configuration_attachments'] = [dict(sheet=a['name'], collection_status='incomplete', collection_reason='尚未取得并核实完整系统配置') for a in template['attachments']] + [dict(sheet=qa_workbook.MATERIALS_SHEET, collection_status='incomplete', collection_reason='材料非系统配置')]
    saved = reports.save_delivery(tmp_path, [report], project_name='空白项目')
    assert saved['saved'] is True and saved['evidence_gaps']
    exported = tmp_path / saved['research_xlsx_path']
    parsed = qa_store.parse_qa_workbook(tmp_path, exported)
    assert parsed['base_version'] is None and parsed['answers'] == []
    summary = json.loads((exported.parent / 'summary.json').read_text())
    assert summary['entries'][0]['module_owner'] == '刘媛'
    from docx import Document
    word = Document(tmp_path / saved['word_path'])
    metadata = {row.cells[0].text: row.cells[1].text for row in word.tables[0].rows[1:]}
    assert metadata['模块负责人'] == '刘媛'
    stats = summary['entries'][0]['statistics']
    assert stats['configuration_counts']['未配置—待调研'] == stats['configuration_total']
    assert stats['covered'] == stats['completed'] == 0
    assert sum(stats['configuration_counts'].values()) == stats['configuration_total']


def test_prepare_without_formal_qa_requires_explicit_scope_and_returns_blank_basis(tmp_path):
    from dybot.superpowers.engine.inspection_prepare import prepare_inspection
    prepared = prepare_inspection(tmp_path, 'expense', None, 'UAT', scope='甲院/全院')
    assert prepared['basis']['scope_id'] is None and prepared['basis']['answer_version'] is None
    assert prepared['scope'] == '甲院/全院'
    assert prepared['preparation']['research_ready'] == 0
    with pytest.raises(ValueError, match='范围'):
        prepare_inspection(tmp_path, 'expense', None, 'UAT')
    state = save_answers(tmp_path)
    with pytest.raises(ValueError, match='范围'):
        prepare_inspection(tmp_path, 'expense', None, 'UAT', scope=state['scope'])


def test_delivery_malformed_basis_is_a_parameter_error_before_any_publication(tmp_path):
    from dybot.superpowers.engine import reports
    with pytest.raises(ValueError, match='依据|basis'):
        reports.save_delivery(tmp_path, [dict(basis=[])], project_name='项目')
    assert not list(tmp_path.rglob('*.docx'))


def test_rename_reference_preserves_formula_strings_and_updates_3d_ranges():
    rename = api()._rename_reference
    assert rename('A1="问卷!A1"', '问卷', '巡检清单') == 'A1="问卷!A1"'
    assert rename('SUM(问卷:末页!A1)', '问卷', '巡检清单') == "SUM('巡检清单:末页'!A1)"
    assert rename('SUM(首页:问卷!A1)', '问卷', '巡检清单') == "SUM('首页:巡检清单'!A1)"


@pytest.mark.parametrize('damage', ['missing-a', 'broken-b', 'changed-a'])
def test_delivery_reopens_and_verifies_appendices_after_conversion(tmp_path, monkeypatch, damage):
    from template_qa_helpers import prepared_report as make_report
    monkeypatch.setenv('APP_URL', 'https://example.invalid')
    monkeypatch.setenv('APP_USER', 'test')
    monkeypatch.setenv('APP_PASSWORD', 'test')
    monkeypatch.setenv('DB_NAME', 'UAT')
    from dybot.superpowers.engine import reports, report_word
    report = make_report(tmp_path)
    def convert(source, directory):
        directory = __import__('pathlib').Path(directory)
        a = next(directory.glob('*附录A*.xlsx'))
        b = next(directory.glob('*附录B*.xlsx'))
        if damage == 'missing-a':
            a.unlink()
        elif damage == 'broken-b':
            b.write_bytes(b'broken')
        else:
            book = load_workbook(a)
            book.worksheets[0]['A1'] = '篡改'
            book.save(a)
        pdf = directory / (__import__('pathlib').Path(source).stem + '.pdf')
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(pdf)
        return pdf
    monkeypatch.setattr(report_word, 'convert_word', convert)
    with pytest.raises(ValueError, match='附录|答卷|产物'):
        reports.save_delivery(tmp_path, [report], project_name='项目')
    assert not list((tmp_path / '.dy_superpowers/reports').rglob('*.docx'))


def test_real_rows_replace_uploaded_data_merges(tmp_path, monkeypatch):
    from test_qa_uploaded_versions import import_case
    state = qa_store.commit_qa(tmp_path, 'expense', **import_case(tmp_path))
    report = make_report(tmp_path, state=state)
    identity = dict(configured=True, environment='UAT', connection_fingerprint='a' * 64)
    monkeypatch.setattr('dybot.superpowers.engine.qa_basis.configured_environment_info', lambda: identity)
    report['basis']['connection_fingerprint'] = 'a' * 64
    qid = state['questions'][0]['question_id']
    q = next(q for q in state['questions'] if q['question_id'] == qid)
    answer = state['records'][0]
    rows = [{'id': 1, 'name': '真实项'}]
    context = dict(report['basis'], question_id=qid, answer_revision=answer['revision'])
    store = TraceStore(tmp_path)
    store.append('merged', dict(event='odoo.read', status='ok', tool='dy_odoo_record_search_read',
        operation='search_read', model='x.configuration', span_id='one', trace_context=context,
        domain=[], limit=2, offset=0, result_count=1, rows_sha256=api().rows_digest(rows), active_test=True))
    store.append('merged', dict(event='tool.end', status='ok', tool='dy_odoo_record_search_read', span_id='one'))
    report['records'][0]['verified_at'] = datetime.now(timezone.utc).isoformat()
    report['configuration_attachments'] = [dict(sheet='自定义附件', question_ids=[qid],
        mapping_confirmed=True, field_mapping={h: 'name' for h in ('应用名称', '说明', '链接')},
        pages=[dict(rows=rows, evidence_ref=dict(trace_id='merged', span_id='one', model='x.configuration'))])]
    report['configuration_attachments'][0]['query_review'] = dict(scope_status='verified', access_status='verified',
        scope_reason='上传附件归属当前项目范围', access_reason='已核实读取权限',
        model_reason='实际菜单持久模型', relations_reason='当前模型无关联', domain=[],
        scope_source_refs=[dict(kind='scope', scope_id=state['scope_id'], scope=state['scope'])],
        evidence_refs=[report['configuration_attachments'][0]['pages'][0]['evidence_ref']])
    result = build(tmp_path, report)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert [book['自定义附件'].cell(2, col).value for col in (1, 2, 3)] == ['真实项'] * 3
    assert 'B2:C2' not in {str(r) for r in book['自定义附件'].merged_cells.ranges}


def test_shared_attachment_evidence_must_fit_every_question_verification_time(tmp_path, monkeypatch):
    template = load_template('expense')
    attachment = next(a for a in template['attachments'] if sum(a['name'] in q['attachment_names'] for q in template['questions']) > 1)
    owners = [q for q in template['questions'] if attachment['name'] in q['attachment_names']]
    count = max(template['questions'].index(q) for q in owners) + 1
    state = save_answers(tmp_path, count=count)
    report = make_report(tmp_path, state=state)
    identity = dict(configured=True, environment='UAT', connection_fingerprint='a' * 64)
    monkeypatch.setattr('dybot.superpowers.engine.qa_basis.configured_environment_info', lambda: identity)
    report['basis']['connection_fingerprint'] = 'a' * 64
    rows = [{'id': 1, 'name': '真实项'}]
    primary = owners[0]['question_id']
    answer = next(r for r in state['records'] if r['question_id'] == primary)
    context = dict(report['basis'], question_id=primary, answer_revision=answer['revision'])
    store = TraceStore(tmp_path)
    store.append('shared', dict(event='odoo.read', status='ok', tool='dy_odoo_record_search_read',
        operation='search_read', model='x.configuration', span_id='one', trace_context=context,
        domain=[], limit=2, offset=0, result_count=1, rows_sha256=api().rows_digest(rows), active_test=True))
    store.append('shared', dict(event='tool.end', status='ok', tool='dy_odoo_record_search_read', span_id='one'))
    for record in report['records']:
        if record['question_id'] in [q['question_id'] for q in owners]:
            record['verified_at'] = datetime.now(timezone.utc).isoformat()
    next(r for r in report['records'] if r['question_id'] == owners[-1]['question_id'])['verified_at'] = answer['confirmed_at']
    book = qa_workbook._source_workbook('expense')
    _, columns = qa_workbook.attachment_columns(book[attachment['name']], attachment['headers'])
    report['configuration_attachments'] = [dict(sheet=attachment['name'], question_ids=[q['question_id'] for q in owners],
        mapping_confirmed=True, field_mapping={c['key']: 'name' for c in columns},
        pages=[dict(rows=rows, evidence_ref=dict(trace_id='shared', span_id='one', model='x.configuration'))])]
    result = build(tmp_path, report)
    assert all(result['verified_configuration'][q['question_id']]['status'] == '未知' for q in owners)


def test_pdf_reexport_accepts_only_registered_new_digest(tmp_path, monkeypatch):
    from template_qa_helpers import prepared_report as make_report
    monkeypatch.setenv('APP_URL', 'https://example.invalid')
    monkeypatch.setenv('APP_USER', 'test')
    monkeypatch.setenv('APP_PASSWORD', 'test')
    monkeypatch.setenv('DB_NAME', 'UAT')
    from dybot.superpowers.engine import reports, report_word
    from pypdf import PdfWriter
    counter = [0]
    def convert(source, directory):
        counter[0] += 1
        pdf = __import__('pathlib').Path(directory) / (__import__('pathlib').Path(source).stem + '.pdf')
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.add_metadata({'/Title': str(counter[0])})
        writer.write(pdf)
        return pdf
    monkeypatch.setattr(report_word, 'convert_word', convert)
    result = reports.save_delivery(tmp_path, [make_report(tmp_path)], project_name='项目')
    pdf = tmp_path / result['pdf_path']
    original = pdf.read_bytes()
    snapshot = pdf.with_name('snapshot.json').read_bytes()
    summary = pdf.with_name('summary.json').read_bytes()
    pdf.unlink()
    assert reports.export_report_pdf(tmp_path, 'expense', result['report_id'])[1]
    assert pdf.read_bytes() != original
    assert reports.read_report(tmp_path, 'expense', result['report_id'])
    assert pdf.with_name('snapshot.json').read_bytes() == snapshot
    assert pdf.with_name('summary.json').read_bytes() == summary
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(pdf)
    with pytest.raises(ValueError, match='摘要|登记'):
        reports.read_report(tmp_path, 'expense', result['report_id'])
    with pytest.raises(ValueError, match='摘要|登记'):
        reports.export_report_pdf(tmp_path, 'expense', result['report_id'])


def test_other_explicit_scope_gets_blank_appendices_and_never_uses_existing_answers(tmp_path):
    state = save_answers(tmp_path)
    report = dict(scope='乙院/全院', basis=dict(module='expense', scope_id=None, answer_version=None, template_revision=state['template_revision']))
    result = build(tmp_path, report)
    assert result['scope'] == '乙院/全院' and result['answer_version'] is None
    book = load_workbook(tmp_path / 'stage' / result['research_workbook'])
    column = qa_workbook.answer_column(load_template('expense'))
    assert all(book.worksheets[0].cell(q['row'], column).value is None for q in state['questions'])
    from dybot.superpowers.engine.inspection_prepare import prepare_inspection
    prepared = prepare_inspection(tmp_path, 'expense', None, 'UAT', scope='乙院/全院')
    assert prepared['scope'] == '乙院/全院' and prepared['basis']['answer_version'] is None
    with pytest.raises(ValueError, match='范围'):
        prepare_inspection(tmp_path, 'expense', '0' * 16, 'UAT', scope='乙院/全院')


def test_blank_a_other_scope_upload_does_not_inherit_existing_scope(tmp_path):
    state = save_answers(tmp_path)
    report = dict(scope='乙院/全院', basis=dict(module='expense', scope_id=None, answer_version=None, template_revision=state['template_revision']))
    result = build(tmp_path, report)
    pending = result['pending_registrations'][0]
    registry = tmp_path / pending['path']
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(pending['content'], encoding='utf-8')
    a = tmp_path / 'stage' / result['research_workbook']
    book = load_workbook(a)
    template = load_template('expense')
    first = template['questions'][0]
    book.worksheets[0].cell(first['row'], qa_workbook.answer_column(template), '乙院确认要求')
    book.save(a)
    uploaded = qa_imports.import_upload(tmp_path, a, module='expense')
    assert uploaded['scope'] == '乙院/全院' and uploaded['scope_id'] is None and uploaded['base_version'] is None
    assert uploaded['answers'][0]['expected_revision'] is None


def test_external_hyperlink_is_not_parsed_as_excel_formula(tmp_path, monkeypatch):
    original = qa_workbook._source_workbook
    def source(module):
        book = original(module)
        book.worksheets[0]['A1'].hyperlink = 'https://example.org/a?value="问卷!A1"&query=[a'
        return book
    monkeypatch.setattr(qa_workbook, '_source_workbook', source)
    result = build(tmp_path)
    book = load_workbook(tmp_path / 'stage' / result['configuration_workbook'])
    assert book['巡检清单']['A1'].hyperlink.target == 'https://example.org/a?value="问卷!A1"&query=[a'


def test_main_list_accepts_complete_native_search_and_matching_reads(tmp_path, monkeypatch):
    report, state, question, _ = configuration(tmp_path, monkeypatch, [])
    qid = question['question_id']
    answer = next(item for item in state['records'] if item['question_id'] == qid)
    record = next(item for item in report['records'] if item['question_id'] == qid)
    context = dict(report['basis'], question_id=qid, answer_revision=answer['revision'])
    store = TraceStore(tmp_path)
    pages = []
    for offset, rows in [(0, [{'id': 1, 'name': '甲'}, {'id': 2, 'name': '乙'}]),
                         (2, [{'id': 3, 'name': '丙'}])]:
        search_span, read_span = f'search-{offset}', f'read-{offset}'
        ids = [row['id'] for row in rows]
        store.append('native', dict(event='odoo.read', status='ok', tool='dy_odoo_record_search',
            operation='search', model='x.configuration', span_id=search_span, trace_context=context,
            domain=[], limit=2, offset=offset, result_count=len(ids), rows_sha256=api().rows_digest(ids)))
        store.append('native', dict(event='tool.end', status='ok', tool='dy_odoo_record_search', span_id=search_span))
        store.append('native', dict(event='odoo.read', status='ok', tool='dy_odoo_record_read',
            operation='record_read', model='x.configuration', span_id=read_span, trace_context=context,
            requested_count=len(ids), result_count=len(rows), rows_sha256=api().rows_digest(rows)))
        store.append('native', dict(event='tool.end', status='ok', tool='dy_odoo_record_read', span_id=read_span))
        pages.append(dict(rows=rows, evidence_ref=dict(trace_id='native', span_id=read_span, model='x.configuration'),
                          search_ref=dict(trace_id='native', span_id=search_span, model='x.configuration')))
    record['verified_at'] = datetime.now(timezone.utc).isoformat()
    page = dict(question_ids=[qid], columns=[dict(key='name')])
    entry = dict(question_ids=[qid], mapping_confirmed=True, field_mapping={'name': 'name'}, pages=pages)
    rows, reason = api()._verified_rows(tmp_path, entry, page, report, state, existence_only=True)
    assert rows == [row for part in pages for row in part['rows']], reason
    entry['pages'] = pages[:1]
    rows, _ = api()._verified_rows(tmp_path, entry, page, report, state, existence_only=True)
    assert rows is None
    entry['pages'] = pages
    original_ref = pages[1]['search_ref']
    pages[1]['search_ref'] = pages[0]['search_ref']
    rows, _ = api()._verified_rows(tmp_path, entry, page, report, state, existence_only=True)
    assert rows is None
    pages[1]['search_ref'] = original_ref
    pages[0]['rows'][0]['id'] = 99
    rows, _ = api()._verified_rows(tmp_path, entry, page, report, state, existence_only=True)
    assert rows is None


@pytest.mark.parametrize('page_model', ['dy.expense.page.configuration', 'x.other.configuration'])
def test_document_page_types_follow_each_pages_own_assignment(tmp_path, monkeypatch, page_model):
    report, state, _, _ = configuration(tmp_path, monkeypatch, [])
    entry = report['configuration_attachments'][0]
    sheet = '004｜单据页面清单'
    column = '适用单据类型'
    edit = dict(query='editTypes', reverse_field='module', target_field='name')
    review = dict(query='reviewTypes', reverse_field='review_page_id', target_field='name')
    mapping = dict(fields={'编辑页': edit, '审核页': review}, separator='、')
    rows = [dict(id=i, page_type=kind, document_type='report')
            for i, kind in [(1, 'edit'), (2, 'review'), (3, 'edit')]]
    entry.update(sheet=sheet, collection_status='collected', field_mapping={'页面类型': 'page_type', column: mapping},
                 pages=[evidence(tmp_path, report, state, rows, limit=4, span='pages',
                                 model=page_model)])
    entry['query_review']['evidence_refs'] = [entry['pages'][0]['evidence_ref']]
    docs = [
        dict(id=10, name='差旅报销', module=1, review_page_id=2),
        dict(id=11, name='借款', module=1, review_page_id=False),
        dict(id=12, name='借款', module=1, review_page_id=False),
        dict(id=13, name='会议报销', module=2, review_page_id=1),
    ]
    entry['related_queries'] = {}
    for spec in (edit, review):
        field = spec['reverse_field']
        matches = [doc for doc in docs if doc[field]]
        part = evidence(tmp_path, report, state, matches, limit=5, span=field,
                        domain=[[field, 'in', [1, 2, 3]]], active_test=False, model='dy.expense.document.type')
        entry['related_queries'][spec['query']] = dict(pages=[part])
    page = dict(question_ids=entry['question_ids'], columns=[dict(key=key, header=key) for key in entry['field_mapping']])
    result = api()._collection_projection(tmp_path, entry, page, report, state)
    if page_model == 'x.other.configuration':
        assert 'dy.expense.page.configuration' in result['column_gaps'][column]
        assert result['values'] == [{'页面类型': row['page_type']} for row in rows]
        return
    assert result['column_gaps'] == {}
    assert [row[column] for row in result['values']] == ['差旅报销、借款', '差旅报销', '未设置']
    entry['field_mapping'][column] = 'document_type'
    result = api()._collection_projection(tmp_path, entry, page, report, state)
    assert '关联' in result['column_gaps'][column]
