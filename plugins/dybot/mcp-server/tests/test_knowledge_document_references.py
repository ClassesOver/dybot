"""只从实际命中片段追踪唯一源码引用，不把导航文字当实现证据。"""
import base64
import json
import re
from types import SimpleNamespace

import pytest

from dybot.superpowers.engine import knowledge
from dybot.superpowers.engine.semantic import SemanticUnavailable


@pytest.fixture
def referenced_index(monkeypatch):
    state = SimpleNamespace(
        files={'repo/stock/models/inventory_rule.py':
               "# coding: utf-8\nclass InventoryRule:\n"
               "    _name = 'stock.inventory.rule'\n    code = fields.Char()\n"},
        snippet='- `inventory_rule.py`：仓库编码规则定义。\n',
        summary='未命中的全文还介绍了 `unseen.py`：仓库编码。',
        queries=[], extra_rows=[], lexical_rows=[], semantic_available=True, partial=False)
    service = SimpleNamespace(bundle_id='c' * 24)

    def query(service, expression, limit, *, whole=False):
        state.queries.append((expression, whole))
        if not expression.startswith('file:'):
            return {'FileCount': len(state.lexical_rows), 'Files': state.lexical_rows}
        patterns = [json.loads(value) for value in re.findall(r'file:("(?:[^"\\]|\\.)*")', expression)]
        paths = [path for path in state.files if all(re.search(pattern, path, re.I) for pattern in patterns)]
        rows = [{'FileName': path, **({'Content': base64.b64encode(state.files[path].encode()).decode()}
                                     if whole else {})} for path in paths[:limit]]
        return {'FileCount': len(paths), 'Files': rows, 'FilesSkipped': int(state.partial)}

    def semantic_service():
        if not state.semantic_available:
            raise SemanticUnavailable('服务不可用')
        return SimpleNamespace(metadata={}, query_windows=lambda q: [q],
            search=lambda *a, **kw: [
                {'path': 'repo/README.md', 'line': 10, 'line_end': 11,
                 'snippet': state.snippet, 'summary': state.summary, 'semantic_score': .9},
                *state.extra_rows])

    monkeypatch.setattr(knowledge, '_source_service', lambda: service)
    monkeypatch.setattr(knowledge, '_query_result', query)
    monkeypatch.setattr(knowledge, '_semantic_service', semantic_service)
    return state


def hybrid(**kwargs):
    return knowledge.search('仓库编码如何维护？', knowledge_type='source',
                            retrieval_mode='hybrid', **kwargs)


def test_hybrid_follows_snippet_reference_to_actual_source_and_full_readback(referenced_index):
    reply = hybrid()
    target = next((r for r in reply['results'] if r['path'].endswith('inventory_rule.py')), None)
    assert target is not None, '导航命中应补召回唯一的真实源码文件'
    assert target['snippet'] == "class InventoryRule:\n    _name = 'stock.inventory.rule'\n    code = fields.Char()\n"
    assert (target['line'], target['line_end']) == (2, 4)
    assert '仓库编码规则定义' not in target['snippet']
    assert target['reference'].startswith('zoekt:' + 'c' * 24 + ':')
    assert knowledge.read(target['reference'], limit=16000)['content'] == referenced_index.files[target['path']]
    assert reply['actual_retrieval_mode'] == 'hybrid'
    assert reply['total_known'] is False and reply['total_count'] is None


@pytest.mark.parametrize('reference', ['models/inventory_rule.py', 'stock/models/inventory_rule.py',
                                        'repo/stock/models/inventory_rule.py'])
def test_relative_and_repository_paths_resolve_without_reading_entire_document(referenced_index, reference):
    referenced_index.snippet = f'- `{reference}`\n  - 仓库编码规则定义。\n'
    referenced_index.files['repo/stock/models/unseen.py'] = '不在命中片段内的源码\n'
    reply = hybrid()
    paths = [r['path'] for r in reply['results']]
    assert 'repo/stock/models/inventory_rule.py' in paths
    assert 'repo/stock/models/unseen.py' not in paths
    assert not any(whole and 'README' in expression for expression, whole in referenced_index.queries)


def test_markdown_link_is_resolved_from_its_local_description(referenced_index):
    referenced_index.snippet = '- [仓库编码规则](stock/models/inventory_rule.py)\n'
    assert any(r['path'].endswith('inventory_rule.py') for r in hybrid()['results'])


def test_unrelated_neighbour_entry_does_not_inherit_query_relevance(referenced_index):
    referenced_index.files['repo/stock/models/other.py'] = '其他定义\n'
    referenced_index.snippet = ('- `other.py`：其他功能。\n'
                              '- `inventory_rule.py`：仓库编码规则定义。\n')
    paths = [r['path'] for r in hybrid()['results']]
    assert 'repo/stock/models/inventory_rule.py' in paths
    assert 'repo/stock/models/other.py' not in paths


def test_same_line_references_use_separate_descriptions(referenced_index):
    referenced_index.files['repo/stock/models/other.py'] = '打印主题定义\n'
    referenced_index.snippet = ('- `inventory_rule.py`：仓库编码规则；'
                              '`other.py`：打印主题设置。\n')
    paths = [r['path'] for r in hybrid()['results']]
    assert 'repo/stock/models/inventory_rule.py' in paths
    assert 'repo/stock/models/other.py' not in paths


def test_ambiguous_shared_description_is_not_assigned_to_multiple_paths(referenced_index):
    referenced_index.files['repo/stock/models/other.py'] = '其他定义\n'
    referenced_index.snippet = '仓库编码相关：`inventory_rule.py` / `other.py`\n'
    assert [r['path'] for r in hybrid()['results']] == ['repo/README.md']


def test_nested_model_name_is_part_of_file_description(referenced_index):
    referenced_index.snippet = ('- `inventory_rule.py`：基础数据。\n'
                              '  - `stock.inventory.rule`：仓库编码规则定义。\n')
    assert any(r['path'].endswith('inventory_rule.py') for r in hybrid()['results'])


def test_ambiguous_basename_is_not_guessed(referenced_index):
    referenced_index.files['repo/other/models/inventory_rule.py'] = '不同模块的同名实现\n'
    assert [r['path'] for r in hybrid()['results']] == ['repo/README.md']


def test_module_scope_is_applied_before_resolving_reference(referenced_index):
    referenced_index.files['repo/other/models/inventory_rule.py'] = '不同模块的同名实现\n'
    paths = [r['path'] for r in hybrid(module='stock')['results']]
    assert 'repo/stock/models/inventory_rule.py' in paths
    assert 'repo/other/models/inventory_rule.py' not in paths
    assert all('stock' in expression for expression, _ in referenced_index.queries if expression.startswith('file:'))


def test_reference_is_only_resolved_inside_its_document_repository(referenced_index):
    referenced_index.files['other/stock/models/inventory_rule.py'] = '另一个仓库的同名实现\n'
    paths = [r['path'] for r in hybrid()['results']]
    assert 'repo/stock/models/inventory_rule.py' in paths
    assert 'other/stock/models/inventory_rule.py' not in paths


def test_incomplete_lookup_cannot_establish_unique_reference(referenced_index):
    referenced_index.partial = True
    assert [r['path'] for r in hybrid()['results']] == ['repo/README.md']


def test_reference_evidence_replaces_whole_row_without_stale_vector_metadata(referenced_index):
    referenced_index.extra_rows = [{'path': 'repo/stock/models/inventory_rule.py', 'line': 90,
                                   'line_end': 90, 'snippet': '原向量片段', 'semantic_score': .8}]
    reply = hybrid(limit=2)
    target = next(r for r in reply['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 2
    assert target['snippet'].startswith('class InventoryRule:')
    assert 'semantic_score' not in target
    assert len(reply['results']) == len({r['path'] for r in reply['results']}) == 2


def test_reference_is_not_an_extra_vote_against_agreeing_lexical_and_vector_routes(referenced_index):
    referenced_index.lexical_rows = [
        {'FileName': path, 'LineMatches': [{'LineNumber': 1,
         'Line': base64.b64encode('仓库编码执行\n'.encode()).decode()}]}
        for path in ['repo/stock/models/execute.py', 'repo/stock/models/inventory_rule.py']]
    referenced_index.extra_rows = [{'path': 'repo/stock/models/execute.py', 'line': 1,
        'line_end': 1, 'snippet': '仓库编码执行\n', 'semantic_score': .8}]
    reply = hybrid()
    assert reply['results'][0]['path'] == 'repo/stock/models/execute.py'
    assert any(r['path'].endswith('inventory_rule.py') for r in reply['results'])


@pytest.mark.parametrize('mode,kind,available', [('lexical', 'source', True),
                                               ('hybrid', 'summary', True),
                                               ('hybrid', 'source', False)])
def test_lexical_summary_and_semantic_degradation_do_not_follow_references(
        referenced_index, mode, kind, available):
    referenced_index.semantic_available = available
    reply = knowledge.search('仓库编码如何维护？', knowledge_type=kind, retrieval_mode=mode)
    assert not any(r.get('path', '').endswith('inventory_rule.py') for r in reply['results'])
    assert not any(expression.startswith('file:') for expression, _ in referenced_index.queries)


def test_followup_is_bounded_and_does_not_recurse(referenced_index):
    referenced_index.snippet = '\n'.join(f'- `rule_{i}.py`：仓库编码规则定义。' for i in range(12))
    referenced_index.files = {f'repo/stock/models/rule_{i}.py':
                              '# 仓库编码规则\n# `nested.py` 仓库编码\n' for i in range(12)}
    referenced_index.files['repo/stock/models/nested.py'] = '不应递归追踪\n'
    reply = hybrid(limit=20)
    followed = [r for r in reply['results'] if r['path'].endswith('.py')]
    assert 1 <= len(followed) <= 6
    assert not any(r['path'].endswith('nested.py') for r in followed)
    assert len([q for q in referenced_index.queries if q[0].startswith('file:')]) <= 12


def test_model_definition_is_preferred_to_incidental_words_in_extension_method(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    code = fields.Char(string='Code')\n\n"
        "class Extension:\n    _inherit = 'stock.item'\n"
        "    def rebuild_view(self):\n        # 仓库编码维护，仅为相邻扩展\n        return True\n")
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['snippet'].startswith('class InventoryRule:')
    assert "code = fields.Char" in target['snippet']
    assert 'class Extension' not in target['snippet']
    assert target['line_end'] == 3


def test_model_fields_after_short_helper_remain_visible(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    def default_code(self):\n" + ''.join('        pass\n' for _ in range(24))
        + "        return ''\n    code = fields.Char()\n")
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 1
    assert 'code = fields.Char()' in target['snippet']
    assert target['snippet_truncated'] is False


def test_query_matching_model_fields_wins_over_unrelated_method_body(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class Other:\n    _name = 'stock.other'\n"
        "    def helper(self):\n        # 仓库编码维护\n        return True\n\n"
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    # 仓库编码\n    code = fields.Char()\n")
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 7
    assert target['snippet'].startswith('class InventoryRule:')


def test_explicit_method_query_includes_decorator_and_declaration(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n\n"
        "    @api.constrains('code')\n    def check_inventory_code(self):\n"
        "        # 仓库编码维护的校验\n        return bool(self.code)\n")
    reply = knowledge.search('仓库编码的 check_inventory_code 如何实现？',
                             knowledge_type='source', retrieval_mode='hybrid')
    target = next(r for r in reply['results'] if r['path'].endswith('inventory_rule.py'))
    assert (target['line'], target['line_end']) == (4, 7)
    assert target['snippet'].startswith("    @api.constrains('code')\n    def check_inventory_code")
    assert target['snippet_kind'] == 'python_function'
    assert target['snippet_truncated'] is False


def test_long_method_keeps_declaration_and_marks_partial_context(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    def check_inventory_code(self):\n" + ''.join('        pass\n' for _ in range(100))
        + "        return '仓库编码维护'\n")
    reply = knowledge.search('仓库编码的 check_inventory_code 如何实现？',
                             knowledge_type='source', retrieval_mode='hybrid')
    target = next(r for r in reply['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 3
    assert target['snippet'].startswith('    def check_inventory_code(self):')
    assert target['line_end'] - target['line'] + 1 <= 60
    assert target['snippet_truncated'] is True


def test_python_parse_failure_retains_text_evidence_and_explicit_fallback(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = "print '仓库编码维护'\n"
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['snippet'] == "print '仓库编码维护'\n"
    assert target['line'] == target['line_end'] == 1
    assert target['snippet_kind'] == 'text_fallback'


def test_structural_selection_preserves_crlf_and_does_not_evaluate_source(referenced_index):
    text = ("raise RuntimeError('不能执行源码')\r\nclass InventoryRule:\r\n"
            "    _name = 'stock.inventory.rule'\r\n    code = fields.Char()\r\n")
    referenced_index.files['repo/stock/models/inventory_rule.py'] = text
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 2
    assert target['snippet'] == "class InventoryRule:\r\n    _name = 'stock.inventory.rule'\r\n    code = fields.Char()\r\n"
    assert knowledge.read(target['reference'], limit=16000)['content'] == text


@pytest.mark.parametrize('width', [120, 5000])
def test_structural_snippet_has_byte_budget_and_truthful_line_range(referenced_index, width):
    text = ("class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
            + "    description = '" + '仓' * width + "'\n")
    referenced_index.files['repo/stock/models/inventory_rule.py'] = text
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert len(target['snippet'].encode('utf-8')) <= 4096
    assert target['snippet'] in ''.join(text.splitlines(keepends=True)[target['line'] - 1:target['line_end']])
    assert target['snippet_truncated'] is (width == 5000)


def test_function_only_file_keeps_declaration_context(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "import os\n\ndef maintain_inventory():\n    # 仓库编码维护\n    return True\n")
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert (target['line'], target['line_end']) == (3, 5)
    assert target['snippet'].startswith('def maintain_inventory():')
    assert target['snippet_kind'] == 'python_function'


def test_non_python_reference_preserves_text_selection(referenced_index):
    referenced_index.files = {'repo/stock/views/inventory_rule.xml':
                              '<odoo>\n    <!-- 仓库编码维护 -->\n</odoo>\n'}
    referenced_index.snippet = '- `inventory_rule.xml`：仓库编码规则界面。\n'
    target = next(r for r in hybrid()['results'] if r['path'].endswith('.xml'))
    assert target['snippet'] == '    <!-- 仓库编码维护 -->\n</odoo>\n'
    assert (target['line'], target['line_end']) == (2, 3)
    assert target['snippet_kind'] == 'text_fallback'


def test_conditionally_declared_method_body_cannot_outscore_model_fields(referenced_index):
    referenced_index.files['repo/stock/models/inventory_rule.py'] = (
        "class Other:\n    _name = 'stock.other'\n    if True:\n"
        "        def helper(self):\n            # 仓库编码维护\n            return True\n\n"
        "class InventoryRule:\n    _name = 'stock.inventory.rule'\n"
        "    # 仓库编码\n    code = fields.Char()\n")
    target = next(r for r in hybrid()['results'] if r['path'].endswith('inventory_rule.py'))
    assert target['line'] == 8
    assert target['snippet'].startswith('class InventoryRule:')
