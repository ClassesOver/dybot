"""V2.5 报告事务发布、回读及重导回归。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import sys

import pytest
from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
import server
from dybot.superpowers.engine import reports, report_word
from dybot.superpowers.engine.inspection import validate_inspection
from template_qa_helpers import prepared_report as make_report, save_answers


@pytest.fixture(autouse=True)
def configured_test_environment(monkeypatch):
    monkeypatch.setenv('APP_URL', 'https://example.invalid')
    monkeypatch.setenv('APP_USER', 'test')
    monkeypatch.setenv('APP_PASSWORD', 'test')
    monkeypatch.setenv('DB_NAME', 'UAT')


@pytest.fixture
def converter(monkeypatch):
    def convert(source, directory):
        path = Path(directory) / (Path(source).stem + '.pdf')
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(path)
        return path
    monkeypatch.setattr(report_word, 'convert_word', convert)
    return convert


def save(root, report, project='甲项目'):
    return server.execute_engine_tool('dy_inspection_report_save', {'trace_id': 'report', 'confirmed': True,
        'project_name': project, 'report': report}, root)


def test_save_rejects_explicit_refusal_or_missing_project_default(tmp_path, monkeypatch):
    monkeypatch.delenv('FEISHU_CODEX_BOT_NAME', raising=False)
    report = make_report(tmp_path)
    for arguments in ({'project_name': '甲项目', 'confirmed': False}, {'confirmed': True}):
        result, error = server.execute_engine_tool('dy_inspection_report_save', dict(trace_id='no', report=report, **arguments), tmp_path)
        assert result is None and error['code'] == -32602
    assert not list((tmp_path / '.dy_superpowers/reports').rglob('*.docx'))


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_missing_bot_name_reports_host_configuration_problem(tmp_path, monkeypatch, module):
    monkeypatch.delenv('FEISHU_CODEX_BOT_NAME', raising=False)
    result, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='missing-bot-name', report=make_report(tmp_path, module)), tmp_path)
    assert result is None and error['code'] == -32602
    assert 'FEISHU_CODEX_BOT_NAME' in error['message'] and '宿主' in error['message']


@pytest.mark.parametrize('field', ['report', 'reports'])
@pytest.mark.parametrize('module,title', [('expense', '费用'), ('general-ledger', '总账')])
def test_single_module_report_saves_without_confirmation_or_project_prompt(tmp_path, monkeypatch, converter, field, module, title):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '巡检机器人')
    report = make_report(tmp_path, module)
    result, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='auto-save', **{field: report if field == 'report' else [report]}), tmp_path)
    assert error is None, error
    assert result['saved'] and result['gate'] == '待确认'
    assert Path(result['word_path']).name.startswith(f'巡检机器人_{title}模块巡检报告_')
    for key in ('word_path', 'pdf_path', 'research_xlsx_path', 'configuration_xlsx_path'):
        assert (tmp_path / result[key]).is_file()
    report['basis']['answer_version'] = 'outdated'
    rejected, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='auto-stale', **{field: report if field == 'report' else [report]}), tmp_path)
    assert rejected is None and error['code'] == -32602


def test_summary_report_saves_without_confirmation(tmp_path, monkeypatch, converter):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '巡检机器人')
    items = [make_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    result, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='summary-auto', reports=items), tmp_path)
    assert error is None, error
    assert result['saved'] and result['gate'] == '待确认'
    assert Path(result['word_path']).name.startswith('巡检机器人_系统模块巡检报告_')
    for key in ('word_path', 'pdf_path'):
        assert (tmp_path / result[key]).is_file()
    assert {item['module'] for item in result['modules']} == {'expense', 'general-ledger'}
    for item in result['modules']:
        for key in ('research_xlsx_path', 'configuration_xlsx_path'):
            assert (tmp_path / item[key]).is_file()
    items[1]['basis']['answer_version'] = 'outdated'
    rejected, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='summary-auto-stale', reports=items), tmp_path)
    assert rejected is None and error['code'] == -32602


@pytest.mark.parametrize('modules', [('expense',), ('general-ledger',), ('expense', 'general-ledger')])
def test_report_respects_explicit_save_refusal(tmp_path, monkeypatch, modules):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '巡检机器人')
    result, error = server.execute_engine_tool('dy_inspection_report_save', dict(
        trace_id='decline-save', reports=[make_report(tmp_path, module) for module in modules], confirmed=False), tmp_path)
    assert result is None and error['code'] == -32602
    assert not list((tmp_path / '.dy_superpowers/reports').rglob('*.docx'))


@pytest.mark.parametrize('multiple,project', [(False, None), (True, None), (False, '指定项目')])
def test_report_project_defaults_to_bot_name(tmp_path, monkeypatch, converter, multiple, project):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '甲院巡检机器人')
    arguments = {'trace_id': 'bot-name', 'confirmed': True}
    if multiple:
        arguments['reports'] = [make_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    else:
        arguments['report'] = make_report(tmp_path)
    if project is not None:
        arguments['project_name'] = project
    result, error = server.execute_engine_tool('dy_inspection_report_save', arguments, tmp_path)
    assert error is None, error
    expected = project or '甲院巡检机器人'
    word = tmp_path / result['word_path']
    assert word.stem.startswith(expected + ('_系统模块巡检报告_' if multiple else '_费用模块巡检报告_'))
    assert Path(result['pdf_path']).stem == word.stem
    document = Document(word)
    text = '\n'.join([p.text for p in document.paragraphs] +
                     [cell.text for table in document.tables for row in table.rows for cell in row.cells])
    assert expected in text
    for name in ('snapshot.json', 'summary.json'):
        assert json.loads((word.parent / name).read_text())['project'] == expected
    for module in result['modules']:
        for key in ('research_xlsx_path', 'configuration_xlsx_path'):
            assert Path(module[key]).name.startswith(word.stem + '_附录')
            assert (tmp_path / module[key]).is_file()


@pytest.mark.parametrize('name', ['', '   ', '../外部', '甲/项目', '甲\n项目', '甲' * 101])
def test_invalid_bot_name_is_rejected_before_publication(tmp_path, monkeypatch, name):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', name)
    with pytest.raises(ValueError, match='项目名称'):
        reports.save_delivery(tmp_path, [make_report(tmp_path)])
    assert not (tmp_path / '.dy_superpowers/reports').exists()


def test_empty_explicit_project_does_not_fall_back_to_bot_name(tmp_path, monkeypatch):
    monkeypatch.setenv('FEISHU_CODEX_BOT_NAME', '机器人')
    with pytest.raises(ValueError, match='项目名称'):
        reports.save_delivery(tmp_path, [make_report(tmp_path)], project_name='')


def test_mcp_forwards_bot_name_to_report_runtime():
    config = json.loads((Path(__file__).parents[2] / '.mcp.json').read_text())
    assert 'FEISHU_CODEX_BOT_NAME' in config['mcpServers']['dy-superpowers-odoo']['env_vars']


def test_v25_publish_has_word_pdf_and_matching_module_appendices(tmp_path, converter):
    result, error = save(tmp_path, make_report(tmp_path))
    assert error is None, error
    word = tmp_path / result['path']
    assert word.suffix == '.docx' and result['word_path'] == result['path']
    assert Path(result['pdf_path']) == Path(result['path']).with_suffix('.pdf')
    assert word.stem.startswith('甲项目_费用模块巡检报告_')
    assert word.is_file() and (tmp_path / result['pdf_path']).is_file()
    assert len(result['modules']) == 1
    module = result['modules'][0]
    assert module['research_xlsx_path'] == result['research_xlsx_path']
    assert module['configuration_xlsx_path'] == result['configuration_xlsx_path']
    a = tmp_path / result['research_xlsx_path']
    b = tmp_path / result['configuration_xlsx_path']
    assert a.name == word.stem + '_附录A_调研清单.xlsx'
    assert b.name == word.stem + '_附录B_配置检查清单.xlsx'
    assert load_workbook(b).worksheets[0].title == '巡检清单'
    from dybot.superpowers.engine.qa_store import parse_qa_workbook
    assert parse_qa_workbook(tmp_path, str(a))['can_write_confirmed'] is False
    assert not list(word.parent.glob('*.md'))
    assert (word.parent / 'snapshot.json').is_file()
    prose = reports.read_report(tmp_path, 'expense', result['report_id'])
    assert '甲院/一期' in prose and '附录A' in prose and '按本期材料核对' in prose
    assert 'scope_id' not in prose and 'trace_id' not in prose
    snapshot = json.loads((word.parent / 'snapshot.json').read_text())
    assert snapshot['format'] == 'dy-inspection-report-v25'
    assert json.loads((word.parent / 'summary.json').read_text())['format'] == 'dy-inspection-report-v25'
    assert snapshot['entries'][0]['report']['basis']['answer_version'] == module['answer_version']


def test_report_repeated_save_and_parallel_publication_keep_history(tmp_path, converter):
    report = make_report(tmp_path)
    first, error = save(tmp_path, report)
    assert error is None
    originals = {p: p.read_bytes() for p in (tmp_path / first['path']).parent.iterdir() if p.is_file()}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: save(tmp_path, report), range(2)))
    assert all(error is None for _, error in results), results
    names = sorted(Path(result['path']).stem for result, _ in results)
    assert names == [Path(first['path']).stem + '_002', Path(first['path']).stem + '_003']
    assert all(path.read_bytes() == content for path, content in originals.items())
    for result, _ in results:
        for key in ('research_xlsx_path', 'configuration_xlsx_path'):
            assert Path(result['path']).stem in Path(result[key]).name


def test_summary_validates_each_module_and_keeps_separate_templates(tmp_path, converter):
    items = [make_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    result, error = server.execute_engine_tool('dy_inspection_report_save', {'trace_id': 'summary', 'confirmed': True,
        'project_name': '甲项目', 'reports': items}, tmp_path)
    assert error is None, error
    assert '系统模块巡检报告' in result['path']
    assert len(result['modules']) == 2
    assert result.get('research_xlsx_path') is None
    for module, label in zip(result['modules'], ('费用', '总账')):
        assert f'_附录A_{label}调研清单.xlsx' in module['research_xlsx_path']
        assert f'_附录B_{label}配置检查清单.xlsx' in module['configuration_xlsx_path']
        assert (tmp_path / module['research_xlsx_path']).is_file()
    items[1]['basis']['answer_version'] = 'outdated'
    rejected, error = server.execute_engine_tool('dy_inspection_report_save', {'trace_id': 'bad-summary', 'confirmed': True,
        'project_name': '甲项目', 'reports': items}, tmp_path)
    assert rejected is None and error['code'] == -32602


def test_summary_rejects_mixed_environments_and_duplicate_modules(tmp_path, converter):
    report = make_report(tmp_path)
    for entries in ([report, report], [report, make_report(tmp_path, 'general-ledger', environment='PROD')]):
        with pytest.raises(ValueError, match='模块|环境'):
            reports.save_delivery(tmp_path, entries, project_name='甲项目')


@pytest.mark.parametrize('failure', ['conversion', 'publish', 'basis'])
def test_failures_publish_nothing_and_retry_uses_first_serial(tmp_path, monkeypatch, converter, failure):
    report = make_report(tmp_path)
    publish = reports._publish_directory
    if failure == 'conversion':
        def fail(*args, **kwargs):
            raise RuntimeError('转换失败')
        monkeypatch.setattr(report_word, 'convert_word', fail)
    elif failure == 'publish':
        monkeypatch.setattr(reports, '_publish_directory', lambda *args: (_ for _ in ()).throw(OSError('发布失败')))
    else:
        def advance(source, directory):
            path = converter(source, directory)
            save_answers(tmp_path, answer='本轮后新的正式要求')
            return path
        monkeypatch.setattr(report_word, 'convert_word', advance)
    with pytest.raises((ValueError, RuntimeError, OSError)):
        reports.save_delivery(tmp_path, [report], project_name='甲项目')
    root = tmp_path / '.dy_superpowers/reports'
    assert not list(root.rglob('*.docx')) and not list(root.rglob('*.pdf')) and not list(root.rglob('*.xlsx'))
    if failure != 'basis':
        monkeypatch.setattr(report_word, 'convert_word', converter)
        monkeypatch.setattr(reports, '_publish_directory', publish)
        monkeypatch.setattr(report_word, 'convert_word', converter)
        result = reports.save_delivery(tmp_path, [report], project_name='甲项目')
        assert not Path(result['path']).stem.endswith('_002')


def test_reexport_uses_saved_word_does_not_change_history_and_rejects_stale_basis(tmp_path, converter):
    result, error = save(tmp_path, make_report(tmp_path))
    assert error is None
    word = tmp_path / result['path']
    before = hashlib.sha256(word.read_bytes()).hexdigest()
    pdf = tmp_path / result['pdf_path']
    pdf.unlink()
    regenerated, created = reports.export_report_pdf(tmp_path, 'expense', result['report_id'])
    assert regenerated == pdf and created
    assert reports.export_report_pdf(tmp_path, 'expense', result['report_id'])[1] is False
    assert hashlib.sha256(word.read_bytes()).hexdigest() == before
    pdf.unlink()
    save_answers(tmp_path, answer='新的正式业务要求')
    with pytest.raises(ValueError, match='版本|依据|合同'):
        reports.export_report_pdf(tmp_path, 'expense', result['report_id'])
    assert not pdf.exists() and hashlib.sha256(word.read_bytes()).hexdigest() == before


def test_report_project_and_identifiers_cannot_escape_workspace(tmp_path, converter):
    report = make_report(tmp_path)
    for name in ('../外部', '/tmp/外部', '甲/项目'):
        with pytest.raises(ValueError):
            reports.save_delivery(tmp_path, [report], project_name=name)
    with pytest.raises(ValueError):
        reports.read_report(tmp_path, 'expense', '../outside')


def test_document_narrative_preserves_module_records_and_snapshot(tmp_path, converter):
    from copy import deepcopy
    from test_report_summary_v25 import narrative
    reports_in = [make_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    before = deepcopy(reports_in)
    content = {key: narrative()[key] for key in ('progress', 'research_summary', 'inspection_summary', 'risk_summary')}
    content['progress'] = '费用应用已核实，总账期间仍待确认。'
    content['priority_actions'] = '优先明确期间范围，再执行配置复核'
    saved = reports.save_delivery(tmp_path, reports_in, project_name='汇总测试', document_narrative=content)
    directory = (tmp_path / saved['word_path']).parent
    snapshot = json.loads((directory / 'snapshot.json').read_text())
    assert snapshot['document_narrative'] == content
    assert [entry['report'] for entry in snapshot['entries']] == before
    assert reports_in == before
    assert content['progress'] in [p.text for p in Document(tmp_path / saved['word_path']).paragraphs]
    assert content['progress'] in reports.read_report(tmp_path,'system',saved['report_id'])


def test_partial_appendix_blocks_only_its_module_delivery_candidate(tmp_path, converter):
    reports_to_save = [make_report(tmp_path, module) for module in ('expense', 'general-ledger')]
    blocked = reports_to_save[1]['configuration_attachments'][0]
    blocked.update(collection_status='incomplete', collection_reason='本轮尚未采集该页')

    result = reports.save_delivery(tmp_path, reports_to_save, project_name='双模块候选核验')

    expense, ledger = result['modules']
    assert expense['configuration_xlsx_path'] in result['delivery_candidate_paths']
    assert ledger['configuration_xlsx_path'] not in result['delivery_candidate_paths']
    assert expense['research_xlsx_path'] in result['delivery_candidate_paths']
    assert ledger['research_xlsx_path'] in result['delivery_candidate_paths']
