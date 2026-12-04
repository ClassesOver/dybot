"""配置指引须覆盖正式附件输入与数据验收边界。"""
from pathlib import Path


SKILL = Path(__file__).parents[2] / 'skills/configuration/SKILL.md'


def test_configuration_reads_both_confirmed_attachment_locations():
    text = SKILL.read_text()
    for field in ('records[].attachments[].details',
                  'uploaded_attachments[question_id][].details', 'attachment_bindings'):
        assert field in text
    assert '不能仅因历史附件列表为空判定缺附件' in text


def test_configuration_excludes_template_rows_without_dropping_custom_business_keys():
    text = SKILL.read_text()
    for rule in ('返回调研清单', '首列非空', '业务列全空', '无导航列',
                 '模板示例', '重复表头', '不能仅因首列有值而排除', '原始页与行'):
        assert rule in text


def test_configuration_acceptance_uses_data_readback_without_browser():
    text = SKILL.read_text()
    assert '仅当数据回读为 passed' in text
    assert '否则保留数据实际状态' in text
    assert '不执行浏览器验收' in text
    for browser_step in ('Playwright', 'app-browser-operator', '浏览器待验收',
                         '两者均通过', '浏览器仅用于'):
        assert browser_step not in text


def test_configuration_acceptance_reference_has_no_browser_gate():
    text = (SKILL.parent / 'references/acceptance.md').read_text()
    assert '只有全部适用配置的数据回读均通过' in text
    assert '附加业务效果' in text
    assert 'partial 不能当作通过' in text
    for browser_step in ('Playwright', '浏览器验收状态', '截图', '界面验收'):
        assert browser_step not in text


def test_configuration_contract_does_not_require_browser_acceptance():
    text = (SKILL.parents[2] / 'docs/odoo-config-engine.md').read_text()
    assert 'browser_acceptance_status' in text
    assert '不作为配置验收门槛' in text
    assert 'Playwright' not in text
    assert '只有数据与浏览器都通过' not in text
