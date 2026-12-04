import sqlite3
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'src'))
from dybot.superpowers.engine import knowledge
from dybot.superpowers.engine.semantic import SemanticIndex, SemanticUnavailable, chunk_text, rrf_merge


def create_index(path, rows=(), metadata=()):
    import sqlite_vec
    with sqlite3.connect(path) as db:
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        db.executescript('create table metadata(key text primary key,value text);'
            'create table chunks(path text,module text,text text,line_start integer,line_end integer);'
            'create virtual table vectors using vec0(embedding float[2] distance_metric=cosine,module text partition key);')
        db.executemany('insert into metadata values (?,?)',
            [('format', 'semantic-v2'), ('dimensions', '2'), *metadata])
        for row in rows:
            cursor = db.execute('insert into chunks values (?,?,?,?,?)', row[:5])
            db.execute('insert into vectors(rowid,embedding,module) values (?,?,?)',
                       (cursor.lastrowid, struct.pack('<ff', *row[5]), row[1]))


def test_chunk_text_covers_long_input_with_overlap():
    text = ''.join(str(i % 10) for i in range(1000))
    chunks = chunk_text(text, max_chars=240, overlap_chars=40)
    assert chunks
    assert ''.join(piece.text for piece in chunks) != text
    assert chunks[0].start == 0
    assert chunks[-1].end == len(text)
    assert all(piece.end > piece.start for piece in chunks)


def test_rrf_merges_by_file_and_keeps_equal_weight():
    lexical = [{'path': 'a.py', 'summary': 'A'}, {'path': 'b.py', 'summary': 'B'}]
    semantic = [{'path': 'b.py', 'summary': 'B semantic'}, {'path': 'c.py', 'summary': 'C'}]
    result = rrf_merge(lexical, semantic, limit=3)
    assert [row['path'] for row in result] == ['b.py', 'a.py', 'c.py']
    assert result[0]['summary'] == 'B'


def test_semantic_index_rejects_missing_or_mismatched_manifest(tmp_path):
    with pytest.raises(SemanticUnavailable, match='数据库'):
        SemanticIndex(tmp_path / 'missing.sqlite3')
    path = tmp_path / 'bad.sqlite3'
    sqlite3.connect(path).execute('create table metadata (key text, value text)')
    with pytest.raises(SemanticUnavailable, match='版本'):
        SemanticIndex(path)


def test_semantic_index_requires_vector_table_instead_of_scanning_chunks(tmp_path):
    path = tmp_path / 'missing-vectors.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript("create table metadata(key text,value text);"
            'create table chunks(path text,module text,text text,line_start integer,line_end integer);')
        db.execute('insert into metadata values (?,?)', ('format', SemanticIndex.FORMAT))
    with pytest.raises(SemanticUnavailable, match='向量表'):
        SemanticIndex(path)


def test_semantic_index_rejects_previous_format(tmp_path):
    path = tmp_path / 'previous.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('create table metadata(key text,value text)')
        db.execute("insert into metadata values ('format','semantic-v1')")
    with pytest.raises(SemanticUnavailable, match='版本'):
        SemanticIndex(path)


def test_semantic_index_reads_readonly_chunks_and_filters_module(tmp_path):
    path = tmp_path / 'semantic.sqlite3'
    create_index(path, [
        ('repo/a/models/x.py', 'a', 'OCR 导入', 4, 4, [1., 0.]),
        ('repo/b/models/y.py', 'b', '其他', 9, 9, [0., 1.]),
    ], [('bundle_id', 'b' * 24)])

    class Embedder:
        def embed(self, texts):
            return [[1, 0] for _ in texts]

    index = SemanticIndex(path, Embedder(), bundle_id='b' * 24)
    rows = index.search('OCR', module='a')
    assert len(rows) == 1
    assert rows[0]['path'] == 'repo/a/models/x.py'
    assert rows[0]['line'] == 4


def test_remote_embedder_uses_openai_compatible_endpoint_without_leaking_token(monkeypatch):
    from dybot.superpowers.engine.semantic import RemoteEmbedder
    received = {}

    class Reply:
        def raise_for_status(self):
            return None

        def json(self):
            return {'data': [{'embedding': [1.0, 0.0]}]}

    def post(url, **kwargs):
        received.update(url=url, kwargs=kwargs)
        return Reply()

    monkeypatch.setattr('requests.post', post)
    result = RemoteEmbedder('https://embed.example/v1/embeddings', 'secret-token', 'model-a').embed(['问题'])
    assert result == [[1.0, 0.0]]
    assert received['kwargs']['headers']['Authorization'] == 'Bearer secret-token'
    assert received['kwargs']['json'] == {'model': 'model-a', 'input': ['问题']}


def test_remote_embedder_rejects_bad_response_without_returning_secret(monkeypatch):
    from dybot.superpowers.engine.semantic import RemoteEmbedder

    class Reply:
        def raise_for_status(self):
            return None

        def json(self):
            return {'data': []}

    monkeypatch.setattr('requests.post', lambda *args, **kwargs: Reply())
    with pytest.raises(SemanticUnavailable, match='响应') as error:
        RemoteEmbedder('https://embed.example/v1/embeddings', 'secret-token', 'model-a').embed(['问题'])
    assert 'secret-token' not in str(error.value)


def test_hybrid_mode_explicitly_degrades_when_semantic_index_unavailable(monkeypatch):
    monkeypatch.setattr(knowledge, '_source_service', lambda: type('Service', (), {'bundle_id': 'a' * 24})())
    monkeypatch.setattr(knowledge, '_query_result', lambda *args, **kwargs: {'FileCount': 0, 'Files': []})
    monkeypatch.setattr(knowledge, '_semantic_service', lambda: (_ for _ in ()).throw(SemanticUnavailable('模型未安装')))
    result = knowledge.search('报销', knowledge_type='source', retrieval_mode='hybrid')
    assert result['retrieval_mode'] == 'hybrid'
    assert result['actual_retrieval_mode'] == 'lexical'
    assert result['lexical']['status'] == 'ok'
    assert result['semantic']['status'] == 'degraded'
    assert '模型未安装' in result['semantic']['reason']
    assert result['total_known'] is False
    assert result['total_count'] is None


@pytest.mark.parametrize('legacy_token', ['', 'legacy-secret'])
def test_injected_embedding_env_selects_remote_and_allows_empty_token(tmp_path, monkeypatch, legacy_token):
    from dybot.superpowers.engine.semantic import RemoteEmbedder
    for key in ('DY_KNOWLEDGE_EMBEDDING_PROVIDER', 'DY_KNOWLEDGE_EMBEDDING_URL',
                'DY_KNOWLEDGE_EMBEDDING_MODEL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('DY_KNOWLEDGE_EMBEDDING_TOKEN', legacy_token)
    monkeypatch.setenv('EMBEDDING_URL', 'http://embed.example/v1/embeddings')
    monkeypatch.setenv('EMBEDDING_MODEL', 'model-a')
    monkeypatch.setenv('EMBEDDING_TOKEN', '')
    path = tmp_path / 'semantic.sqlite3'
    create_index(path, metadata=[('model_name', 'model-a'), ('bundle_id', 'b' * 24)])
    monkeypatch.setattr(knowledge, 'SEMANTIC_INDEX_PATH', path)
    monkeypatch.setattr(knowledge, '_source_service', lambda: type('Service', (), {'bundle_id': 'b' * 24})())
    knowledge._semantic_service.cache_clear()
    try:
        index = knowledge._semantic_service()
        assert isinstance(index.embedder, RemoteEmbedder)
        assert index.embedder.endpoint == 'http://embed.example/v1/embeddings'
        assert index.embedder.model == 'model-a'
        assert index.embedder.token == ''
        index.db.close()
    finally:
        knowledge._semantic_service.cache_clear()


def test_remote_embedder_omits_authorization_for_empty_token(monkeypatch):
    from dybot.superpowers.engine.semantic import RemoteEmbedder

    def post(url, **kwargs):
        assert 'Authorization' not in kwargs['headers']
        assert kwargs['json'] == {'model': 'model-a', 'input': ['合成测试问题']}
        return type('Reply', (), {'raise_for_status': lambda self: None,
            'json': lambda self: {'data': [{'embedding': [1.0, 0.0]}]}})()

    monkeypatch.setattr('requests.post', post)
    assert RemoteEmbedder('http://embed.example/v1/embeddings', '', 'model-a').embed(
        ['合成测试问题']) == [[1.0, 0.0]]


def test_semantic_search_ranks_entire_index_and_deduplicates_files(tmp_path):
    path = tmp_path / 'semantic.sqlite3'
    create_index(path,
        [(f'a/{i}.py', 'a', '其他', 1, 1, [0., 1.]) for i in range(201)] +
        [('a/match.py', 'a', '移动报销', 4, 4, [1., 0.]),
         ('a/match.py', 'a', '移动报销续', 5, 5, [1., 0.])])
    index = SemanticIndex(path, lambda texts: [[1, 0]])
    try:
        rows = index.search('移动报销', module='a', limit=10)
        assert rows[0]['path'] == 'a/match.py'
        assert sum(r['path'] == 'a/match.py' for r in rows) == 1
    finally:
        index.db.close()


def test_semantic_index_rejects_remote_model_mismatch(tmp_path):
    path = tmp_path / 'semantic.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('create table metadata (key text, value text)')
        db.executemany('insert into metadata values (?, ?)',
            [('format', 'semantic-v2'), ('model_name', 'old-model')])
    with pytest.raises(SemanticUnavailable, match='模型'):
        SemanticIndex(path, model_name='new-model')


def test_vec0_search_filters_before_knn_and_returns_actual_snippet(tmp_path):
    path = tmp_path / 'semantic.sqlite3'
    create_index(path, [('a.py', 'a', '中文源码', 4, 5, [1., 0.]),
                        ('b.py', 'b', '中文源码', 4, 5, [0., 1.])])
    index = SemanticIndex(path, lambda texts: [[1., 0.]])
    try:
        rows = index.search('问题', module='b')
        assert [r['path'] for r in rows] == ['b.py']
        assert rows[0]['snippet'] == '中文源码'
        assert rows[0]['line_end'] == 5
    finally:
        index.db.close()


def test_token_chunks_preserve_unicode_coverage_and_token_limit():
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from dybot.superpowers.engine.semantic import token_chunks
    tokenizer = Tokenizer(WordLevel({'[UNK]': 0}, unk_token='[UNK]'))
    tokenizer.pre_tokenizer = Whitespace()
    text = '中文报销 字段标签 method_name XML节点 😀 ' * 400
    chunks = token_chunks(text, tokenizer)
    assert chunks[0].start == 0 and chunks[-1].end == len(text)
    assert all(len(tokenizer.encode(c.text, add_special_tokens=False).ids) <= 448 for c in chunks)
    assert all(a.start < b.start < a.end for a,b in zip(chunks,chunks[1:]))
    assert all(text[c.start:c.end] == c.text for c in chunks)


def test_token_chunks_large_file_completes_without_quadratic_offset_copying():
    from time import monotonic
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel
    from tokenizers.pre_tokenizers import Whitespace
    from dybot.superpowers.engine.semantic import token_chunks

    tokenizer = Tokenizer(WordLevel({'[UNK]': 0, '字段': 1}, unk_token='[UNK]'))
    tokenizer.pre_tokenizer = Whitespace()
    text = '字段 ' * 100_000
    started = monotonic()
    pieces = token_chunks(text, tokenizer)
    elapsed = monotonic() - started
    assert pieces[0].start == 0 and pieces[-1].end == len(text)
    assert len(pieces) == 261
    assert elapsed < 5, f'30 万字符的切片耗时 {elapsed:.2f} 秒'


def test_remote_embedder_restores_input_order(monkeypatch):
    from dybot.superpowers.engine.semantic import RemoteEmbedder
    payload = {'data': [{'index': 1, 'embedding': [0., 1.]}, {'index': 0, 'embedding': [1., 0.]}]}
    monkeypatch.setattr('requests.post', lambda *a, **kw: type('Reply', (), {
        'raise_for_status':lambda self:None,'json':lambda self:payload})())
    assert RemoteEmbedder('http://embed.example/v1/embeddings', '', 'model-a').embed(
        ['第一片', '第二片']) == [[1., 0.], [0., 1.]]


def test_rrf_keeps_semantic_evidence_for_same_lexical_file():
    rows = rrf_merge([{'path':'a.py','reference':'zoekt:test','summary':'字面命中'}],
        [{'path':'a.py','snippet':'语义片段','line':5,'line_end':6,'semantic_score':.9}],1)
    assert rows[0]['reference'] == 'zoekt:test'
    assert rows[0]['snippet'] == '语义片段'
    assert rows[0]['line'] == 5


def test_rrf_downranks_translation_files():
    rows = [{'path':'repo/a/i18n/zh_CN.po'},{'path':'repo/a/models/config.py'}]
    assert rrf_merge(rows,rows,2)[0]['path'] == 'repo/a/models/config.py'


def test_hybrid_with_direct_lexical_hit_does_not_degrade(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(knowledge,'_source_service',lambda:SimpleNamespace(bundle_id='b'*24))
    monkeypatch.setattr(knowledge,'_query_result',lambda *a,**kw:{'FileCount':1,
        'Files':[{'FileName':'repo/a/models/config.py','LineMatches':[]}]})
    monkeypatch.setattr(knowledge,'_semantic_service',lambda:SimpleNamespace(
        metadata={'coverage':'full','model_name':'model-a'},query_windows=lambda q:[q],
        search=lambda *a,**kw:[]))
    response=knowledge.search('technical_symbol',knowledge_type='source',retrieval_mode='hybrid')
    assert response['semantic']['status']=='ok',response['semantic']
    assert response['actual_retrieval_mode'] == 'hybrid'
    assert response['lexical']['status'] == 'ok'


def test_summary_hybrid_does_not_load_embedding_service(monkeypatch):
    def unavailable():
        raise AssertionError('仅查摘要时不能加载源码或语义服务')
    monkeypatch.setattr(knowledge, '_source_service', unavailable)
    monkeypatch.setattr(knowledge, '_semantic_service', unavailable)
    response = knowledge.search('报销', knowledge_type='summary', retrieval_mode='hybrid')
    assert response['actual_retrieval_mode'] == 'lexical'
    assert response['lexical']['status'] == 'skipped'
    assert response['semantic']['status'] == 'skipped'


def test_semantic_index_serializes_requests_from_mcp_worker_threads(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import time

    path = tmp_path / 'semantic.sqlite3'
    create_index(path, [('repo/a.py', 'a', '报销配置', 1, 1, [1., 0.])])

    class Embedder:
        active = 0
        peak = 0

        def embed(self, texts):
            self.active += 1
            self.peak = max(self.peak, self.active)
            time.sleep(0.03)
            self.active -= 1
            return [[1., 0.]]

    embedder = Embedder()
    index = SemanticIndex(path, embedder)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(index.search, ['报销', '配置', '发票']))
        assert all(rows[0]['path'] == 'repo/a.py' for rows in results)
        assert embedder.peak == 1
    finally:
        index.db.close()


def test_semantic_queue_timeout_does_not_cancel_another_request(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    path = tmp_path / 'semantic.sqlite3'
    create_index(path)
    started = threading.Event()
    release = threading.Event()

    def embed(texts):
        started.set()
        assert release.wait(timeout=20)
        return [[1., 0.]]

    index = SemanticIndex(path, embed)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            active = pool.submit(index.search, '正在执行的请求')
            try:
                assert started.wait(timeout=2)
                before = time.monotonic()
                with pytest.raises(SemanticUnavailable, match='排队超过 10 秒'):
                    index.search('排队请求')
                assert time.monotonic() - before >= 9
            finally:
                release.set()
            assert active.result(timeout=2) == []
        assert index.search('后续请求') == []
    finally:
        index.db.close()
