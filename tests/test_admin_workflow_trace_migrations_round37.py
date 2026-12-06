"""Regression tests for Round 37 fixes:
1. testbot/admin.py trigger-workflow validates workflow_id (prevents path traversal) and catches httpx.HTTPError.
2. dy_trace_event rejects forging server-generated inspection, issue_tracking, memory, research, and session events.
3. qa_migrations.ensure_migrated skips stray non-dir files and symlinks in scopes/, research-imports/, and modules/.
"""

from __future__ import annotations

import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from dybot.superpowers.engine import qa_migrations
from dybot.superpowers.engine.tools.memory import _handle_trace_event
from dybot.superpowers.engine.tools.runtime import ToolRequestError
from dybot.superpowers.engine.trace import TraceStore
from dybot.testbot import admin as testbot_admin


@pytest.mark.parametrize("bad_workflow_id", ["../../admin/wipe", "../foo", "wf/1", "wf?x=1", "", ".hidden"])
def test_admin_trigger_workflow_rejects_invalid_workflow_id(monkeypatch, bad_workflow_id):
    captured = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            captured.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("R37_TEST_WF_TOKEN", "secret-workflow-token")
        with patch.object(
            sys,
            "argv",
            ["admin.py", "trigger-workflow", f"http://127.0.0.1:{port}", bad_workflow_id, "R37_TEST_WF_TOKEN"],
        ):
            with pytest.raises(SystemExit) as exc_info:
                testbot_admin.main()
            assert exc_info.value.code == 2
        assert captured == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_admin_trigger_workflow_handles_http_status_error_cleanly(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"detail":"not found"}')

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("R37_TEST_WF_TOKEN", "secret-workflow-token")
        with patch.object(
            sys,
            "argv",
            ["admin.py", "trigger-workflow", f"http://127.0.0.1:{port}", "wf-valid_123", "R37_TEST_WF_TOKEN"],
        ):
            with pytest.raises(SystemExit) as exc_info:
                testbot_admin.main()
            assert exc_info.value.code == 2
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize(
    "reserved_event",
    [
        "inspection.prepare",
        "issue_tracking.query",
        "issue_tracking.read",
        "issue_tracking.error",
        "memory.read",
        "memory.write",
        "memory.search",
        "memory.module.read",
        "research.progress",
        "research.write",
        "research.save.stage",
        "session.initialize",
    ],
)
def test_dy_trace_event_rejects_server_generated_audit_events(tmp_path, reserved_event):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    with pytest.raises(ToolRequestError) as exc_info:
        _handle_trace_event(
            "dy_trace_event",
            {"trace_id": "tr-r37", "event": {"event": reserved_event}},
            ws,
            store,
            "span-1",
        )
    assert exc_info.value.code == -32602
    assert store.read("tr-r37") == []


def test_dy_trace_event_still_allows_custom_business_events(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    store = TraceStore(ws, root=tmp_path / "codex")

    res = _handle_trace_event(
        "dy_trace_event",
        {"trace_id": "tr-r37-ok", "event": {"event": "custom.checkpoint"}},
        ws,
        store,
        "span-1",
    )
    assert res == {"stored": True, "trace_id": "tr-r37-ok"}
    events = store.read("tr-r37-ok")
    assert len(events) == 1
    assert events[0]["event"] == "custom.checkpoint"


def test_ensure_migrated_skips_stray_files_and_symlinks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("outside secret", encoding="utf-8")

    # Stray file + symlink in scopes/
    scopes_dir = ws / ".dy_superpowers" / "modules" / "expense" / "qa" / "scopes"
    scopes_dir.mkdir(parents=True)
    (scopes_dir / ".DS_Store").write_text("finder metadata", encoding="utf-8")
    outside_scope = tmp_path / "outside_scope"
    outside_scope.mkdir()
    (scopes_dir / "deadbeef12345678").symlink_to(outside_scope)

    # Symlinked folder in research-imports/
    import_dir = ws / ".dy_superpowers" / "research-imports"
    import_dir.mkdir(parents=True)
    outside_imp = tmp_path / "outside_imp"
    outside_imp.mkdir()
    (import_dir / ("a" * 32)).symlink_to(outside_imp)

    # Real legacy md + symlinked legacy md in modules/expense/
    mod_dir = ws / ".dy_superpowers" / "modules" / "expense"
    (mod_dir / "real.md").write_text("# legacy", encoding="utf-8")
    (mod_dir / "linked.md").symlink_to(outside)

    result = qa_migrations.ensure_migrated(ws, "expense")
    assert result["migration_status"] == "current"
    assert result["blocking_reasons"] == []
    assert result["legacy_markdown_sources"] == [".dy_superpowers/modules/expense/real.md"]
