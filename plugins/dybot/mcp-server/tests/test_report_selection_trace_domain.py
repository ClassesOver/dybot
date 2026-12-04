"""真实 trace 的脱敏文本不能被误当成原始 domain 列表。"""
import pytest

from dybot.superpowers.engine import report_appendices as api
from dybot.superpowers.engine.trace import TraceStore


@pytest.mark.parametrize('model,field,kind,value', [
    ('hr.employee', 'employee_code', 'code', 'E100'),
    ('hr.employee', 'name', 'name', '测试员工'),
    ('res.role', 'name', 'name', '测试角色'),
])
@pytest.mark.parametrize('narrowed', [False, True])
def test_list_collection_compares_native_trace_domain(
        tmp_path, monkeypatch, model, field, kind, value, narrowed):
    rows = [{'id': 7, field: value}]
    # 完整行摘要和分页校验已有独立测试；这里保留真实 trace、名单与范围校验。
    monkeypatch.setattr(api, '_verified_rows', lambda *args, **kwargs: (rows, '已核实'))
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    scope = [['company_id', '=', 3]]
    domain = scope + [[field, '=', value]]
    if narrowed:
        domain.append(['id', '=', 7])
    store = TraceStore(tmp_path)
    store.append('selection', dict(event='odoo.read', status='ok',
        tool='dy_odoo_record_search_read', operation='search_read',
        span_id='read', model=model, domain=domain))
    state = dict(scope_id='scope', scope='测试范围',
        records=[dict(question_id='Q', revision='r1', answer=value)])
    entry = dict(collection_status='collected', field_mapping={'标识': field},
        pages=[dict(evidence_ref=dict(trace_id='selection', span_id='read', model=model))],
        selection=dict(source_refs=[dict(kind='answer', question_id='Q', revision='r1', quote=value)],
            items=[dict(identifier=dict(type=kind, field=field, value=value), matched_ids=[7])],
            scope_domain=scope,
            scope_source_refs=[dict(kind='scope', scope_id='scope', scope='测试范围')]))
    page = dict(business_kind='employee' if model == 'hr.employee' else 'role', question_ids=['Q'])
    if narrowed:
        with pytest.raises(ValueError, match='筛选'):
            api._collected_rows(tmp_path, entry, page, {}, state)
    else:
        collected, _, _ = api._collected_rows(tmp_path, entry, page, {}, state)
        assert collected == [{'id': 7, field: value}]
