"""Tests for shared network IP classification helpers and mirrored plugin module parity."""

from __future__ import annotations

from pathlib import Path

import pytest

from dybot.net import is_allowed_private_http_ip, is_non_routable_blocked_ip, unwrap_ip

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("10.0.0.1", "10.0.0.1"),
        ("::1", "::1"),
        ("::ffff:10.0.0.1", "10.0.0.1"),
        ("::ffff:169.254.169.254", "169.254.169.254"),
    ],
)
def test_unwrap_ip_handles_ipv4_and_ipv4_mapped_ipv6(raw, expected):
    assert str(unwrap_ip(raw)) == expected


@pytest.mark.parametrize(
    "blocked",
    [
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "fe80::1",
        "::",
        "ff02::1",
        "::ffff:169.254.169.254",
        "::ffff:0.0.0.0",
        "::ffff:224.0.0.1",
    ],
)
def test_non_routable_blocked_ips_rejected(blocked):
    assert is_non_routable_blocked_ip(blocked) is True
    assert is_allowed_private_http_ip(blocked) is False


@pytest.mark.parametrize("allowed", ["127.0.0.1", "10.0.0.5", "192.168.1.10", "::1", "::ffff:10.0.0.5"])
def test_private_http_ips_allowed(allowed):
    assert is_non_routable_blocked_ip(allowed) is False
    assert is_allowed_private_http_ip(allowed) is True


@pytest.mark.parametrize("not_private_ip", ["8.8.8.8", "example.com", "not-an-ip"])
def test_public_or_non_ip_not_allowed_for_private_http(not_private_ip):
    assert is_allowed_private_http_ip(not_private_ip) is False


@pytest.mark.parametrize("filename", ["memory.py", "basic_memory.py", "storage.py"])
def test_mirrored_dybot_memory_modules_stay_in_sync(filename):
    engine_file = REPO_ROOT / "dybot" / "superpowers" / "engine" / filename
    plugin_file = REPO_ROOT / "plugins" / "dybot" / "mcp-server" / "src" / "dybot_memory" / filename
    assert engine_file.read_bytes() == plugin_file.read_bytes(), (
        f"Mirrored file {filename} drifted between superpowers/engine and plugins/dybot/mcp-server"
    )
