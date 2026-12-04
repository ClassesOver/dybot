"""报告回读与重导按快照处理，不把汇总标识作为调研模块迁移。"""
from unittest.mock import Mock

import pytest

from dybot.superpowers.engine import qa_migrations, tools


@pytest.mark.parametrize('name', ['dy_inspection_report_read', 'dy_inspection_report_export_pdf'])
@pytest.mark.parametrize('module', ['system', 'expense'])
def test_saved_report_operations_do_not_migrate_research(tmp_path, monkeypatch, name, module):
    migration = Mock(side_effect=AssertionError('回读历史报告不应迁移答卷'))
    monkeypatch.setattr(qa_migrations, 'ensure_migrated', migration)
    description, schema, _ = tools.TOOL_REGISTRY[name]
    handler = Mock(return_value='报告内容')
    monkeypatch.setitem(tools.TOOL_REGISTRY, name, (description, schema, handler))
    arguments = dict(trace_id='v25-read', module=module, report_id='测试_系统模块巡检报告_20261112')
    assert tools.dispatch_tool(name, arguments, tmp_path, None, 'span') == '报告内容'
    migration.assert_not_called()
    handler.assert_called_once_with(name, arguments, tmp_path, None, 'span')
