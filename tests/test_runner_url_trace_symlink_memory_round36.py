"""Regression tests for Round 36 fixes:
1. odoo_base_url rejects link-local, unspecified, multicast, and IPv4-mapped IPv6 addresses over HTTP.
2. TraceStore.append/read validate str trace_id and reject symlinked trace directories/files/backups.
3. BasicMemoryAdapter._local_fallback skips unreadable/non-UTF-8 root memory files in both copies.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dybot.runtime.runner import CheckError, odoo_base_url, run_once
from dybot.runtime.store import Base, Store
from dybot.superpowers.engine.basic_memory import BasicMemoryAdapter as EngineBasicMemoryAdapter
from dybot.superpowers.engine.trace import TraceStore


def _load_plugin_basic_memory():
    plugin_src = str(Path(__file__).resolve().parents[1] / "plugins" / "dybot" / "mcp-server" / "src")
    if plugin_src not in sys.path:
        sys.path.insert(0, plugin_src)
    from dybot_memory.basic_memory import BasicMemoryAdapter
    return BasicMemoryAdapter


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://169.254.169.254",
        "http://169.254.169.254/latest/meta-data",
        "http://0.0.0.0:8069",
        "http://[fe80::1]:8069",
        "http://[::]:8069",
        "http://[::ffff:169.254.169.254]",
        "http://[::ffff:0.0.0.0]:8069",
    ],
)
def test_odoo_base_url_rejects_link_local_and_unspecified_http(blocked_url):
    with pytest.raises(CheckError, match="invalid_endpoint"):
        odoo_base_url(blocked_url)


@pytest.mark.parametrize(
    "allowed_url,expected",
    [
        ("https://odoo.example.com/", "https://odoo.example.com"),
        ("http://127.0.0.1:8069/", "http://127.0.0.1:8069"),
        ("http://10.0.0.5:8069", "http://10.0.0.5:8069"),
        ("http://192.168.1.10:8069", "http://192.168.1.10:8069"),
        ("http://[::1]:8069", "http://[::1]:8069"),
        ("http://[::ffff:10.0.0.5]:8069", "http://[::ffff:10.0.0.5]:8069"),
    ],
)
def test_odoo_base_url_allows_https_and_real_private_http(allowed_url, expected):
    assert odoo_base_url(allowed_url) == expected


def test_run_once_fails_closed_for_link_local_environment_url(tmp_path):
    db_url = os.environ.get("DYBOT_DATABASE_URL") or f"sqlite:///{tmp_path / 'r36_runner.db'}"
    store = Store(db_url)
    if db_url.startswith("sqlite:"):
        Base.metadata.create_all(store.engine)
    try:
        store.add_user("r36_runner_user", "password123456")
        store.add_environment(
            "r36_link_local_env",
            "Link Local Env",
            "http://169.254.169.254",
            "odoo_db",
            "admin",
            "MISSING_REF",
        )
        store.grant_environment("r36_runner_user", "r36_link_local_env")
        queued = store.start_check("r36_runner_user", "r36_link_local_env", "r36-req-1")
        assert queued is not None

        assert run_once(store) is True
        finished = store.get_run("r36_runner_user", queued["id"])
        assert finished["status"] == "failed"
        assert finished["result"] == {"code": "invalid_endpoint"}
    finally:
        store.engine.dispose()


def test_trace_store_append_rejects_symlinks_and_non_str_trace_id(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    codex_root = tmp_path / "codex"
    outside = tmp_path / "outside.txt"
    outside.write_text("original\n", encoding="utf-8")

    store = TraceStore(ws, root=codex_root)
    with pytest.raises(ValueError):
        store.append(None, {"event": "tool.end"})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        store.read(None)  # type: ignore[arg-type]

    store.directory.mkdir(parents=True, exist_ok=True)
    today = datetime.now(timezone.utc).date().isoformat()
    symlink_trace = store.directory / f"tr-sym.{today}.jsonl"
    symlink_trace.symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        store.append("tr-sym", {"event": "tool.end", "status": "ok"})
    assert outside.read_text(encoding="utf-8") == "original\n"

    # Also reject symlinked trace directory itself
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    store2 = TraceStore(ws2, root=codex_root)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    store2.directory.parent.mkdir(parents=True, exist_ok=True)
    store2.directory.symlink_to(outside_dir)
    with pytest.raises(ValueError, match="symlink"):
        store2.append("tr-dir-sym", {"event": "tool.end", "status": "ok"})


def test_basic_memory_local_fallback_skips_non_utf8_root_files(tmp_path):
    PluginBasicMemoryAdapter = _load_plugin_basic_memory()
    for adapter_cls in (EngineBasicMemoryAdapter, PluginBasicMemoryAdapter):
        ws = tmp_path / adapter_cls.__module__.replace(".", "_")
        mem_dir = ws / ".dy_superpowers"
        mem_dir.mkdir(parents=True)
        (mem_dir / "preferences.md").write_text("deploy target: staging\n", encoding="utf-8")
        (mem_dir / "decisions.md").write_bytes(b"\xff\xfe\x80invalid-utf8\n")

        adapter = adapter_cls(ws, command="/nonexistent/basic-memory")
        result = adapter.search("staging")
        assert result["backend"] == "local-fallback"
        assert len(result["results"]) == 1
        assert result["results"][0]["name"] == "preferences.md"
        assert result["results"][0]["matches"] == ["deploy target: staging"]
