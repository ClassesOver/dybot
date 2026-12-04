"""调研指引完整投影模板问题，运行结构与审计资料保留各自边界。"""
from pathlib import Path
import re
import pytest
from dybot.superpowers.engine.qa_templates import load_template

SKILL = Path(__file__).parents[2] / 'skills/module-research'


@pytest.mark.parametrize('module', ['expense', 'general-ledger'])
def test_research_guides_only_organize_current_questions_by_configuration_group(module):
    text = (SKILL / 'references' / f'{module}-research-question.md').read_text()
    template = load_template(module)
    assert re.findall(r'^## (.+)$', text, re.M) == ['模块 QA']
    assert not re.findall(r'^#### ', text, re.M)
    assert all(f'#### {q["question_id"]}' not in text for q in template['questions'])
    assert len(re.findall(r'^### ', text, re.M)) == (22 if module == 'expense' else 35)
    assert '\n/\n' not in text
    for q in template['questions']:
        assert q['question_id'] in text
        for path in q['config_path'].splitlines():
            assert path.rstrip('；') in text


def test_local_agent_rules_define_normalization_and_source_boundaries():
    rules = (SKILL.parents[3] / 'AGENTS.md').read_text()
    assert 'docs/research-sources/' in rules and '来源审计信息' in rules
    assert '记忆只属于当前工作区' in rules


def test_general_ledger_skill_reference_excludes_source_audit_metadata():
    text = (SKILL / 'references/general-ledger-research-question.md').read_text()
    for detail in ('来源定位', '验收定位', '来源工作表', 'V2.1', '解析完整性'):
        assert detail not in text


def test_repository_rules_keep_source_audit_in_local_docs():
    rules = (SKILL.parents[3] / 'AGENTS.md').read_text()
    assert 'docs/research-sources/' in rules and '来源审计信息' in rules
