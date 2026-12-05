"""Regression tests for Round 31: defusedxml DTD rejection in document_extract,
SemanticIndex connection cleanup + RemoteEmbedder trust_env/allow_redirects hardening,
and plugin TraceStore trust_env/allow_redirects hardening.
"""

from __future__ import annotations

import io
import sqlite3
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from defusedxml.common import DefusedXmlException

from dybot.superpowers.engine.document_extract import _relationships
from dybot.superpowers.engine.semantic import RemoteEmbedder, SemanticIndex, SemanticUnavailable


def test_document_extract_rejects_dtd_xml():
    dtd_rels = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE rels [<!ENTITY x "expanded">]>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rId1" Type="http://example.com/t" Target="target.xml"/>'
        b'</Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("_rels/.rels", dtd_rels)
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as zf:
        with pytest.raises(DefusedXmlException):
            _relationships(zf)


def test_semantic_index_closes_db_on_bundle_or_model_mismatch_and_embedder_hardens_http(tmp_path: Path):
    db_path = tmp_path / "sem.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE metadata (key TEXT, value TEXT)")
    conn.execute(
        "INSERT INTO metadata VALUES ('format', 'semantic-v2'), ('bundle_id', 'b1'), ('model_sha256', 'm1')"
    )
    conn.commit()
    conn.close()

    closed = []
    real_connect = sqlite3.connect

    class TrackedConnection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    with patch("dybot.superpowers.engine.semantic.sqlite3.connect", lambda *a, **kw: real_connect(*a, factory=TrackedConnection, **kw)):
        with pytest.raises(SemanticUnavailable, match="Zoekt"):
            SemanticIndex(db_path, bundle_id="other")
        with pytest.raises(SemanticUnavailable, match="模型版本"):
            SemanticIndex(db_path, model_sha256="other")

    assert len(closed) == 2

    captured = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"index": 0, "embedding": [0.5, 0.5]}]}

    class FakeSession:
        def __init__(self):
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def post(self, url, **kwargs):
            captured["trust_env"] = self.trust_env
            captured["allow_redirects"] = kwargs.get("allow_redirects")
            return FakeResp()

    with patch("requests.Session", FakeSession):
        vectors = RemoteEmbedder("https://embed.example.com/v1/embeddings", "secret-tok", "m1").embed(["hi"])
    assert vectors == [[0.5, 0.5]]
    assert captured == {"trust_env": False, "allow_redirects": False}


def test_plugin_trace_store_disables_trust_env_and_redirects(tmp_path: Path, monkeypatch):
    plugin_src = str(Path("plugins/dybot/mcp-server/src").resolve())
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    import server as plugin_server

    monkeypatch.setenv("DYBOT_MCP_BASE_URL", "https://dybot.example.com")
    monkeypatch.setenv("DYBOT_MCP_TOKEN", "secret-mcp-token")

    calls = []

    class FakeResp:
        ok = True

        def raise_for_status(self):
            pass

        def json(self):
            return [{"event": "tool.start"}]

    class FakeSession:
        def __init__(self):
            self.trust_env = True

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def post(self, url, **kwargs):
            calls.append(("POST", self.trust_env, kwargs.get("allow_redirects")))
            return FakeResp()

        def get(self, url, **kwargs):
            calls.append(("GET", self.trust_env, kwargs.get("allow_redirects")))
            return FakeResp()

    store = plugin_server.TraceStore(tmp_path)
    with patch("requests.Session", FakeSession):
        assert store.append("tr-1", {"event": "memory.read"}) is True
        assert store.read("tr-1") == [{"event": "tool.start"}]

    assert calls == [("POST", False, False), ("GET", False, False)]
