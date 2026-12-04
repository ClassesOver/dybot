import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "scripts/cleanup_dybot.py"
SPEC = importlib.util.spec_from_file_location("cleanup_dybot", SCRIPT)
cleanup = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cleanup
SPEC.loader.exec_module(cleanup)


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _envelope(value):
    return {"data": value, "sha256": hashlib.sha256(_json_bytes(value)).hexdigest()}


def _write_version(root, module, scope, revision, number, *, created_at=None):
    version = f"{number:032x}"
    version_dir = (root / ".dy_superpowers/modules" / module / "qa/scopes" / scope / revision / "versions" / version)
    version_dir.mkdir(parents=True)
    memory = {
        "answer_version": version,
        "module": module,
        "scope_id": scope,
        "template_revision": revision,
        "version_number": number,
        "version_created_at": created_at or (datetime(2026, 1, number, tzinfo=timezone.utc).isoformat()),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as book:
        book.writestr('xl/worksheets/sheet1.xml', 'version-' + version)
    files = {"memory.json": _json_bytes(memory), "memory.md": b"snapshot", "answers.xlsx": buffer.getvalue()}
    for name, content in files.items():
        (version_dir / name).write_bytes(content)
    metadata = {
        "format": "dy-template-qa-v1",
        "module": module,
        "scope_id": scope,
        "template_revision": revision,
        "base_version": version,
        "export_id": "version-" + version,
    }
    manifest = {
        "hashes": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
        "metadata": metadata,
    }
    (version_dir / "manifest.json").write_bytes(_json_bytes(_envelope(manifest)))
    return version_dir, version


def _write_import(root, import_id, imported_at, *, corrupt=False):
    directory = root / ".dy_superpowers/research-imports" / import_id
    directory.mkdir(parents=True)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as book:
        book.writestr('xl/worksheets/sheet1.xml', 'original workbook')
    source = buffer.getvalue()
    (directory / "source.xlsx").write_bytes(source if not corrupt else source + b"changed")
    (directory / "normalized.json").write_text("{}", encoding="utf-8")
    (directory / "candidates.json").write_text("{}", encoding="utf-8")
    data = {
        "import_id": import_id,
        "imported_at": imported_at,
        "source_file": "source.xlsx",
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "hashes": {
            "source.xlsx": hashlib.sha256(source).hexdigest(),
            "normalized.json": hashlib.sha256(b"{}").hexdigest(),
            "candidates.json": hashlib.sha256(b"{}").hexdigest(),
        },
    }
    (directory / "manifest.json").write_bytes(_json_bytes(_envelope(data)))
    return directory


def test_keeps_three_latest_per_module_scope_and_any_current_pointer(tmp_path):
    root = tmp_path
    module, scope, revision = "expense", "a" * 16, "revision-a"
    versions = [_write_version(root, module, scope, revision, number) for number in range(1, 6)]
    current_dir = root / ".dy_superpowers/modules" / module / "qa/scopes" / scope / revision
    pointer = {"answer_version": versions[0][1], "manifest_sha256": hashlib.sha256((versions[0][0] / "manifest.json").read_bytes()).hexdigest()}
    (current_dir / "current.json").write_text(json.dumps(pointer), encoding="utf-8")

    plan = cleanup.plan_cleanup(root, now=datetime(2026, 2, 1, tzinfo=timezone.utc))

    assert {path.name for path in plan["answer_versions"]} == {versions[1][1]}


def test_keeps_three_latest_per_template_revision(tmp_path):
    root = tmp_path
    scope = "a" * 16
    old_revision = [_write_version(root, "expense", scope, "revision-old", number) for number in range(1, 5)]
    new_revision = [_write_version(root, "expense", scope, "revision-new", number + 10) for number in range(1, 5)]

    plan = cleanup.plan_cleanup(root, now=datetime(2026, 2, 1, tzinfo=timezone.utc))

    assert {path.name for path in plan["answer_versions"]} == {
        old_revision[0][1], new_revision[0][1]
    }


def test_import_cleanup_only_selects_old_unreferenced_verified_snapshots(tmp_path):
    root = tmp_path
    old = (datetime(2026, 1, 1, tzinfo=timezone.utc)).isoformat()
    recent = (datetime(2026, 1, 28, tzinfo=timezone.utc)).isoformat()
    removable = _write_import(root, "1" * 32, old)
    _write_import(root, "2" * 32, old)
    _write_import(root, "3" * 32, old, corrupt=True)
    _write_import(root, "4" * 32, recent)
    (root / "history.json").write_text(json.dumps({"import_id": "2" * 32}), encoding="utf-8")

    plan = cleanup.plan_cleanup(root, now=datetime(2026, 2, 1, tzinfo=timezone.utc))

    assert plan["imports"] == [removable]


def test_apply_requires_matching_preview_plan(tmp_path):
    root = tmp_path
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    removable = _write_import(root, "a" * 32, old)

    preview = cleanup.cleanup(root, apply=False, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert removable.exists()
    assert preview["deleted"] == []
    assert preview["planned_imports"] == [removable]

    with pytest.raises(ValueError, match="计划摘要"):
        cleanup.cleanup(root, apply=True, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert removable.exists()

    applied = cleanup.cleanup(root, apply=True, plan_id=preview["plan_id"],
                              now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert not removable.exists()
    assert applied["deleted_imports"] == [removable]


def test_stale_plan_is_rejected_without_deleting(tmp_path):
    root = tmp_path
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    first = _write_import(root, "a" * 32, old)
    preview = cleanup.cleanup(root, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    second = _write_import(root, "b" * 32, old)

    with pytest.raises(ValueError, match="已变化"):
        cleanup.cleanup(root, apply=True, plan_id=preview["plan_id"],
                         now=datetime(2026, 2, 1, tzinfo=timezone.utc))

    assert first.exists()
    assert second.exists()


def test_plan_changes_when_candidate_file_changes_without_manifest_update(tmp_path):
    root = tmp_path
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    candidate = _write_import(root, "a" * 32, old)
    preview = cleanup.cleanup(root, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    (candidate / "normalized.json").write_text("changed", encoding="utf-8")

    with pytest.raises(ValueError, match="已变化"):
        cleanup.cleanup(root, apply=True, plan_id=preview["plan_id"],
                         now=datetime(2026, 2, 1, tzinfo=timezone.utc))

    assert candidate.exists()


def test_import_referenced_by_another_import_is_preserved(tmp_path):
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    source = _write_import(tmp_path, 'a' * 32, old)
    migrated = _write_import(tmp_path, 'b' * 32, old)
    manifest = json.loads((migrated / 'manifest.json').read_text())['data']
    manifest['source_import_id'] = source.name
    (migrated / 'manifest.json').write_bytes(_json_bytes(_envelope(manifest)))
    plan = cleanup.plan_cleanup(tmp_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert source not in plan['imports']


def test_unreadable_json_stops_cleanup_without_deleting(tmp_path):
    old = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    candidate = _write_import(tmp_path, 'a' * 32, old)
    now = datetime(2026, 2, 1, tzinfo=timezone.utc)
    preview = cleanup.cleanup(tmp_path, now=now)
    (tmp_path / 'references.json').write_bytes(b'\xff')

    with pytest.raises(ValueError, match='无法检查引用'):
        cleanup.cleanup(tmp_path, apply=True, plan_id=preview['plan_id'], now=now)

    assert candidate.exists()


def test_version_referenced_by_import_is_preserved(tmp_path):
    versions = [_write_version(tmp_path, 'expense', 'a' * 16, 'revision-a', n) for n in range(1, 5)]
    imported = _write_import(tmp_path, 'b' * 32, datetime(2026, 1, 28, tzinfo=timezone.utc).isoformat())
    manifest = json.loads((imported / 'manifest.json').read_text())['data']
    manifest['base_version'] = versions[0][1]
    (imported / 'manifest.json').write_bytes(_json_bytes(_envelope(manifest)))
    plan = cleanup.plan_cleanup(tmp_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert versions[0][0] not in plan['answer_versions']


def test_version_referenced_by_workbook_copy_is_preserved(tmp_path):
    versions = [_write_version(tmp_path, 'expense', 'a' * 16, 'revision-a', n) for n in range(1, 5)]
    with zipfile.ZipFile(tmp_path / '答卷.xlsx', 'w') as book:
        book.writestr('xl/worksheets/sheet1.xml', 'version-' + versions[0][1])
    plan = cleanup.plan_cleanup(tmp_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert versions[0][0] not in plan['answer_versions']


def test_workbook_in_unrelated_versions_directory_preserves_reference(tmp_path):
    versions = [_write_version(tmp_path, 'expense', 'a' * 16, 'revision-a', n) for n in range(1, 5)]
    directory = tmp_path / 'versions'
    directory.mkdir()
    with zipfile.ZipFile(directory / '答卷.xlsx', 'w') as book:
        book.writestr('xl/worksheets/sheet1.xml', 'version-' + versions[0][1])
    plan = cleanup.plan_cleanup(tmp_path, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    assert versions[0][0] not in plan['answer_versions']
