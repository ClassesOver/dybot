"""报告版本边界独立于仍受支持的当前答卷格式。"""
import json
from pathlib import Path

import pytest

from dybot.superpowers.engine import reports


@pytest.mark.parametrize('operation', [reports.read_report, reports.export_report_pdf])
@pytest.mark.parametrize('format', [None, 'dy-inspection-report-v23', 'dy-inspection-report-v22', 'dy-inspection-report-v2'])
def test_old_delivery_is_rejected_before_artifacts_are_read(tmp_path, operation, format):
    directory = tmp_path / '.dy_superpowers/reports/expense/2026-11-11/old'
    directory.mkdir(parents=True)
    snapshot = {} if format is None else {'format': format}
    source = json.dumps(snapshot)
    (directory / 'snapshot.json').write_text(source)
    with pytest.raises(ValueError, match='旧版报告不受支持，请重新执行巡检生成 V2.5 报告'):
        operation(tmp_path, 'expense', 'old')
    assert (directory / 'snapshot.json').read_text() == source
    assert list(directory.iterdir()) == [directory / 'snapshot.json']


@pytest.mark.parametrize('operation', [reports.read_report, reports.export_report_pdf])
def test_legacy_markdown_is_rejected_and_preserved(tmp_path, operation):
    directory = tmp_path / '.dy_superpowers/reports/expense'
    directory.mkdir(parents=True)
    path = directory / 'old.md'
    content = '# 历史报告\n\n## 机器可读数据\n```json\n{}\n```\n'
    path.write_text(content)
    with pytest.raises(ValueError, match='旧版报告不受支持，请重新执行巡检生成 V2.5 报告'):
        operation(tmp_path, 'expense', 'old')
    assert path.read_text() == content


def test_legacy_renderers_are_removed():
    for name in ('_v2_data', '_configuration_workbook', '_render_report', '_render_legacy_report',
                 '_export_legacy_pdf', '_read_legacy_report'):
        assert not hasattr(reports, name)


def test_only_v25_report_template_and_renderer_are_shipped():
    package = Path(reports.__file__).parent
    references = package.parents[2] / 'references'
    assert sorted(path.name for path in references.glob('系统模块巡检报告模板_*.docx')) == [
        '系统模块巡检报告模板_V2.5.docx'
    ]
    assert not (package / 'report_pdf.py').exists()


def test_report_path_accepts_chinese_report_id_without_allowing_path_traversal(tmp_path):
    path = reports.report_path(tmp_path, 'system', 'AI测试项目_系统模块巡检报告_20261125')
    assert path == (tmp_path / '.dy_superpowers/reports/system/AI测试项目_系统模块巡检报告_20261125.md')
    with pytest.raises(ValueError, match='模块或报告编号格式不合法'):
        reports.report_path(tmp_path, 'system', '../outside')


@pytest.mark.parametrize('operation', [reports.read_report, reports.export_report_pdf])
def test_delivery_without_snapshot_marker_is_rejected(tmp_path, operation):
    directory = tmp_path / '.dy_superpowers/reports/expense/2026-11-11/old'
    directory.mkdir(parents=True)
    (directory / 'summary.json').write_text('{}')
    with pytest.raises(ValueError, match='旧版报告不受支持，请重新执行巡检生成 V2.5 报告'):
        operation(tmp_path, 'expense', 'old')
