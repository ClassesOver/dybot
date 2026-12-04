"""中文召回只能使用当前索引的翻译，不维护业务词或文件映射。"""
import base64
from types import SimpleNamespace

import pytest

from dybot.superpowers.engine import knowledge


def test_translation_labels_are_matched_in_full_question_and_multiline_entries():
    catalog = '''msgid "Warehouse "
"Code"
msgstr "仓库"
"编码"

msgid "Other Setting"
msgstr "其他设置"

#, fuzzy
msgid "Obsolete Setting"
msgstr "仓库编码"

msgid "Broken"
msgstr "未闭合
'''
    assert knowledge._translation_aliases('如何维护仓库编码？', [catalog]) == [
        ('仓库编码', 'Warehouse Code')]


def test_alias_budget_is_independent_of_catalog_and_entry_order():
    entries = ['msgid "Warehouse %s"\nmsgstr "仓库编码"' % word for word in
               ('Alpha', 'Beta', 'Gamma', 'Delta', 'Epsilon',
                'Zeta', 'Eta', 'Theta', 'Iota', 'Kappa')]
    catalogs = ['\n\n'.join(entries[:5]), '\n\n'.join(entries[5:])]
    reversed_catalogs = ['\n\n'.join(reversed(entries[5:])),
                         '\n\n'.join(reversed(entries[:5]))]
    first = knowledge._translation_aliases('如何维护仓库编码？', catalogs)
    second = knowledge._translation_aliases('如何维护仓库编码？', reversed_catalogs)
    assert len(first) == len(second) == 8
    assert first == second


def test_expanded_source_ties_are_independent_of_backend_order(monkeypatch):
    service = SimpleNamespace(bundle_id='b' * 24)
    catalog = 'msgid "Warehouse Code"\nmsgstr "仓库编码"\n'
    rows = [{'FileName': 'repo/stock/models/warehouse_code_%s.py' % suffix,
             'LineMatches': [{'Line': base64.b64encode(b'warehouse_code\n').decode(),
                              'LineNumber': line}]} for suffix, line in [('a', 3), ('b', 7)]]
    responses = iter([rows, list(reversed(rows))])

    def query(service, expression, limit, *, whole=False):
        if whole:
            return {'FileCount': 1, 'Files': [{
                'FileName': 'repo/stock/i18n/zh_CN.po',
                'Content': base64.b64encode(catalog.encode()).decode()}]}
        return {'FileCount': 2, 'Files': next(responses)}

    monkeypatch.setattr(knowledge, '_query_result', query)
    first, _ = knowledge._translated_sources(service, '如何维护仓库编码？', 'stock')
    second, _ = knowledge._translated_sources(service, '如何维护仓库编码？', 'stock')
    assert len(first) == len(second) == 2
    assert first == second


def test_translation_expansion_keeps_terms_after_first_twelve_words():
    query = '，'.join(['甲乙', '丙丁', '戊己', '庚辛', '壬癸', '天地', '玄黄',
                      '宇宙', '洪荒', '日月', '盈昃', '辰宿', '列张']) + '；仓库编码如何配置？'
    phrases = knowledge._translation_phrases(query)
    assert '仓库编码' in phrases
    assert len(phrases) <= 32
    assert knowledge._translation_phrases('technical_symbol') == []


@pytest.fixture
def indexed_translation(monkeypatch):
    service = SimpleNamespace(bundle_id='b' * 24)
    monkeypatch.setattr(knowledge, '_source_service', lambda: service)
    monkeypatch.setattr(knowledge, '_semantic_service', lambda: SimpleNamespace(
        metadata={}, query_windows=lambda q: [q], search=lambda *a, **kw: []))
    catalog = 'msgid "Warehouse Code"\nmsgstr "仓库编码"\n'
    queries = []

    def query_result(service, expression, limit, *, whole=False):
        queries.append(expression)
        if whole:
            return {'FileCount': 1, 'Files': [{'FileName': 'repo/stock/i18n/zh_CN.po',
                'Content': base64.b64encode(catalog.encode()).decode()}]}
        if 'warehouse' in expression.lower():
            return {'FileCount': 2, 'Files': [
                {'FileName': 'repo/stock/models/order.py', 'LineMatches': [{
                    'Line': base64.b64encode(b'warehouse_code = fields.Char()\n').decode(),
                    'LineNumber': 27}]},
                {'FileName': 'repo/stock/models/warehouse_code.py', 'LineMatches': [{
                    'Line': base64.b64encode(b'class WarehouseCode:\n').decode(),
                    'LineNumber': 8}]}]}
        return {'FileCount': 0, 'Files': []}

    monkeypatch.setattr(knowledge, '_query_result', query_result)
    return queries


def test_hybrid_recalls_translated_identifier_with_real_reference(indexed_translation):
    response = knowledge.search('仓库编码如何维护？', knowledge_type='source',
                                retrieval_mode='hybrid', module='stock', limit=10)
    assert response['results'][0]['path'] == 'repo/stock/models/warehouse_code.py'
    assert response['results'][0]['line'] == 8
    assert response['results'][0]['reference'].startswith('zoekt:' + 'b' * 24 + ':')
    assert response['query_expansions'] == [{'label': '仓库编码', 'alias': 'Warehouse Code'}]
    assert response['actual_retrieval_mode'] == 'hybrid'
    assert response['total_count'] is None
    assert all('stock' in expression for expression in indexed_translation)


def test_lexical_and_summary_do_not_expand_translations(indexed_translation):
    response = knowledge.search('仓库编码如何维护？', knowledge_type='source', retrieval_mode='lexical')
    assert response['results'] == []
    assert not response.get('query_expansions')
    assert not any('i18n' in q or 'warehouse' in q for q in indexed_translation)
    indexed_translation.clear()
    knowledge.search('仓库编码', knowledge_type='summary', retrieval_mode='hybrid')
    assert indexed_translation == []


@pytest.mark.parametrize('semantic_available', [True, False])
def test_overlapping_routes_preserve_evidence_and_degraded_lexical_results(
        indexed_translation, monkeypatch, semantic_available):
    from dybot.superpowers.engine.semantic import SemanticUnavailable

    external_query = knowledge._query_result

    def query(service, expression, limit, *, whole=False):
        if whole or 'warehouse' in expression.lower():
            return external_query(service, expression, limit, whole=whole)
        return {'FileCount': 1, 'Files': [{
            'FileName': 'repo/stock/models/order.py', 'LineMatches': [{
                'Line': base64.b64encode(b'original_evidence = True\n').decode(),
                'LineNumber': 13}]}]}

    def semantic_service():
        if not semantic_available:
            raise SemanticUnavailable('服务不可用')
        return SimpleNamespace(metadata={}, query_windows=lambda q: [q],
            search=lambda *a, **kw: [
                {'path': 'repo/stock/models/warehouse_code.py', 'line': 42,
                 'line_end': 42, 'snippet': 'vector_evidence', 'semantic_score': .9},
                {'path': 'repo/stock/models/vector_only.py', 'line': 3,
                 'line_end': 3, 'snippet': 'other_evidence', 'semantic_score': .8}])

    monkeypatch.setattr(knowledge, '_query_result', query)
    monkeypatch.setattr(knowledge, '_semantic_service', semantic_service)
    reply = knowledge.search('仓库编码如何维护？', knowledge_type='source',
                             retrieval_mode='hybrid', module='stock', limit=10)
    rows = {row['path']: row for row in reply['results']}
    assert len(rows) == len(reply['results'])
    original = rows['repo/stock/models/order.py']
    assert original['summary'] == 'original_evidence = True'
    assert original['line'] == 13
    if semantic_available:
        assert len(rows) == 3
        assert reply['results'][0]['path'] == 'repo/stock/models/warehouse_code.py'
        assert rows['repo/stock/models/warehouse_code.py']['line'] == 42
        assert reply['actual_retrieval_mode'] == 'hybrid'
    else:
        assert len(rows) == 1
        assert reply['actual_retrieval_mode'] == 'lexical'
        assert reply['semantic']['status'] == 'degraded'
