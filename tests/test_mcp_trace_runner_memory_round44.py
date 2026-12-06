"""Regression tests for Round 44 fixes:
1. qa_save_control._owner handles Windows lock contention cleanly instead of crashing with PermissionError.
2. cleanup_dybot.py blocks path traversal in answer_version/hashes and rejects symlinks.
3. WorkspaceRestore / WorkspaceBackups / ResearchTemplates / ResearchAnswers / project_data routes guard NUL & int32.
4. MCPTrace.append redacts business_description and guards NUL across list/read/delete/has_started/start.
5. RemoteTrace guards NUL in revoke/ingest/register_generation/set_unavailable/cursor.
6. reports._write_new_file works on Windows without PermissionError; _delivery_directory blocks ':' & control chars.
7. report_word.convert_word strips host secrets from child env & handles timeout; report_uno blocks DTD/ENTITY XXE.
8. inspection._file_evidence enforces size limit, drive-relative rejection, and streaming SHA-256.
9. wkf Drafts.dry_run enforces Environment.active before live Odoo RPC read.
10. wkf Drafts._publication_target enforces int32 revision, guards NUL, and forbids extra fields on models.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.project_data.research_answers import AnswerChange, ResearchAnswers
from dybot.project_data.research_templates import ResearchTemplates
from dybot.project_data.routes import TemplateActivation, TemplatePublication
from dybot.runtime.store import Base, Environment, Store
from dybot.superpowers.engine import inspection, qa_save_control, report_uno, report_word, reports
from dybot.superpowers.tracing import MCPTrace
from dybot.tracing.remote_trace import RemoteTrace, TraceUpload, TraceUploadLine
from dybot.wkf.drafts import (
    CreateDraft,
    Drafts,
    DryRun,
    RestoreDraft,
    SelectDraft,
    WorkflowNotFound,
)
from dybot.wkf.odoo import ReadSettings
from dybot.wkf.routes import CanvasEdit, CanvasTrace
from dybot.workspace.restore import WorkspaceRestore


def _make_store(tmp_path: Path):
    store = Store(f"sqlite:///{tmp_path / 'round44.db'}")
    create_app(store)
    Base.metadata.create_all(store.engine)
    store.add_user("alice", "alice-password-1234")
    store.add_environment("env-a", "Env A", "https://odoo-a.example:443", "db-a", "odoo", "PW_A")
    store.grant_environment("alice", "env-a")
    ResearchAnswers(store.engine).register_scope("scope-a", "proj-a", "env-a", owner="alice")
    return store


def test_qa_save_control_owner_lock_contention_returns_false(tmp_path: Path):
    target = tmp_path / "batch.json"
    with qa_save_control._owner(target) as first:
        assert first is True
        with qa_save_control._owner(target) as second:
            assert second is False
    # Lock released cleanly after exiting context.
    with qa_save_control._owner(target) as third:
        assert third is True


def test_cleanup_dybot_rejects_traversal_in_pointer_and_hashes(tmp_path: Path):
    script = Path("plugins/dybot/scripts/cleanup_dybot.py").resolve()
    spec = importlib.util.spec_from_file_location("cleanup_dybot_r44", script)
    cleanup_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cleanup_mod
    spec.loader.exec_module(cleanup_mod)

    rev_dir = tmp_path / ".dy_superpowers/modules/expense/qa/scopes" / ("a" * 16) / "rev1"
    rev_dir.mkdir(parents=True)
    (rev_dir / "current.json").write_text(
        json.dumps({"answer_version": "../../../../escape", "manifest_sha256": "0" * 64}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="版本标识非法"):
        cleanup_mod.plan_cleanup(tmp_path)

    # Replace pointer with valid version dir whose manifest hashes attempt path traversal.
    ver = "1" * 32
    ver_dir = rev_dir / "versions" / ver
    ver_dir.mkdir(parents=True)
    memory = {
        "answer_version": ver,
        "module": "expense",
        "scope_id": "a" * 16,
        "template_revision": "rev1",
    }
    (ver_dir / "memory.json").write_text(json.dumps(memory), encoding="utf-8")
    manifest_data = {
        "metadata": {
            "module": "expense",
            "scope_id": "a" * 16,
            "template_revision": "rev1",
            "base_version": ver,
        },
        "hashes": {"../../outside.txt": "0" * 64},
    }
    encoded = json.dumps(manifest_data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    envelope = {"data": manifest_data, "sha256": hashlib.sha256(encoded).hexdigest()}
    manifest_bytes = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    (ver_dir / "manifest.json").write_bytes(manifest_bytes)
    (rev_dir / "current.json").write_text(
        json.dumps({"answer_version": ver, "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest()}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="非法文件名"):
        cleanup_mod.plan_cleanup(tmp_path)


def test_workspace_restore_and_project_data_nul_and_strict_bounds(tmp_path: Path):
    store = _make_store(tmp_path)
    restores = WorkspaceRestore(store.engine)
    templates = ResearchTemplates(store.engine)
    answers = ResearchAnswers(store.engine)

    assert restores.preview("alice", "scope\x00a", None, "00" * 32) is None
    assert restores.confirm("alice", "scope-a", "prev\x001", None, "00" * 32) is None
    assert restores.restore_batch("alice", "scope\x00a", None, "00" * 32) is None

    assert templates.read("alice", "env\x00a", "tpl-1") is None
    assert templates.read("alice", "env-a", "tpl\x001") is None
    assert templates.read("alice", "env-a", "tpl-1", kind="xl\x00") is None

    assert answers.upload("alice", "scope\x00a", "doc.txt", b"hello") is None
    bad_change = AnswerChange(request_id="req\x001", expected_revision=0, template_id="tpl-1", items={})
    with pytest.raises(ValueError, match="NUL"):
        answers.save("alice", "scope-a", "ans-1", bad_change)

    with pytest.raises(ValidationError):
        TemplateActivation(revision=1, expected_sequence=0, unexpected="x")
    with pytest.raises(ValidationError):
        TemplateActivation(revision=True, expected_sequence=0)
    with pytest.raises(ValidationError):
        TemplatePublication(project="p", module="m", expected_revision=False, definition={})


def test_mcp_trace_redacts_business_description_and_guards_nul(tmp_path: Path):
    store = _make_store(tmp_path)
    trace = MCPTrace(store.engine)

    trace_id = trace.start("alice", "env-a", "scope-a", "Check user password=topsecret and Bearer tok_xyz123")
    rows = trace.list("alice", environment_id="env-a", scope_id="scope-a", trace_id=trace_id)
    assert len(rows) == 1
    desc = rows[0]["business_description"]
    assert "topsecret" not in desc
    assert "tok_xyz123" not in desc
    assert "[REDACTED]" in desc

    with pytest.raises(ValueError, match="valid text"):
        trace.start("alice", "env-a", "scope-a", "bad\x00desc")
    assert trace.has_started("alice", "env-a", "scope-a", "tr\x001") is False
    assert trace.list("alice", environment_id="env\x00a") == []
    assert trace.read("alice", "env-a", "scope-a", "tr\x001") == []
    assert trace.delete("alice", "env-a", "scope-a", "tr\x001") is False
    assert trace.delete_many("alice", [{"environment_id": "env-a", "scope_id": "scope-a", "trace_id": "tr\x001"}]) == 0


def test_remote_trace_guards_nul_source_ids(tmp_path: Path):
    store = _make_store(tmp_path)
    rt = RemoteTrace(store.engine)
    batch = TraceUpload(lines=[TraceUploadLine(offset=0, end=5, event=None)])

    assert rt.revoke("src\x001") is False
    assert rt.cursor("src\x001", "t" * 32) is None
    assert rt.ingest("src\x001", "t" * 32, batch) is None
    assert rt.register_generation("src\x001", "t" * 32, "a" * 32) is None
    assert rt.set_unavailable("src\x001", "t" * 32, True) is None


def test_reports_write_new_file_works_on_windows_and_rejects_bad_report_id(tmp_path: Path):
    target = tmp_path / "new-report.md"
    reports._write_new_file(target, "report body")
    assert target.read_text(encoding="utf-8") == "report body"

    # Existing file is never overwritten.
    with pytest.raises(ValueError, match="不会被覆盖"):
        reports._write_new_file(target, "overwrite attempt")
    assert target.read_text(encoding="utf-8") == "report body"

    for bad_id in ("bad:ads", "bad\x00id", "bad\nid"):
        with pytest.raises(ValueError, match="不合法"):
            reports._delivery_directory(tmp_path, "expense", bad_id)


def test_report_word_sanitizes_child_env_and_report_uno_blocks_dtd(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DYBOT_SESSION_SECRET", "super-secret-session")
    monkeypatch.setenv("DYBOT_ENV_SECRET_KEY", "super-secret-fernet")
    monkeypatch.setenv("APP_PASSWORD", "odoo-secret-pw")
    child_env = report_word._sanitized_office_env()
    assert "DYBOT_SESSION_SECRET" not in child_env
    assert "DYBOT_ENV_SECRET_KEY" not in child_env
    assert "APP_PASSWORD" not in child_env

    # Timeout in subprocess.run raises clean RuntimeError while terminating soffice.
    fake_docx = tmp_path / "doc.docx"
    fake_docx.write_bytes(b"fake")
    terminated = []

    class FakeProc:
        def terminate(self):
            terminated.append(True)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(report_word, "_libreoffice_executable", lambda: str(tmp_path / "soffice"))
    monkeypatch.setattr(report_word, "_uno_python", lambda: sys.executable)
    monkeypatch.setattr(report_word, "_check_yahei_font", lambda: None)
    with patch.object(report_word.subprocess, "Popen", return_value=FakeProc()), patch.object(
        report_word.subprocess, "run", side_effect=subprocess.TimeoutExpired(["python"], 120)
    ):
        with pytest.raises(RuntimeError, match="超时"):
            report_word.convert_word(fake_docx, tmp_path)
    assert terminated == [True]

    # report_uno.normalize_saved_word rejects DTD/ENTITY in Word XML.
    dtd_docx = tmp_path / "dtd.docx"
    with zipfile.ZipFile(dtd_docx, "w") as zf:
        zf.writestr(
            "word/document.xml",
            b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "y">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>',
        )
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        report_uno.normalize_saved_word(dtd_docx)


def test_inspection_file_evidence_blocks_drive_relative_and_oversized(tmp_path: Path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    ok = ws / "note.txt"
    ok.write_bytes(b"evidence-ok")
    ok_sha = hashlib.sha256(b"evidence-ok").hexdigest()

    assert inspection._file_evidence(ws, {"reference": "note.txt", "sha256": ok_sha}) is True
    assert inspection._file_evidence(ws, {"reference": "C:note.txt", "sha256": ok_sha}) is False
    assert inspection._file_evidence(ws, {"reference": r"sub\note.txt", "sha256": ok_sha}) is False
    assert inspection._file_evidence(ws, {"reference": "note\x00.txt", "sha256": ok_sha}) is False

    monkeypatch.setattr(inspection, "MAX_EVIDENCE_FILE_BYTES", 5)
    assert inspection._file_evidence(ws, {"reference": "note.txt", "sha256": ok_sha}) is False


def test_wkf_dry_run_blocks_inactive_env_and_validates_publication_revision_and_nul(tmp_path: Path):
    store = _make_store(tmp_path)
    drafts = Drafts(store.engine)
    drafts.grant("alice", "env-a", "edit")
    drafts.grant_publication("alice", "env-a", True)
    drafts.register_read_contract("env-a", "sale.order", ReadSettings(fields={"amount": "amount_total"}, field_types={"amount": "number"}))

    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start", "label": "Start"},
            {"id": "done", "kind": "approved", "label": "Done"},
        ],
        "edges": [
            {"id": "e1", "source": "start", "target": "done"},
        ],
    }
    created = drafts.create(
        "alice",
        "env-a",
        CreateDraft(name="Flow 1", model_name="sale.order", request_id="req-wkf-1", graph=graph),
    )

    # Oversized int32 revision on _publication_target raises WorkflowNotFound instead of DB DataError.
    with pytest.raises(WorkflowNotFound):
        drafts.publication_status("alice", created["id"], 10**20)

    # Disable environment -> dry_run with record_id must NOT call live Odoo.
    with Session(store.engine) as db, db.begin():
        db.get(Environment, "env-a").active = False

    with patch("dybot.wkf.drafts.read_inputs", side_effect=AssertionError("should not connect to inactive env")):
        with pytest.raises(WorkflowNotFound):
            drafts.dry_run("alice", created["id"], 1, DryRun(record_id=1))

    # NUL guards & extra="forbid" on wkf models.
    with pytest.raises(ValidationError):
        CreateDraft(name="Bad\x00Name", model_name="sale.order", request_id="r1", graph=graph)
    with pytest.raises(ValidationError):
        RestoreDraft(request_id="r1", expected_revision=1, source_revision=1, extra_field=1)
    with pytest.raises(ValidationError):
        SelectDraft(expected_revision=1, extra_field=1)
    with pytest.raises(ValidationError):
        DryRun(extra_field=1)
    with pytest.raises(ValidationError):
        CanvasEdit(xml="<mxGraphModel/>", baseVersion=1, stateId="s1", extra_field=1)
    with pytest.raises(ValidationError):
        CanvasTrace(edges=[], stop="done", extra_field=1)
    with pytest.raises(WorkflowNotFound):
        drafts.get("alice", "wf\x00bad")
