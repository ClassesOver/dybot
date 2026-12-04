"""模型引用仅补充可回读的声明证据，不改变主结果排名。"""
import base64
import json
import re
from types import SimpleNamespace

import pytest

from dybot.superpowers.engine import knowledge
from dybot.superpowers.engine.semantic import SemanticUnavailable


@pytest.fixture
def model_index(monkeypatch):
    caller = "def check(self):\n    return self.env['stock.inventory.rule'].search([])\n"
    definition = ("class Other:\n    _name = 'stock.other'\n    # 仓库编码维护\n\n"
                  "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
                  "    is_active = fields.Boolean(compute='_compute_is_active')\n"
                  "    def _compute_is_active(self):\n        return True\n")
    state = SimpleNamespace(
        files={'repo/stock/models/caller.py': caller,
               'repo/stock/models/rule.py': definition},
        rows=[{'path': 'repo/stock/models/caller.py', 'line': 1, 'line_end': 2,
               'snippet': caller, 'semantic_score': .9}],
        queries=[], search_calls=0, disable_definitions=False, partial=False,
        semantic_available=True)
    service = SimpleNamespace(bundle_id='d' * 24)

    def query(service, expression, limit, *, whole=False):
        if not expression.startswith('file:'):
            return {'FileCount': 0, 'Files': []}
        filters = [(prefix, json.loads(value)) for prefix, value in re.findall(
            r'(file:)?("(?:[^"\\]|\\.)*")', expression)]
        content_filters = [value for prefix, value in filters if not prefix]
        state.queries.append((expression, whole, bool(content_filters)))
        paths = [path for path, text in state.files.items() if all(
            re.search(value, path if prefix else text, re.M) for prefix, value in filters)]
        if state.disable_definitions and content_filters:
            paths = []
        return {'FileCount': len(paths),
                'FilesSkipped': int(state.partial and bool(content_filters)),
                'Files': [{'FileName': path, **({'Content': base64.b64encode(
                    state.files[path].encode()).decode()} if whole else {})}
                    for path in paths[:limit]]}

    def semantic_service():
        if not state.semantic_available:
            raise SemanticUnavailable('服务不可用')

        def search(*args, **kwargs):
            state.search_calls += 1
            return state.rows

        return SimpleNamespace(metadata={}, query_windows=lambda q: [q], search=search)

    monkeypatch.setattr(knowledge, '_source_service', lambda: service)
    monkeypatch.setattr(knowledge, '_query_result', query)
    monkeypatch.setattr(knowledge, '_semantic_service', semantic_service)
    return state


def search(**kwargs):
    return knowledge.search('仓库编码如何维护？', knowledge_type='source',
                            retrieval_mode='hybrid', **kwargs)


@pytest.mark.parametrize('snippet', [
    "return self.env['stock.inventory.rule'].search([])\n",
    "rule = fields.Many2one('stock.inventory.rule', string='规则')\n",
    "rule = fields.One2many(comodel_name='stock.inventory.rule', inverse_name='head_id')\n",
    "rule = fields.Many2many(\n    comodel_name='stock.inventory.rule')\n",
    "return self.env[\n    'stock.inventory.rule'\n].search([])\n",
    "_id': value,\n    rule = self.env['stock.inventory.rule']\n",
])
def test_static_model_reference_returns_exact_definition_and_readback(model_index, snippet):
    model_index.rows[0]['snippet'] = snippet
    reply = search()
    related = reply.get('related_sources', [])
    assert len(related) == 1
    evidence = related[0]
    assert evidence['model_reference'] == 'stock.inventory.rule'
    assert evidence['path'] == 'repo/stock/models/rule.py'
    assert evidence['origin_reference'] == reply['results'][0]['reference']
    assert evidence['origin_path'] == 'repo/stock/models/caller.py'
    assert evidence['snippet'].startswith('class InventoryRule:')
    assert (evidence['line'], evidence['line_end']) == (5, 9)
    assert evidence['snippet_kind'] == 'python_class'
    assert 'is_active = fields.Boolean' in evidence['snippet']
    assert '_compute_is_active' in evidence['snippet']
    assert 'semantic_score' not in evidence
    assert knowledge.read(evidence['reference'], limit=16000)['content'] == model_index.files[evidence['path']]
    assert model_index.search_calls == 1, '补充定义不得新增语义请求'


def test_primary_results_and_count_do_not_change(model_index):
    model_index.disable_definitions = True
    baseline = search()
    model_index.disable_definitions = False
    reply = search()
    assert reply['results'] == baseline['results']
    assert reply['count'] == baseline['count'] == 1
    assert reply['related_sources'][0]['path'] not in [r['path'] for r in reply['results']]
    assert reply['total_count'] is None and reply['total_known'] is False


@pytest.mark.parametrize('snippet', [
    "# self.env['stock.inventory.rule']\n",
    '"""示例：\nself.env[\'stock.inventory.rule\']\n"""\n',
    '"""未闭合说明：\nself.env[\'stock.inventory.rule\']\n',
    'example = "self.env[\'stock.inventory.rule\']"\n',
    "model = 'stock.inventory.rule'\n",
    "return self.env[model].search([])\n",
    "return self.env[f'stock.{name}']\n",
    "rule = fields.Many2one('stock.inventory.rule' + suffix)\n",
    "rule = fields.Many2one(comodel_name='stock.inventory.rule' + suffix)\n",
])
def test_comments_strings_and_dynamic_names_are_not_followed(model_index, snippet):
    model_index.rows[0]['snippet'] = snippet
    assert not search().get('related_sources')
    assert not model_index.queries


def test_definition_must_not_come_from_unseen_summary_or_markdown(model_index):
    model_index.rows[0].update(path='repo/README.md', snippet='仓库编码说明',
        summary="self.env['stock.inventory.rule']")
    assert not search().get('related_sources')
    assert not model_index.queries


def test_lookup_is_scoped_before_uniqueness_check(model_index):
    model_index.files['repo/other/models/rule.py'] = model_index.files['repo/stock/models/rule.py']
    model_index.files['other/stock/models/rule.py'] = model_index.files['repo/stock/models/rule.py']
    assert not search().get('related_sources'), '同仓库多定义时不能猜测目标'
    related = search(module='stock')['related_sources']
    assert [row['path'] for row in related] == ['repo/stock/models/rule.py']
    assert all('other/stock/' not in row['path'] for row in related)


@pytest.mark.parametrize('definition', [
    "class Extension:\n    _inherit = 'stock.inventory.rule'\n",
    "class Other:\n    comodel_name = 'stock.inventory.rule'\n",
    "# _name = 'stock.inventory.rule'\n",
    "text = \"_name = 'stock.inventory.rule'\"\n",
    "_name = 'stock.inventory.rule'\n",
    "class Rule:\n    _name = 'stock.inventory.rule'\n    print '旧语法'\n",
    "class A:\n    _name = 'stock.inventory.rule'\nclass B:\n    _name = 'stock.inventory.rule'\n",
])
def test_lookup_requires_a_parsed_class_declaration(model_index, definition):
    model_index.files['repo/stock/models/rule.py'] = definition
    assert not search().get('related_sources')


def test_incomplete_lookup_does_not_claim_unique_definition(model_index):
    model_index.partial = True
    assert not search().get('related_sources')


def test_duplicate_reference_does_not_return_irrelevant_second_hop(model_index):
    model_index.rows[0]['snippet'] *= 3
    model_index.files['repo/stock/models/rule.py'] += "    owner = fields.Many2one('stock.owner')\n"
    model_index.files['repo/stock/models/owner.py'] = "class Owner:\n    _name = 'stock.owner'\n"
    related = search().get('related_sources', [])
    assert [row['model_reference'] for row in related] == ['stock.inventory.rule']
    assert len([q for q in model_index.queries if q[2] and '_name' in q[0]]) == 2


def test_candidate_and_definition_work_is_bounded(model_index):
    model_index.rows[0]['snippet'] = '\n'.join(f"self.env['stock.rule_{i}']" for i in range(30))
    model_index.files = {f'repo/stock/models/rule_{i}.py':
                         f"class Rule:\n    _name = 'stock.rule_{i}'\n" for i in range(30)}
    related = search().get('related_sources', [])
    assert 1 <= len(related) <= 6
    assert len([q for q in model_index.queries if q[2]]) <= 12


def test_related_evidence_is_discarded_before_primary_rows_on_payload_pressure(model_index):
    model_index.files['repo/stock/models/rule.py'] += "    note = '" + '码' * 4000 + "'\n"
    model_index.rows[0]['snippet'] = "self.env['stock.inventory.rule']\n#" + '合' * 20500 + '\n'
    model_index.disable_definitions = True
    baseline = search(limit=50)
    assert baseline['count'] == 1
    model_index.disable_definitions = False
    reply = search(limit=50)
    assert reply['results'] == baseline['results']
    assert reply['count'] == baseline['count']
    assert len(json.dumps(reply, ensure_ascii=False).encode()) <= 65536
    assert reply.get('related_sources_truncated') is True or reply.get('related_sources'), '较短连续片段可在预算内保留'


@pytest.mark.parametrize('mode,kind,available', [('lexical', 'source', True),
                                               ('hybrid', 'summary', True),
                                               ('hybrid', 'source', False)])
def test_lexical_summary_and_degradation_do_not_resolve_models(model_index, mode, kind, available):
    model_index.semantic_available = available
    reply = knowledge.search('仓库编码如何维护？', knowledge_type=kind, retrieval_mode=mode)
    assert not reply.get('related_sources')
    assert not model_index.queries


@pytest.fixture
def recursive_index(model_index):
    model_index.files['repo/stock/models/rule.py'] = (
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    category_id = fields.Many2one('stock.inventory.category')\n")
    model_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    warehouse_code = fields.Char(string='仓库编码')\n"
        "    detail_id = fields.Many2one('stock.inventory.detail')\n")
    model_index.files['repo/stock/models/detail.py'] = (
        "class Detail:\n    _name = 'stock.inventory.detail'\n"
        "    name = fields.Char(string='仓库编码')\n")
    return model_index


def test_second_hop_returns_evidence_chain_but_never_third_hop(recursive_index):
    reply = search()
    related = reply['related_sources']
    assert [r['model_reference'] for r in related] == [
        'stock.inventory.rule', 'stock.inventory.category']
    assert [r['relation_depth'] for r in related] == [1, 2]
    second = related[1]
    assert second['origin_reference'] == related[0]['reference']
    assert second['origin_path'] == 'repo/stock/models/rule.py'
    assert [r['path'] for r in second['reference_chain']] == [
        'repo/stock/models/caller.py', 'repo/stock/models/rule.py',
        'repo/stock/models/category.py']
    assert [r['line'] for r in second['reference_chain']] == [1, 1, 1]
    assert second['relation_query_terms']
    assert reply['related_sources_truncated'] is True, '达到两跳上限须标记尚有未追踪引用'
    assert not any('stock\\\\.inventory\\\\.detail' in q[0] for q in recursive_index.queries)
    assert recursive_index.search_calls == 1
    full = knowledge.read(second['reference'], limit=16000)['content']
    assert second['snippet'] == full


def test_cycle_to_seen_model_is_not_looked_up_or_reported_as_cutoff(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='仓库编码')\n"
        "    parent_id = fields.Many2one('stock.inventory.rule')\n")
    reply = search()
    assert len(reply['related_sources']) == 2
    assert len([q for q in recursive_index.queries if q[2] and '_name' in q[0]]) == 2
    assert reply['related_sources_truncated'] is False


def test_second_hop_does_not_return_model_declared_in_primary_snippet(recursive_index):
    recursive_index.rows[0].update(
        path='repo/stock/models/rule.py', line=1, line_end=3,
        snippet=recursive_index.files['repo/stock/models/rule.py'])
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='仓库编码')\n"
        "    parent_id = fields.Many2one('stock.inventory.rule')\n")
    reply = search()
    assert [r['model_reference'] for r in reply['related_sources']] == ['stock.inventory.category']
    assert len([q for q in recursive_index.queries if q[2] and '_name' in q[0]]) == 1
    assert reply['related_sources_truncated'] is False


@pytest.mark.parametrize('label', ['不相关的说明', 'warehouse_code', 'WAREHOUSE-CODE'])
def test_second_hop_uses_original_question_and_indexed_aliases(recursive_index, monkeypatch, label):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        f"    name = fields.Char(string='{label}')\n")
    monkeypatch.setattr(knowledge, '_translated_sources', lambda *a: (
        [], [{'label': '仓库编码', 'alias': 'Warehouse Code'}]))
    reply = search()
    assert len(reply['related_sources']) == (1 if label == '不相关的说明' else 2)


def test_second_hop_relevance_includes_displayed_structured_section(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n" +
        '    ignored = False\n' * 70 + "    name = fields.Char(string='仓库编码')\n")
    evidence = search()['related_sources'][-1]
    assert evidence['model_reference'] == 'stock.inventory.category'
    assert any('仓库编码' in s['snippet'] for s in evidence['snippet_sections'])


def test_second_hop_keeps_question_terms_after_lexical_twelve_word_limit(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='特殊调整期')\n")
    question = '甲乙丙丁戊己庚辛，天地玄黄宇宙洪荒，日月盈昃辰宿列张；特殊调整期如何维护？'
    reply = knowledge.search(question, knowledge_type='source', retrieval_mode='hybrid')
    assert [r['model_reference'] for r in reply['related_sources']] == [
        'stock.inventory.rule', 'stock.inventory.category']


def test_second_hop_keeps_short_terms_at_end_of_single_long_sentence(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='调整货币')\n")
    question = '编码 名称 状态 日期 员工 部门 科目 凭证 方案 期间 年度 调整 货币如何维护？'
    reply = knowledge.search(question, knowledge_type='source', retrieval_mode='hybrid')
    assert [r['model_reference'] for r in reply['related_sources']] == [
        'stock.inventory.rule', 'stock.inventory.category']


def test_second_hop_accepts_colon_separated_chinese_search_terms(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='仓库货币')\n")
    reply = knowledge.search('仓库:货币', knowledge_type='source', retrieval_mode='hybrid')
    assert [r['model_reference'] for r in reply['related_sources']] == [
        'stock.inventory.rule', 'stock.inventory.category']


def test_second_hop_respects_repository_module_and_uniqueness(recursive_index):
    original = recursive_index.files.pop('repo/stock/models/category.py')
    recursive_index.files['repo/other/models/category.py'] = original
    recursive_index.files['other/stock/models/category.py'] = original
    assert len(search(module='stock')['related_sources']) == 1
    recursive_index.files['repo/stock/models/category.py'] = original
    assert len(search()['related_sources']) == 1, '同仓库有歧义时不猜目标'
    related = search(module='stock')['related_sources']
    assert [r['path'] for r in related] == [
        'repo/stock/models/rule.py', 'repo/stock/models/category.py']


def test_second_hop_is_model_not_file_deduplicated(recursive_index):
    recursive_index.files['repo/stock/models/rule.py'] += recursive_index.files.pop(
        'repo/stock/models/category.py')
    related = search()['related_sources']
    assert [r['model_reference'] for r in related] == [
        'stock.inventory.rule', 'stock.inventory.category']
    assert related[0]['reference'] == related[1]['reference']
    assert related[0]['line'] != related[1]['line']


def test_second_hop_has_separate_work_and_result_budgets(model_index):
    model_index.rows[0]['snippet'] = '\n'.join(f"self.env['stock.rule_{i}']" for i in range(6))
    model_index.files = {f'repo/stock/models/rule_{i}.py':
        f"class Rule:\n    _name = 'stock.rule_{i}'\n"
        f"    child = fields.Many2one('stock.category_{i}')\n" for i in range(6)}
    model_index.files.update({f'repo/stock/models/category_{i}.py':
        f"class Category:\n    _name = 'stock.category_{i}'\n"
        "    code = fields.Char(string='仓库编码')\n" for i in range(6)})
    reply = search()
    related = reply['related_sources']
    assert [r['model_reference'] for r in related[:6]] == [f'stock.rule_{i}' for i in range(6)]
    assert len(related) == 8
    assert [r['relation_depth'] for r in related] == [1] * 6 + [2] * 2
    assert reply['related_sources_truncated'] is True
    assert len([q for q in model_index.queries if q[2] and '_name' in q[0]]) == 12
    assert len([q for q in model_index.queries if q[2]]) <= 24


def test_second_hop_lookup_limit_is_not_reset_for_each_parent(model_index):
    model_index.files['repo/stock/models/rule.py'] += ''.join(
        f"    child_{i} = fields.Many2one('stock.child_{i}')\n" for i in range(30))
    reply = search()
    assert len(reply['related_sources']) == 1
    assert len([q for q in model_index.queries if q[2]]) <= 24, '每层模型/继承与方法查询总预算为24'
    assert reply['related_sources_truncated'] is True


def test_second_hop_prefers_stronger_query_match_over_source_order(recursive_index):
    recursive_index.files['repo/stock/models/rule.py'] += (
        "    weak = fields.Many2one('stock.weak')\n"
        "    strong = fields.Many2one('stock.strong')\n")
    recursive_index.files['repo/stock/models/weak.py'] = (
        "class Weak:\n    _name = 'stock.weak'\n    name = fields.Char(string='仓库')\n")
    recursive_index.files['repo/stock/models/strong.py'] = (
        "class Strong:\n    _name = 'stock.strong'\n    name = fields.Char(string='仓库编码维护')\n")
    related = search()['related_sources']
    assert [r['model_reference'] for r in related] == [
        'stock.inventory.rule', 'stock.strong', 'stock.inventory.category']


def test_second_hop_does_not_change_primary_results(recursive_index):
    recursive_index.disable_definitions = True
    baseline = search()
    recursive_index.disable_definitions = False
    reply = search()
    assert reply['results'] == baseline['results']
    assert reply['count'] == baseline['count']
    assert len(reply['related_sources']) == 2


def test_single_common_word_is_not_enough_for_second_hop(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n"
        "    name = fields.Char(string='仓库')\n")
    reply = search()
    assert len(reply['related_sources']) == 1


def test_related_sections_expose_late_field_with_true_lines(recursive_index):
    recursive_index.files['repo/stock/models/category.py'] = (
        "class Category:\n    _name = 'stock.inventory.category'\n" +
        '    ignored = False\n' * 70 + "    code = fields.Char(string='仓库编码')\n")
    evidence = search()['related_sources'][-1]
    assert evidence['model_reference'] == 'stock.inventory.category'
    assert evidence['relation_score'] > 0
    sections = evidence['snippet_sections']
    assert any(s['kind'] == 'fields' and '仓库编码' in s['snippet'] for s in sections)
    lines = recursive_index.files[evidence['path']].splitlines(keepends=True)
    assert len(sections) <= 3
    for section in sections:
        assert section['snippet'] == ''.join(lines[section['line'] - 1:section['line_end']])
        assert section['line_end'] - section['line'] < 24
    assert sum(len(s['snippet'].encode()) for s in sections) + len(evidence['snippet'].encode()) <= 4096


def test_static_inheritance_returns_extension_method_and_readonly_hint(model_index):
    model_index.files['repo/stock/models/extension.py'] = (
        "class InventoryExtension:\n    _inherit = 'stock.inventory.rule'\n"
        "    def update_warehouse_code(self):\n        # 仓库编码维护\n        return True\n")
    reply = search()
    extension = next(row for row in reply['related_sources'] if row['relation_kind'] == 'inherit_extension')
    assert extension['symbol'] == 'InventoryExtension.update_warehouse_code'
    assert extension['model_reference'] == 'stock.inventory.rule'
    assert extension['reference_chain'][0]['reference'] == reply['results'][0]['reference']
    hints = reply['inspection_hints']
    hint = next(h for h in hints if h['model'] == 'stock.inventory.rule')
    assert 'update_warehouse_code' in hint['methods']
    assert set(hint['suggested_tools']) == {'dy_odoo_model_fields', 'dy_odoo_record_search_read', 'dy_odoo_record_read'}
    assert any(s['reference'] == extension['reference'] for s in hint['sources'])


def test_dynamic_or_unrelated_inheritance_is_not_evidence(model_index):
    model_index.files['repo/stock/models/extension.py'] = (
        "class InventoryExtension:\n    _inherit = 'stock.inventory.rule' + suffix\n"
        "    def update_warehouse_code(self):\n        # 仓库编码维护\n        return True\n")
    assert not any(r.get('relation_kind') == 'inherit_extension' for r in search()['related_sources'])


@pytest.mark.parametrize('override', ["_inherit = dynamic_model", "_name = dynamic_model", "_name: str = 'stock.other'"])
def test_overridden_model_declaration_is_not_static_extension(model_index, override):
    model_index.files['repo/stock/models/extension.py'] = (
        "class Extension:\n    _inherit = 'stock.inventory.rule'\n"
        "    _name = 'stock.inventory.rule'\n"
        f"    {override}\n"
        "    def check(self):\n        # 仓库编码维护\n        return True\n")
    assert not any(r.get('relation_kind') == 'inherit_extension' for r in search().get('related_sources', []))


def test_inherit_primary_is_static_seed_and_never_repeats_own_method(model_index):
    primary = "class Primary:\n    _inherit = 'stock.inventory.rule'\n    def old(self):\n        # 仓库编码维护\n        pass\n"
    model_index.rows[0].update(snippet=primary)
    model_index.files[model_index.rows[0]['path']] = primary
    model_index.files['repo/stock/models/extension.py'] = (
        "class Extension:\n    _inherit = [\n        'stock.inventory.rule',\n    ]\n"
        "    def check(self):\n        # 仓库编码维护\n        return True\n")
    related = search()['related_sources']
    assert [row['symbol'] for row in related] == ['Extension.check']


def test_method_context_never_becomes_model_field_or_method(model_index):
    model_index.files['repo/stock/models/extension.py'] = (
        "class Extension:\n    _inherit = 'stock.inventory.rule'\n"
        "    def check(self):\n" + "        ignored = False\n" * 70 +
        "        local_only = fields.Char(string='仓库编码维护')\n"
        "        def local_helper():\n            pass\n")
    reply = search()
    extension = next(row for row in reply['related_sources'] if row['relation_kind'] == 'inherit_extension')
    assert any(section['kind'] == 'related_context' and 'local_only' in section['snippet']
               for section in extension['snippet_sections'])
    hint = next(row for row in reply['inspection_hints'] if row['model'] == 'stock.inventory.rule')
    assert 'local_only' not in hint['fields']
    assert 'local_helper' not in hint['methods']


def test_actual_method_call_resolves_static_extension_without_model_seed(model_index):
    model_index.rows[0]['snippet'] = 'def run(self):\n    line.refresh_inventory_state()\n'
    model_index.files['repo/stock/models/extension.py'] = (
        "class Extension:\n    _inherit = 'stock.inventory.rule'\n"
        "    def refresh_inventory_state(self):\n        return True\n")
    reply = search()
    extension = reply['related_sources'][0]
    assert extension['symbol'] == 'Extension.refresh_inventory_state'
    assert extension['method_reference'] == 'refresh_inventory_state'
    assert extension['relation_query_terms'] == ['refresh_inventory_state']
    assert extension['model_reference'] == 'stock.inventory.rule'
    assert len([q for q in model_index.queries if 'refresh_inventory_state' in q[0]]) == 1


@pytest.mark.parametrize('snippet', ['# line.refresh_inventory_state()',
                                  "example = 'line.refresh_inventory_state()'",
                                  'getattr(line, method)()'])
def test_method_names_in_comments_strings_or_dynamic_calls_do_not_seed(model_index, snippet):
    model_index.rows[0]['snippet'] = snippet
    assert not search().get('related_sources')
    assert not model_index.queries


def test_partial_snippet_method_seed_skips_docstrings_and_keeps_complete_calls(model_index):
    model_index.rows[0]['snippet'] = (
        ' 残缺片段的首行\n    line.refresh_inventory_state(\n        record.id)\n'
        '    sql = """\nline.fake_method()\n"""\n    broken = (\n')
    model_index.files['repo/stock/models/extension.py'] = (
        "class Extension:\n    _inherit = 'stock.inventory.rule'\n"
        "    def refresh_inventory_state(self, identifier):\n        return True\n"
        "    def fake_method(self):\n        return True\n")
    related = search()['related_sources']
    assert [row['method_reference'] for row in related] == ['refresh_inventory_state']
    assert not any('fake_method' in query[0] for query in model_index.queries)


def test_method_seed_keeps_budget_when_model_references_are_dense(model_index):
    model_index.rows[0]['snippet'] = '\n'.join(
        [*(f"self.env['stock.rule_{i}']" for i in range(12)),
         'line.update_expense_create_entries()'])
    model_index.files['repo/stock/models/bank.py'] = (
        "class BankExtension:\n    _inherit = 'stock.bank.order'\n"
        "    def update_expense_create_entries(self):\n        return True\n")
    reply = search()
    assert any(row.get('method_reference') == 'update_expense_create_entries'
               for row in reply.get('related_sources', []))
    assert len([query for query in model_index.queries if query[2]]) <= 24


def test_same_method_candidates_are_explicit_and_scope_is_applied(model_index):
    model_index.rows[0]['snippet'] = 'line.refresh_inventory_state()\n'
    for repo, module, cls, model in [('repo', 'stock', 'First', 'stock.first'),
                                     ('repo', 'stock', 'Second', 'stock.second'),
                                     ('repo', 'other', 'Other', 'stock.other'),
                                     ('external', 'stock', 'External', 'stock.external')]:
        model_index.files[f'{repo}/{module}/models/{cls}.py'] = (
            f"class {cls}:\n    _inherit = '{model}'\n"
            "    def refresh_inventory_state(self):\n        return True\n")
    related = search(module='stock')['related_sources']
    assert [row['symbol'] for row in related] == ['First.refresh_inventory_state', 'Second.refresh_inventory_state']
    assert all(row['extension_candidates'] == 2 and row['relation_basis'] == 'method_name' for row in related)


def test_method_query_budget_is_shared_and_bounded(model_index):
    model_index.rows[0]['snippet'] = '\n'.join(f'line.method_{i}()' for i in range(30))
    reply = search()
    assert len(model_index.queries) <= 24
    assert reply['related_sources_truncated'] is True


def test_method_seed_does_not_join_invalid_separate_statements(model_index):
    model_index.rows[0]['snippet'] = 'receiver\n.refresh_inventory_state()\n'
    assert not search().get('related_sources')
    assert not model_index.queries


def test_second_hop_method_seed_still_requires_question_relevance(model_index):
    model_index.files['repo/stock/models/rule.py'] += (
        '    def other(self):\n        record.unrelated_action()\n')
    model_index.files['repo/stock/models/other.py'] = (
        "class Other:\n    _inherit = 'stock.unrelated'\n"
        "    def unrelated_action(self):\n        return True\n")
    assert not any(row.get('method_reference') == 'unrelated_action' for row in search()['related_sources'])
