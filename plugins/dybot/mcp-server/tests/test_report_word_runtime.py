from datetime import datetime, timezone
from pathlib import Path
import sys
import subprocess
from types import SimpleNamespace

import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
from dybot.superpowers.engine import report_word


@pytest.mark.parametrize('completion_header', ['完成率（%）', '完成率\n（%）'])
def test_table_five_accepts_completion_header_line_break_variants(completion_header):
    doc = Document(report_word.TEMPLATE)
    doc.tables[4].rows[0].cells[-1].text = completion_header

    report_word._validate_template(doc)


def test_v25_template_has_no_attachments_or_authoring_prompts(tmp_path):
    from dybot.superpowers.engine.report_summary import build_entry
    from dybot.superpowers.engine.qa_store import read_qa
    from dybot.superpowers.engine.inspection import validate_inspection
    from template_qa_helpers import make_report
    entries = []
    for module, answer, configuration in [('expense', '费用答卷.xlsx', '配置.xlsx'),
                                           ('general-ledger', '总账答卷.xlsx', '总账配置.xlsx')]:
        report = make_report(tmp_path, module)
        report['records'][-1]['reason'] = '查询分页未完成'
        state = read_qa(tmp_path, module, report['basis']['scope_id'])
        entries.append(build_entry(state, report, validate_inspection(tmp_path, report),
                                   {'research_workbook': answer, 'configuration_workbook': configuration, 'verified_configuration': {r['question_id']: dict(status='存在', reason='排版测试已核实') for r in report['records']}}))
    output = tmp_path / 'report.docx'
    report_word.render_word(output, project='甲项目', report_id='甲项目_系统模块巡检报告_20261109',
                            entries=entries, generated_at=datetime.now(timezone.utc).isoformat())
    doc = Document(output)
    text = '\n'.join(p.text for p in doc.paragraphs) + '\n' + '\n'.join(c.text for t in doc.tables for r in t.rows for c in r.cells)
    assert '【编制提示' not in text and '【模板使用说明' not in text and '【待填】' not in text
    assert '甲项目' in text
    assert '费用答卷.xlsx' not in text and '总账配置.xlsx' not in text
    assert all(not token in text for token in ('APP_URL', 'trace_id', 'span_id'))
    assert '附录' not in text and '见附件' not in text
    assert not any(rel.is_external for rel in doc.part.rels.values())
    assert all(row.cells[0].text.strip() for table in doc.tables for row in table.rows)
    assert all(row.cells[1].text.strip() for index, table in enumerate(doc.tables)
               if index not in {0, 6} for row in table.rows)
    assert all('不匹配' not in cell.text for table in doc.tables for row in table.rows for cell in row.cells[:1])


def test_report_filename_serial_uses_beijing_date_and_keeps_history(tmp_path):
    day = datetime(2026, 11, 9, 23, 30, tzinfo=timezone.utc)
    first = report_word.next_report_stem(tmp_path, '甲项目', '费用模块', day)
    assert first == '甲项目_费用模块巡检报告_20261110'
    (tmp_path / (first + '.docx')).touch()
    second = report_word.next_report_stem(tmp_path, '甲项目', '费用模块', day)
    assert second == first + '_002'


def test_report_pdf_conversion_reports_missing_libreoffice(tmp_path, monkeypatch):
    source = tmp_path / 'report.docx'
    source.touch()
    monkeypatch.delenv('DY_REPORT_LIBREOFFICE', raising=False)
    monkeypatch.setenv('PATH', str(tmp_path))
    with pytest.raises(RuntimeError, match='DY_REPORT_LIBREOFFICE'):
        report_word.convert_word(source, tmp_path)


@pytest.mark.parametrize('name', ['libreoffice', 'soffice'])
def test_libreoffice_is_discovered_on_path(tmp_path, monkeypatch, name):
    executable = tmp_path / name
    executable.touch(mode=0o755)
    monkeypatch.delenv('DY_REPORT_LIBREOFFICE', raising=False)
    monkeypatch.setenv('PATH', str(tmp_path))
    assert report_word._libreoffice_executable() == str(executable)


def test_invalid_libreoffice_override_does_not_silently_fall_back(tmp_path, monkeypatch):
    executable = tmp_path / 'libreoffice'
    executable.touch(mode=0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    monkeypatch.setenv('DY_REPORT_LIBREOFFICE', str(tmp_path / 'missing'))
    with pytest.raises(RuntimeError, match='DY_REPORT_LIBREOFFICE'):
        report_word._libreoffice_executable()


@pytest.mark.parametrize('failure', ['unavailable', 'timeout', 'not_executable'])
def test_uno_python_falls_back_from_uv_to_system_python(monkeypatch, failure):
    monkeypatch.delenv('DY_REPORT_UNO_PYTHON', raising=False)
    monkeypatch.setattr(report_word.sys, 'executable', '/uv/bin/python')

    def probe(command, **kwargs):
        assert command[1] == '-c' and 'import uno' in command[2]
        assert 'com.sun.star.beans' in command[2]
        assert 0 < kwargs['timeout'] <= 10
        if command[0] == '/uv/bin/python':
            if failure == 'timeout':
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            if failure == 'not_executable':
                raise OSError('解释器不可执行')
            return SimpleNamespace(returncode=1)
        assert command[0] == '/usr/bin/python3'
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(report_word.subprocess, 'run', probe)
    assert report_word._uno_python() == '/usr/bin/python3'


@pytest.mark.parametrize('python', ['/path/python3', '/path/python'])
def test_uno_python_discovers_path_fallback(monkeypatch, python):
    monkeypatch.delenv('DY_REPORT_UNO_PYTHON', raising=False)
    monkeypatch.setattr(report_word.sys, 'executable', '/uv/bin/python')
    monkeypatch.setattr(report_word.shutil, 'which', lambda name: '/path/' + name)
    monkeypatch.setattr(report_word.subprocess, 'run',
                        lambda command, **kwargs: SimpleNamespace(returncode=0 if command[0] == python else 1))
    assert report_word._uno_python() == python


def test_explicit_uno_python_is_verified_and_takes_priority(monkeypatch):
    monkeypatch.setenv('DY_REPORT_UNO_PYTHON', '/custom/python')

    def probe(command, **kwargs):
        assert command[0] == '/custom/python'
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(report_word.subprocess, 'run', probe)
    assert report_word._uno_python() == '/custom/python'


def test_invalid_uno_override_does_not_silently_fall_back(monkeypatch):
    monkeypatch.setenv('DY_REPORT_UNO_PYTHON', '/custom/python')

    def probe(command, **kwargs):
        assert command[0] == '/custom/python'
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(report_word.subprocess, 'run', probe)
    with pytest.raises(RuntimeError, match='DY_REPORT_UNO_PYTHON'):
        report_word._uno_python()


def test_missing_uno_reports_required_package(monkeypatch):
    monkeypatch.delenv('DY_REPORT_UNO_PYTHON', raising=False)
    monkeypatch.setattr(report_word.subprocess, 'run', lambda *args, **kwargs: SimpleNamespace(returncode=1))
    with pytest.raises(RuntimeError, match='python3-uno'):
        report_word._uno_python()

def test_research_topics_and_timezone_without_history(tmp_path):
    from dybot.superpowers.engine.report_summary import build_entry
    from dybot.superpowers.engine.qa_store import read_qa
    from dybot.superpowers.engine.inspection import validate_inspection
    from template_qa_helpers import make_report
    report = make_report(tmp_path)
    state = read_qa(tmp_path, 'expense', report['basis']['scope_id'])
    entry = build_entry(state, report, validate_inspection(tmp_path, report),
                        {'research_workbook': 'A.xlsx', 'configuration_workbook': 'B.xlsx', 'verified_configuration': {r['question_id']: dict(status='存在', reason='排版测试已核实') for r in report['records']}})
    path = tmp_path / 'single.docx'
    report_word.render_word(path, project='项目', report_id='项目_费用模块巡检报告_20261109',
                            entries=[entry], generated_at='2026-11-09 20:00:00（北京时间）')
    doc = Document(path)
    assert [c.text for c in doc.tables[3].rows[0].cells] == ['模块', '总结类型', '事项归纳', '影响及下一步']
    assert '首期／不可比' not in str(doc.element.xml)
    assert all('（北京时间）（北京时间）' not in p.text for p in doc.paragraphs)
    assert '（北京时间）（北京时间）' not in doc.tables[0].rows[3].cells[1].text
    assert '总账' not in '\n'.join(c.text for t in doc.tables for r in t.rows for c in r.cells)


def test_statistics_keep_unnecessary_separate_and_recompute_aggregate_ratio(tmp_path):
    from dybot.superpowers.engine.report_summary import build_entry, total_statistics
    from dybot.superpowers.engine.qa_store import read_qa
    from dybot.superpowers.engine.inspection import validate_inspection
    from template_qa_helpers import make_report
    report = make_report(tmp_path)
    state = read_qa(tmp_path, 'expense', report['basis']['scope_id'])
    first = report['records'][0]
    first['result'] = '无需配置'
    first['configuration_requirement'] = dict(required=False, reason='正式记忆明确无需配置',
        source_refs=[dict(kind='answer', question_id=first['question_id'], revision=first['answer_revision'])])
    entry = build_entry(state, report, validate_inspection(tmp_path, report),
                        {'research_workbook': 'A.xlsx', 'configuration_workbook': 'B.xlsx',
                         'verified_configuration': {report['records'][0]['question_id']: {'status': '存在'},
                                                    report['records'][1]['question_id']: {'status': '空'}}})
    stats = entry['statistics']
    assert stats['completion_rate'] == '0/22（0.0%）'
    assert stats['counts']['无需配置'] == 1
    assert stats['counts']['待调研确认'] == len(report['records']) - 1
    assert sum(stats['counts'].values()) == len(report['records'])
    assert stats['configuration_counts']['已配置—待调研'] == 1
    assert stats['configuration_counts']['未配置—待调研'] == 21
    other = dict(entry, module='general-ledger')
    total = total_statistics([entry, other])
    assert total['configuration_total'] == 44
    assert total['configuration_counts']['未配置—待调研'] == 42
    assert total['completion_rate'] == '0/44（0.0%）'
    assert sum(total['configuration_counts'].values()) == 44
