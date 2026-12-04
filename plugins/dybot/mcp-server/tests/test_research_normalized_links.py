"""指引只投影当前模板调研问题，不投影运行标识或附件结构。"""
from pathlib import Path
import re
import pytest
from dybot.superpowers.engine.qa_templates import load_template

ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize('module,questions,groups', [('expense', 33, 22), ('general-ledger', 42, 35)])
def test_each_group_projects_only_its_original_research_question(module, questions, groups):
    text = (ROOT / f'skills/module-research/references/{module}-research-question.md').read_text()
    template = load_template(module)
    assert len(template['questions']) == questions
    grouped = {}
    for question in template['questions']:
        grouped.setdefault(question['check_order'], []).append(question)
    assert len(grouped) == groups
    sections = re.findall(r'^### ([^\n]+)\n(.*?)(?=^### |\Z)', text, re.M | re.S)
    for key, questions in grouped.items():
        section = next(body for title, body in sections if key in title.split(' ', 1)[0].split('/'))
        for q in questions:
            assert q['question_id'] in section
            if q['question'] != '/':
                assert f"{q['question_id']}：{q['question'].replace(chr(10), '<br>')}" in section
            for path in q['config_path'].splitlines():
                assert path.rstrip('；') in section
    assert '提问要素：' not in text and '原号' not in text
