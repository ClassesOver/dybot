"""Regression tests for Round 42 fixes:
1. superpowers/engine/endpoints.py handles IPv4 addresses without AttributeError on ipv4_mapped.
2. dy_odoo_record_search / dy_odoo_record_read / dy_odoo_model_fields / dy_odoo_module_* validate args as -32602.
3. WebhookSettings.secret_ref / _build_headers block sensitive host env vars and validate_webhook_url checks ports.
4. qa_store._json rejects NaN/Infinity; research tool handlers map missing required keys to -32602.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dybot.superpowers.engine.endpoints import _origin, validate_endpoint
from dybot.superpowers.engine.qa_store import _json as qa_json
from dybot.superpowers.engine.tools.odoo import _handle_odoo_record_read, _handle_odoo_record_search
from dybot.superpowers.engine.tools.research import _handle_module_memory_read, _handle_research_progress
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore
from dybot.testbot.notifications import WebhookSettings, _build_headers, validate_webhook_url


def test_endpoints_origin_handles_ipv4_and_blocks_metadata_ipv4_and_ipv6(monkeypatch):
    assert _origin("http://127.0.0.1:8069") == "http://127.0.0.1:8069"
    assert _origin("http://10.0.0.5:8069") == "http://10.0.0.5:8069"
    assert _origin("https://192.168.1.10") == "https://192.168.1.10:443"
    assert _origin("http://[::1]:8069") == "http://[::1]:8069"

    monkeypatch.setenv("APP_URL", "http://10.0.0.5:8069")
    assert validate_endpoint("http://10.0.0.5:8069", "APP_URL") == "http://10.0.0.5:8069"

    for blocked in (
        "http://169.254.169.254",
        "http://0.0.0.0:8069",
        "http://224.0.0.1:8069",
        "http://[::ffff:169.254.169.254]",
        "http://[::]:8069",
    ):
        with pytest.raises(ValueError, match="端点 URL 不合法"):
            _origin(blocked)


@pytest.mark.parametrize(
    "bad_args",
    [
        {"trace_id": "tr-1", "model": "res.partner", "limit": 1000},
        {"trace_id": "tr-1", "model": "res.partner", "limit": True},
        {"trace_id": "tr-1", "model": "res.partner", "limit": 0},
        {"trace_id": "tr-1", "model": "res.partner", "offset": -1},
        {"trace_id": "tr-1", "model": "res.partner", "offset": False},
        {"trace_id": "tr-1", "model": "res.partner", "domain": "not-a-list"},
        {"trace_id": "tr-1", "model": "INVALID MODEL!"},
        {"trace_id": "tr-1"},
    ],
)
def test_odoo_record_search_validates_arguments_as_32602(tmp_path: Path, bad_args):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")
    with pytest.raises(ToolRequestError) as exc_info:
        _handle_odoo_record_search("dy_odoo_record_search", bad_args, ws, store, "sp-1")
    assert exc_info.value.code == -32602


def test_odoo_record_read_and_module_tools_validate_arguments_as_32602(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    for tool_name, bad_args in (
        ("dy_odoo_record_read", {"trace_id": "tr-1", "model": "BAD MODEL", "ids": [1], "fields": ["id"]}),
        ("dy_odoo_model_fields", {"trace_id": "tr-1", "model": ""}),
        ("dy_odoo_module_info", {"trace_id": "tr-1", "module": ""}),
        ("dy_odoo_module_list_installed", {"trace_id": "tr-1", "offset": True}),
        ("dy_odoo_module_list_installed", {"trace_id": "tr-1", "offset": -5}),
    ):
        with pytest.raises(ToolRequestError) as exc_info:
            _handle_odoo_record_read(tool_name, bad_args, ws, store, "sp-1")
        assert exc_info.value.code == -32602


def test_webhook_secret_ref_blocks_host_secrets_and_validates_port(monkeypatch):
    for forbidden in (
        "DYBOT_ENCRYPTION_KEY", "DYBOT_DATABASE_URL", "DATABASE_URL",
        "SECRET_KEY", "AWS_SECRET_ACCESS_KEY", "PATH", "PYTHONPATH",
    ):
        with pytest.raises(ValidationError):
            WebhookSettings(url="https://hooks.example.com/notify", secret_ref=forbidden)

        monkeypatch.setenv(forbidden, "sensitive-value")
        headers = _build_headers(b'{"event":"test"}', forbidden)
        assert "X-Dybot-Signature-256" not in headers

    monkeypatch.setenv("CUSTOM_WEBHOOK_HMAC", "hook-secret")
    ok_headers = _build_headers(b'{"event":"test"}', "CUSTOM_WEBHOOK_HMAC")
    assert ok_headers["X-Dybot-Signature-256"].startswith("sha256=")

    with pytest.raises(ValueError):
        validate_webhook_url("https://hooks.example.com:99999/notify")
    assert validate_webhook_url("https://hooks.example.com:8443/notify") == "https://hooks.example.com:8443/notify"


def test_qa_json_rejects_nan_and_research_handlers_map_missing_args_to_32602(tmp_path: Path):
    with pytest.raises(ValueError):
        qa_json({"score": float("nan")})

    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")
    with pytest.raises(ToolRequestError) as exc1:
        _handle_module_memory_read("dy_module_memory_read", {"trace_id": "tr-1"}, ws, store, "sp-1")
    assert exc1.value.code == -32602

    with pytest.raises(ToolRequestError) as exc2:
        _handle_research_progress("dy_research_progress", {"trace_id": "tr-1"}, ws, store, "sp-1")
    assert exc2.value.code == -32602
