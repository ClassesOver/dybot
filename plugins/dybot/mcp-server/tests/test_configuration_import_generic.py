"""通用 CSV 元数据、类型、默认值和逐行停止合同。"""
import copy
import pytest
from dybot.superpowers.engine import odoo_imports, configuration
from test_configuration_generic import GenericClient
from test_configuration_write import payload
from test_answer_configuration_loop import answer_payload, revised

@pytest.fixture(autouse=True)
def connection(monkeypatch):
    monkeypatch.setenv('APP_URL', 'https://odoo.example.test')
    monkeypatch.setenv('DB_NAME', 'demo')
    monkeypatch.setenv('APP_USER', 'operator')
    monkeypatch.setenv('APP_PASSWORD', 'not-logged')


class ImportClient(GenericClient):
    def fields_get(self, model):
        return copy.deepcopy(self.metadata[model])

def args(**changes):
    result = {'model': 'x.header', 'company_id': 2, 'environment': 'demo',
              'idempotency_key': 'generic-csv', 'csv_data': 'name,count,flag,company_id\n NA ,0,false,3\n'}
    result.update(changes)
    return result

def test_template_discovers_new_model_and_reports_nested_fields(payload):
    result = odoo_imports.template(ImportClient(), args(include_optional=True))
    assert result['fields'] == sorted(result['fields'])
    assert 'required_default' in result['fields'] and 'name' not in result['fields']
    assert 'lines' not in result['fields']
    assert {item['field'] for item in result['excluded_fields']} >= {'lines', 'tags'}

def test_csv_preserves_char_text_and_omits_empty_defaults(payload):
    result = odoo_imports.preview(ImportClient(), args(csv_data='name,count,flag,required_default\n NA ,0,false,\nN/A,,,\nfalse,,,\n'))
    assert result['valid'], result['errors']
    assert result['rows'] == [{'name': ' NA ', 'count': 0, 'flag': False}, {'name': 'N/A'}, {'name': 'false'}]

@pytest.mark.parametrize('header,value', [('count','1.2'), ('amount','NaN'), ('flag','perhaps'),
    ('parent_id','true'), ('lines','[[5,0]]'), ('missing','a'), ('day','2026-02-30')])
def test_csv_bad_values_or_nested_columns_rejected(payload, header, value):
    result = odoo_imports.preview(ImportClient(), args(csv_data=header+'\n'+value+'\n'))
    assert result['valid'] is False

def test_csv_selection_uses_actual_option_value_type(payload):
    result = odoo_imports.preview(ImportClient(), args(csv_data='choice,amount,parent_id\n1,1.25,4\ntwo,0,\n'))
    assert result['valid'], result['errors']
    assert result['rows'] == [{'choice': 1, 'amount': 1.25, 'parent_id': 4}, {'choice': 'two', 'amount': 0.0}]

def test_csv_digest_binds_connection_username(payload, monkeypatch):
    arguments = args()
    monkeypatch.setenv('APP_USER', 'first')
    first = odoo_imports.preview(ImportClient(), arguments)['confirmation_digest']
    monkeypatch.setenv('APP_USER', 'second')
    second = odoo_imports.preview(ImportClient(), arguments)['confirmation_digest']
    assert first != second

def test_csv_stops_after_readback_failure_and_never_replays(tmp_path, payload, monkeypatch):
    monkeypatch.setenv('DB_NAME', 'demo')
    client = ImportClient()
    client.after = lambda c: c.tables['x.header'][19].update(name='ORM改变')
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    arguments = args(csv_data='name\n第一行\n第二行\n')
    arguments.update(confirmed=True, confirmation_digest=odoo_imports.preview(client, arguments)['confirmation_digest'])
    result = odoo_imports.execute(tmp_path, lambda: client, arguments)
    assert result['completed_rows'] == 0 and result['attempted'] == 1 and result['stopped_at_row'] == 1
    assert result['results'][0]['execution_status'] == 'succeeded'
    assert result['results'][0]['data_readback_status'] == 'mismatch'
    assert odoo_imports.execute(tmp_path, lambda: pytest.fail('不得重连'), arguments)['status'] == 'already_attempted'


@pytest.mark.parametrize('switch', [None, '1'])
def test_csv_empty_values_can_rely_on_orm_defaults(tmp_path, payload, monkeypatch, switch):
    if switch is None:
        monkeypatch.delenv('DY_ODOO_CONFIG_WRITE_ENABLED')
    else:
        monkeypatch.setenv('DY_ODOO_CONFIG_WRITE_ENABLED', switch)
    client = ImportClient()
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    arguments = args(csv_data='name,count\n,\n')
    candidate = odoo_imports.preview(client, arguments)
    assert candidate['valid'] and candidate['rows'] == [{}]
    arguments.update(confirmed=True, confirmation_digest=candidate['confirmation_digest'])
    result = odoo_imports.execute(tmp_path, lambda: client, arguments)
    assert result['completed_rows'] == 1


@pytest.mark.parametrize('csv_data', ['name,name\n甲,乙\n', ',name\n甲,乙\n', 'name\n甲,乙\n',
    'name\n"未闭合\n'])
def test_csv_rejects_malformed_headers_and_rows(payload, csv_data):
    assert odoo_imports.preview(ImportClient(), args(csv_data=csv_data))['valid'] is False


@pytest.mark.parametrize('csv_data', ['name\n' + '甲\n' * 101, 'name\n' + '中' * 400000])
def test_csv_rejects_known_limits(payload, csv_data):
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    with pytest.raises(OdooConfigurationError):
        odoo_imports.preview(ImportClient(), args(csv_data=csv_data))


def test_csv_original_contract_journal_is_preserved(tmp_path, payload):
    import json
    from dybot.superpowers.engine.configuration import _journal
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    arguments = args(confirmed=True)
    arguments['confirmation_digest'] = odoo_imports.digest('import', arguments)
    journal = _journal(tmp_path, 'imports-' + arguments['idempotency_key'])
    content = json.dumps({'digest': arguments['confirmation_digest'], 'execution_status': 'unknown'})
    journal.write_text(content)
    with pytest.raises(OdooConfigurationError):
        odoo_imports.execute(tmp_path, lambda: pytest.fail('旧键禁止连接'), arguments)
    assert journal.read_text() == content


def test_csv_confirmation_binds_answer_identity(payload):
    arguments = args(trace_context={'module': 'general-ledger', 'scope_id': 'scope',
        'question_id': 'question', 'template_revision': 'template',
        'answer_revision': 'first', 'environment': 'demo'})
    first = odoo_imports.preview(ImportClient(), arguments)['confirmation_digest']
    arguments['trace_context']['answer_revision'] = 'second'
    assert odoo_imports.preview(ImportClient(), arguments)['confirmation_digest'] != first


def test_csv_stale_answer_is_rejected_before_connection(tmp_path, answer_payload):
    arguments = args(trace_context=answer_payload['trace_context'], confirmed=True)
    arguments['confirmation_digest'] = odoo_imports.preview(ImportClient(), arguments)['confirmation_digest']
    revised(tmp_path, arguments['trace_context'])
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    with pytest.raises(OdooConfigurationError):
        odoo_imports.execute(tmp_path, lambda: pytest.fail('过期答卷不得连接'), arguments)


def test_csv_rows_preserve_answer_binding(tmp_path, answer_payload, monkeypatch):
    client = ImportClient()
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    arguments = args(csv_data='name\n答卷行\n', trace_context=answer_payload['trace_context'], confirmed=True)
    arguments['confirmation_digest'] = odoo_imports.preview(client, arguments)['confirmation_digest']
    result = odoo_imports.execute(tmp_path, lambda: client, arguments)
    assert result['completed_rows'] == 1
    assert result['results'][0]['answer_context'] == arguments['trace_context']


def test_csv_answer_changed_during_preview_never_starts_row(tmp_path, answer_payload):
    client = ImportClient()
    arguments = args(trace_context=answer_payload['trace_context'], confirmed=True)
    arguments['confirmation_digest'] = odoo_imports.preview(client, arguments)['confirmation_digest']
    original = client.fields_get
    def fields(model):
        result = original(model)
        revised(tmp_path, arguments['trace_context'])
        return result
    client.fields_get = fields
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    with pytest.raises(OdooConfigurationError):
        odoo_imports.execute(tmp_path, lambda: client, arguments)
    assert not list((tmp_path / '.dy_superpowers/configuration').glob('*.json'))


def test_csv_binary_cell_within_request_limit_is_parseable(payload):
    value = 'YWFh' * 40000
    result = odoo_imports.preview(ImportClient(), args(csv_data='data\n' + value + '\n'))
    assert result['valid'], result['errors']
    assert result['rows'] == [{'data': value}]


def test_csv_explicitly_disabled_does_not_connect(tmp_path, payload, monkeypatch):
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    monkeypatch.setenv('DY_ODOO_CONFIG_WRITE_ENABLED', '0')
    with pytest.raises(OdooConfigurationError, match='配置导入已关闭'):
        odoo_imports.execute(tmp_path, lambda: pytest.fail('关闭时不得连接'), args(confirmed=True))


@pytest.mark.parametrize('digest', [None, '0' * 64])
def test_confirmed_csv_does_not_require_matching_preview_digest(tmp_path, payload, monkeypatch, digest):
    client = ImportClient()
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    arguments = args(confirmed=True, csv_data='name\n费用页面\n')
    if digest is not None:
        arguments['confirmation_digest'] = digest
    result = odoo_imports.execute(tmp_path, lambda: client, arguments)
    assert result['completed_rows'] == 1
    assert result['results'][0]['data_readback_status'] == 'passed'


def test_csv_still_requires_explicit_confirmation(tmp_path, payload):
    from dybot.superpowers.engine.odoo_jsonrpc import OdooConfigurationError
    arguments = args(confirmed=False)
    with pytest.raises(OdooConfigurationError, match='确认'):
        odoo_imports.execute(tmp_path, lambda: pytest.fail('未确认不得连接'), arguments)


def test_csv_mcp_accepts_confirmed_request_without_digest(tmp_path, payload, monkeypatch):
    import server
    from dybot.superpowers.engine.tools import runtime
    client = ImportClient()
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex'))
    monkeypatch.setattr(configuration, 'OdooReadClient', lambda settings: client)
    monkeypatch.setattr(runtime, 'odoo_client', lambda root: client)
    arguments = args(trace_id='csv-no-digest', confirmed=True, csv_data='name\n费用页面\n')
    result, error = server.execute_engine_tool('dy_odoo_import_execute', arguments, tmp_path)
    assert error is None
    assert result['completed_rows'] == 1
