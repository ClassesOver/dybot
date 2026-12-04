"""读取随插件发布的模块调研模板，不依赖原工作簿。"""

import json
from functools import cache
from pathlib import Path

TEMPLATE_DIR = Path(__file__).parent / "data" / "research_templates"
# 报告标题使用的模块中文简称；未登记的模块显示原始标识。
MODULE_LABELS = {"expense": "费用", "general-ledger": "总账"}


@cache
def template_modules() -> tuple[str, ...]:
    """已发布模板的模块标识；模板目录缺失或为空视为安装损坏，立即失败而非返回空清单。"""
    modules = tuple(sorted(path.stem for path in TEMPLATE_DIR.glob("*.json")))
    if not modules:
        raise RuntimeError(f"调研模板未随插件打包：{TEMPLATE_DIR} 下没有模板文件，请重新安装插件")
    return modules


def load_template(module: str) -> dict:
    """返回当前模块模板的独立副本；未知模块不使用默认模板。"""
    if module not in template_modules():
        raise ValueError(f"未知调研模板模块：{module}")
    return json.loads((TEMPLATE_DIR / f"{module}.json").read_text(encoding="utf-8"))


HISTORY_DIR = Path(__file__).parent / 'data' / 'research_template_history'


def template_revisions(module: str) -> tuple[str, ...]:
    """可识别修订仅来自当前模板与随插件打包的历史定义。"""
    current = load_template(module)
    return (current['revision'], *tuple(sorted(path.stem for path in (HISTORY_DIR / module).glob('*.json')
                                              if path.stem != current['revision'])))


def load_template_revision(module: str, revision: str) -> dict:
    """严格按模块和修订读取独立副本，未知修订不退回当前模板。"""
    current = load_template(module)
    if revision == current['revision']:
        return current
    if not isinstance(revision, str) or revision not in template_revisions(module):
        raise ValueError(f'未知调研模板修订：{module}/{revision}')
    template = json.loads((HISTORY_DIR / module / f'{revision}.json').read_text(encoding='utf-8'))
    if template.get('module') != module or template.get('revision') != revision:
        raise ValueError('历史模板定义身份损坏')
    return template


def _normalized(value):
    if isinstance(value, str):
        return ' '.join(value.split())
    if isinstance(value, list):
        return [_normalized(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalized(item) for key, item in value.items()}
    return value


def _attachment_definition(page):
    # 页名、坐标和示例仅用于展示；字段顺序及必填标记属于业务定义。
    return _normalized({key: value for key, value in page.items()
                        if key not in ('name', 'columns', 'example_row_hashes', 'example_row_value_hashes')})


def attachment_mapping(old_template, new_template):
    """仅返回字段定义唯一相等的附件页映射。"""
    result = {}
    for old in old_template['attachments']:
        signature = _attachment_definition(old)
        sources = [page for page in old_template['attachments'] if _attachment_definition(page) == signature]
        targets = [page for page in new_template['attachments'] if _attachment_definition(page) == signature]
        if len(sources) == len(targets) == 1:
            result[old['name']] = targets[0]['name']
    return result


def _business_question(template: dict, question: dict, _seen=()) -> dict:
    qid = question['question_id']
    if qid in _seen:
        raise ValueError('附件复用定义存在循环引用')
    fields = ('question', 'extraction_guide', 'config_item', 'config_path',
              'attachment_requirement', 'attachment_policy', 'attachment_instruction')
    result = {key: question.get(key) for key in fields}
    pages = {page['name']: page for page in template['attachments']}
    names = question.get('attachment_names', [])
    result['attachment_fields'] = [_attachment_definition(pages[name]) if name in pages
                                   else {'missing_page': name} for name in names]
    # 仅附件链接展示说明可替换页名；题文、配置路径和填写要求中的同词仍是业务含义。
    for key in ('attachment_instruction',):
        if isinstance(result[key], str):
            for index, name in sorted(enumerate(names), key=lambda pair: -len(pair[1])):
                result[key] = result[key].replace(name, f'<附件{index}>')
    reuse = question.get('reuse_question_id')
    if reuse:
        targets = [q for q in template['questions'] if q['question_id'] == reuse]
        result['reuse_definition'] = (_business_question(template, targets[0], (*_seen, qid))
                                      if len(targets) == 1 else {'missing_question': reuse})
        for key in ('attachment_instruction',):
            if isinstance(result[key], str):
                result[key] = result[key].replace(reuse, '<复用问题>')
    return _normalized(result)


def question_mapping(old_template: dict, new_template: dict) -> dict[str, str]:
    """模块内按业务定义建立唯一一对一映射；不以复用题号推断身份。"""
    if old_template['module'] != new_template['module']:
        return {}
    def grouped(template):
        result = {}
        for question in template['questions']:
            signature = json.dumps(_business_question(template, question), sort_keys=True, ensure_ascii=False)
            result.setdefault(signature, []).append(question['question_id'])
        return result
    old, new = grouped(old_template), grouped(new_template)
    mapping = {sources[0]: new[signature][0] for signature, sources in old.items()
               if len(sources) == 1 and len(new.get(signature, [])) == 1}
    old_questions = {q['question_id']: q for q in old_template['questions']}
    new_questions = {q['question_id']: q for q in new_template['questions']}
    while True:
        invalid = [source for source, target in mapping.items()
                   if old_questions[source].get('reuse_question_id')
                   and mapping.get(old_questions[source]['reuse_question_id'])
                   != new_questions[target].get('reuse_question_id')]
        if not invalid:
            return mapping
        for source in invalid:
            del mapping[source]


def question_compatible(old_template: dict, new_template: dict, question_id: str,
                        target_question_id: str | None = None) -> bool:
    """兼容旧调用；显式目标题号可用于核对跨题号映射。"""
    return question_mapping(old_template, new_template).get(question_id) == (target_question_id or question_id)
