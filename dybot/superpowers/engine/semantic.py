"""可选的本地语义索引；缺少预构建产物时只报告降级，不现场下载或编译。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import math
import sqlite3
import struct
import threading
from typing import Any, Iterable

from .endpoints import _origin


class SemanticUnavailable(ValueError):
    """语义索引或本地模型不能安全使用。"""


class RemoteEmbedder:
    """OpenAI 兼容的远程 embeddings provider；不持久化输入或响应。"""

    def __init__(self, endpoint: str, token: str, model: str, timeout: float = 10.0):
        try:
            _origin(endpoint)
        except ValueError as exc:
            raise SemanticUnavailable('远程 embedding 地址无效') from exc
        if not model:
            raise SemanticUnavailable('远程 embedding 配置不完整')
        self.endpoint, self.token, self.model, self.timeout = endpoint, token, model, timeout

    def embed(self, texts: list[str]) -> list[list[float]]:
        try:
            import requests
            headers = {'Content-Type': 'application/json'}
            if self.token:
                headers['Authorization'] = f'Bearer {self.token}'
            with requests.Session() as session:
                session.trust_env = False
                response = session.post(
                    self.endpoint,
                    headers=headers,
                    json={'model': self.model, 'input': texts},
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            response.raise_for_status()
            payload = response.json()
            data = payload['data']
            if any('index' in item for item in data):
                if sorted(item.get('index', -1) for item in data) != list(range(len(texts))):
                    raise ValueError('响应索引不完整')
                data = sorted(data, key=lambda item: item['index'])
            values = [item['embedding'] for item in data]
            if len(values) != len(texts) or not all(isinstance(item, list) and item and
                    all(type(x) in (int, float) and math.isfinite(x) for x in item) and
                    any(x != 0 for x in item) for item in values):
                raise ValueError('响应数量或向量格式不符')
            return values
        except SemanticUnavailable:
            raise
        except ValueError as exc:
            raise SemanticUnavailable('远程 embedding 响应无效') from exc
        except Exception as exc:
            raise SemanticUnavailable(f'远程 embedding 请求失败：{type(exc).__name__}') from exc


@dataclass(frozen=True)
class TextChunk:
    text: str
    start: int
    end: int


def token_chunks(text: str, tokenizer: Any, max_tokens: int = 448, overlap: int = 64) -> list[TextChunk]:
    """按本地 tokenizer 的字符偏移分窗，每片重新校验，不启用自动截断。"""
    if not text:
        return []
    if max_tokens <= overlap or overlap < 0:
        raise ValueError('切片边界无效')
    encoded = tokenizer.encode(text, add_special_tokens=False)
    ids, offsets = encoded.ids, encoded.offsets
    if not ids:
        return [TextChunk(text, 0, len(text))]
    result = []
    position = 0
    start = 0
    while position < len(ids):
        stop = min(len(ids), position + max_tokens)
        end = len(text) if stop == len(ids) else offsets[stop - 1][1]
        while len(tokenizer.encode(text[start:end], add_special_tokens=False).ids) > max_tokens:
            stop -= 1
            end = offsets[stop - 1][1]
        result.append(TextChunk(text[start:end], start, end))
        if end == len(text):
            break
        position = max(position + 1, stop - overlap)
        while position < len(ids) and offsets[position][0] <= start:
            position += 1
        start = offsets[position][0]
    return result


def chunk_text(text: str, max_chars: int = 1792, overlap_chars: int = 256) -> list[TextChunk]:
    """无 tokenizer 时使用保守字符上限；不丢失文本且相邻片段有重叠。"""
    if not text:
        return []
    if max_chars <= 0 or not 0 <= overlap_chars < max_chars:
        raise ValueError('切片边界无效')
    result = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            boundary = max(text.rfind('\n', start, end), text.rfind(' ', start, end))
            if boundary > start + max_chars // 2:
                end = boundary + 1
        result.append(TextChunk(text[start:end], start, end))
        if end >= len(text):
            break
        start = max(start + 1, end - overlap_chars)
    return result


def _path(row: dict[str, Any]) -> str:
    return str(row.get('path') or row.get('name') or '')


def rrf_merge(lexical: Iterable[dict[str, Any]], semantic: Iterable[dict[str, Any]], limit: int, k: int = 60) -> list[dict[str, Any]]:
    """按文件去重、等权合并两路排名；保留字面结果的可核查摘要。"""
    scores: dict[str, float] = {}
    rows: dict[str, dict[str, Any]] = {}
    for rank, row in enumerate(lexical, 1):
        key = _path(row)
        if not key:
            continue
        scores[key] = scores.get(key, 0.0) + 1 / (k + rank)
        rows.setdefault(key, row)
    for rank, row in enumerate(semantic, 1):
        key = _path(row)
        if not key:
            continue
        scores[key] = scores.get(key, 0.0) + 1 / (k + rank)
        if key in rows:
            rows[key] = rows[key] | {field: row[field] for field in
                ('snippet', 'line', 'line_end', 'semantic_score') if field in row}
        else:
            rows[key] = row
    for key in scores:
        if '/i18n/' in key or key.endswith(('.po', '.pot')):
            scores[key] *= 0.5
    return [rows[key] for key in sorted(scores, key=lambda item: (-scores[item], item))[:limit]]


def _decode_vector(value: bytes | memoryview) -> list[float]:
    raw = bytes(value)
    if len(raw) % 4:
        raise SemanticUnavailable('向量格式无效')
    return list(struct.unpack('<' + 'f' * (len(raw) // 4), raw))


class SemanticIndex:
    """只读 SQLite 索引。embedder 需提供 ``embed([text])`` 或可调用接口。"""

    FORMAT = 'semantic-v2'

    def __init__(self, path: Path, embedder: Any = None, *, bundle_id: str | None = None, model_sha256: str | None = None, model_name: str | None = None):
        self.path = Path(path)
        self._request_lock = threading.Lock()
        if self.path.is_symlink():
            raise SemanticUnavailable('语义数据库不得为符号链接')
        if not self.path.is_file():
            raise SemanticUnavailable('语义数据库不存在')
        try:
            uri = f'{self.path.resolve().as_uri()}?mode=ro'
            self.db = sqlite3.connect(uri, uri=True, check_same_thread=False)
            metadata = dict(self.db.execute('select key, value from metadata').fetchall())
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise SemanticUnavailable('语义数据库损坏') from exc
        if metadata.get('format') != self.FORMAT:
            self.db.close()
            raise SemanticUnavailable('语义数据库版本不符')
        if bundle_id and metadata.get('bundle_id') != bundle_id:
            self.db.close()
            raise SemanticUnavailable('语义数据库与 Zoekt 版本不符')
        if model_sha256 and metadata.get('model_sha256') != model_sha256:
            self.db.close()
            raise SemanticUnavailable('语义模型版本不符')
        if model_name and metadata.get('model_name') != model_name:
            self.db.close()
            raise SemanticUnavailable('语义索引与远程模型不符，请重建索引')
        self.metadata = metadata
        self.embedder = embedder
        if self.db.execute("select 1 from sqlite_master where name='vectors'").fetchone() is None:
            self.db.close()
            raise SemanticUnavailable('语义向量表不存在，请重建索引')
        if 'embedding' in {row[1] for row in self.db.execute('pragma table_info(chunks)')}:
            self.db.close()
            raise SemanticUnavailable('语义数据库包含重复向量，请重建索引')
        self.tokenizer = None
        if metadata.get('tokenizer_sha256'):
            try:
                import hashlib
                from tokenizers import Tokenizer
                tokenizer_path = self.path.parent / 'semantic-tokenizer.json'
                if tokenizer_path.is_symlink():
                    raise ValueError('tokenizer 不得为符号链接')
                if hashlib.sha256(tokenizer_path.read_bytes()).hexdigest() != metadata['tokenizer_sha256']:
                    raise ValueError('tokenizer 校验不符')
                self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
                self.tokenizer.no_truncation()
                self.tokenizer.no_padding()
            except (ImportError, OSError, ValueError) as exc:
                self.db.close()
                raise SemanticUnavailable('语义 tokenizer 不可用或版本不符') from exc
        try:
            import sqlite_vec
            self.db.enable_load_extension(True)
            sqlite_vec.load(self.db)
        except (ImportError, sqlite3.Error) as exc:
            self.db.close()
            raise SemanticUnavailable('语义向量扩展不可用') from exc
        finally:
            try:
                self.db.enable_load_extension(False)
            except sqlite3.Error:
                pass

    def query_windows(self, query: str) -> list[str]:
        if self.tokenizer is not None:
            return [piece.text for piece in token_chunks(query, self.tokenizer)] or [query]
        return [piece.text for piece in chunk_text(query)] or [query]

    def search(self, query: str, *, module: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if not self._request_lock.acquire(timeout=10.0):
            raise SemanticUnavailable('语义请求排队超过 10 秒')
        try:
            return self._search(query, module=module, limit=limit)
        finally:
            self._request_lock.release()

    def _search(self, query: str, *, module: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if self.embedder is None:
            raise SemanticUnavailable('本地语义模型未安装')
        try:
            vectors = self.embedder.embed([query]) if hasattr(self.embedder, 'embed') else self.embedder([query])
            query_vector = list(next(iter(vectors)))
        except SemanticUnavailable:
            raise
        except Exception as exc:
            raise SemanticUnavailable('语义模型推理失败') from exc
        if (not query_vector or not all(type(x) in (int, float) and math.isfinite(x) for x in query_vector)
                or not any(query_vector) or (self.metadata.get('dimensions') and
                    len(query_vector) != int(self.metadata['dimensions']))):
            raise SemanticUnavailable('查询向量无效或维度不符')
        vector = struct.pack('<' + 'f' * len(query_vector), *query_vector)
        where = ' and module = ?' if module else ''
        params = [vector, 200] + ([module] if module else [])
        try:
            hits = self.db.execute('select rowid, distance from vectors where embedding match ? and k = ?'
                                   + where + ' order by distance', params).fetchall()
            scored = []
            for rowid, distance in hits:
                row = self.db.execute('select path, module, text, line_start, line_end from chunks where rowid = ?', (rowid,)).fetchone()
                scored.append((1 - distance, row))
        except sqlite3.Error as exc:
            raise SemanticUnavailable('语义数据库读取失败') from exc
        return self._rank_files(scored, limit)

    @staticmethod
    def _rank_files(scored, limit):
        scored.sort(key=lambda item: (-item[0], item[1][0], item[1][3]))
        rows = {}
        for score, (path, module, text, start, end) in scored:
            if path not in rows:
                rows[path] = {'path': path, 'module': module, 'summary': text[:240],
                    'snippet': text, 'line': start, 'line_end': end,
                    'semantic_score': round(score, 6), 'knowledge_type': 'source'}
        return list(rows.values())[:min(limit, 100)]
