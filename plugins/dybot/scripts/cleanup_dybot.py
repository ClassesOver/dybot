#!/usr/bin/env python3
"""按已确认的保留规则手动清理当前工作区的 .dy_superpowers。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


_HEX32 = re.compile(r"^[0-9a-f]{32}$")


def _has_symlink_ancestor(root: Path, target: Path) -> bool:
    try:
        relative = target.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _safe_child(directory: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or not name
        or "\x00" in name
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
    ):
        raise ValueError(f"非法文件名：{name!r}")
    target = directory / name
    if target.is_symlink() or not target.resolve().is_relative_to(directory.resolve()):
        raise ValueError(f"文件路径越界或为符号链接：{target}")
    return target


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(content):
    return hashlib.sha256(content).hexdigest()


def _open_envelope(path):
    wrapped = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(wrapped, dict) or set(wrapped) != {"data", "sha256"}
            or wrapped["sha256"] != _digest(_json(wrapped["data"]).encode())):
        raise ValueError(f"登记摘要不匹配：{path}")
    return wrapped["data"]


def _version_time(memory, directory):
    created = memory.get("version_created_at")
    if created:
        value = datetime.fromisoformat(created)
        if value.tzinfo is None:
            raise ValueError("答卷时间缺少时区")
        return value.astimezone(timezone.utc)
    return datetime.fromtimestamp(directory.stat().st_mtime, timezone.utc)


def _version_sets(root):
    base = root / ".dy_superpowers/modules"
    if base.is_symlink():
        raise ValueError(f"工作区模块目录不能为符号链接：{base}")
    grouped = {}
    pointers = set()
    for current in base.glob("*/qa/scopes/*/*/current.json"):
        if _has_symlink_ancestor(root, current):
            raise ValueError(f"答卷路径包含符号链接：{current}")
        pointer = json.loads(current.read_text(encoding="utf-8"))
        module = current.parents[4].name
        scope_id = current.parents[1].name
        revision = current.parent.name
        version = pointer.get("answer_version")
        if not isinstance(version, str) or not _HEX32.fullmatch(version):
            raise ValueError(f"当前答卷版本标识非法：{current}")
        version_dir = current.parent / "versions" / version
        if _has_symlink_ancestor(root, version_dir):
            raise ValueError(f"当前答卷目录包含符号链接：{version_dir}")
        manifest_path = _safe_child(version_dir, "manifest.json")
        manifest_sha = _digest(manifest_path.read_bytes())
        if pointer.get("manifest_sha256") != manifest_sha:
            raise ValueError(f"当前答卷指针与登记清单不匹配：{current}")
        pointers.add((module, scope_id, revision, version))
    for version_dir in base.glob("*/qa/scopes/*/*/versions/*"):
        if version_dir.is_symlink() or _has_symlink_ancestor(root, version_dir) or not version_dir.is_dir():
            continue
        if not _HEX32.fullmatch(version_dir.name):
            continue
        memory = json.loads(_safe_child(version_dir, "memory.json").read_text(encoding="utf-8"))
        manifest = _open_envelope(_safe_child(version_dir, "manifest.json"))
        module = memory["module"]
        scope_id = memory["scope_id"]
        revision = memory["template_revision"]
        version = memory["answer_version"]
        if version_dir.name != version:
            raise ValueError(f"答卷目录身份不匹配：{version_dir}")
        if (manifest.get("metadata", {}).get("module") != module
                or manifest.get("metadata", {}).get("scope_id") != scope_id
                or manifest.get("metadata", {}).get("template_revision") != revision
                or manifest.get("metadata", {}).get("base_version") != version):
            raise ValueError(f"答卷登记身份不匹配：{version_dir}")
        for filename, expected in manifest.get("hashes", {}).items():
            file_path = _safe_child(version_dir, filename)
            if _digest(file_path.read_bytes()) != expected:
                raise ValueError(f"答卷文件摘要不匹配：{file_path}")
        key = (module, scope_id)
        grouped.setdefault(key, []).append((
            _version_time(memory, version_dir), (module, scope_id, revision, version), version_dir))
    return grouped, pointers


def _references(root, version_ids):
    import_references, version_references = set(), set()
    imports_root = root / ".dy_superpowers/research-imports"
    import_ids = (
        {path.name for path in imports_root.iterdir() if not path.is_symlink() and path.is_dir()}
        if imports_root.exists() and not imports_root.is_symlink()
        else set()
    )
    pattern = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])")
    for path in root.rglob("*.json"):
        if path.is_symlink() or _has_symlink_ancestor(root, path):
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ValueError(f"无法检查引用：{path}")
        found = set(pattern.findall(raw))
        relative = path.relative_to(root)
        parts = relative.parts
        own_import = parts[2] if len(parts) > 2 and parts[:2] == ('.dy_superpowers', 'research-imports') else None
        own_version = (parts[8] if len(parts) > 8 and parts[:2] == ('.dy_superpowers', 'modules')
                       and parts[3:5] == ('qa', 'scopes') and parts[7] == 'versions' else None)
        import_references.update((found & import_ids) - {own_import})
        version_references.update((found & version_ids) - {own_version})
    for path in root.rglob('*.xlsx'):
        if path.is_symlink() or _has_symlink_ancestor(root, path):
            continue
        parts = path.relative_to(root).parts
        own_version = None
        if (len(parts) > 8 and parts[:2] == ('.dy_superpowers', 'modules')
                and parts[3:5] == ('qa', 'scopes') and parts[7] == 'versions'):
            own_version = parts[8]
        try:
            with zipfile.ZipFile(path) as book:
                for name in book.namelist():
                    if name.startswith('xl/') and name.endswith('.xml'):
                        raw = book.read(name).decode('utf-8')
                        version_references.update((set(pattern.findall(raw)) & version_ids) - {own_version})
        except (OSError, UnicodeError, zipfile.BadZipFile):
            raise ValueError(f'无法检查答卷引用：{path}')
    return import_references, version_references


def _tree_bytes(paths):
    return sum(file.stat().st_size for path in paths for file in path.rglob("*") if file.is_file())


def _tree_fingerprint(path):
    files = []
    for file in sorted(path.rglob("*")):
        if file.is_file():
            files.append((str(file.relative_to(path)), _digest(file.read_bytes())))
    return files


def plan_cleanup(root, *, now=None, keep=3, import_max_age_days=7):
    root = Path(root).resolve(strict=True)
    data_root = root / ".dy_superpowers"
    if data_root.is_symlink() or not data_root.is_dir():
        raise ValueError(f"找不到工作区数据目录：{data_root}")
    now = now or datetime.now(timezone.utc)
    grouped, pointers = _version_sets(root)
    version_ids = {identity[3] for items in grouped.values() for _, identity, _ in items}
    references, version_references = _references(root, version_ids)
    answer_versions = []
    for items in grouped.values():
        revisions = {}
        for item in items:
            revisions.setdefault(item[1][2], []).append(item)
        for revision_items in revisions.values():
            retained = {item[1] for item in sorted(revision_items, reverse=True)[:keep]}
            retained.update(pointer for pointer in pointers if pointer[:3] == revision_items[0][1][:3])
            answer_versions.extend(path for _, identity, path in revision_items
                                   if identity not in retained and identity[3] not in version_references)

    cutoff = now.astimezone(timezone.utc) - timedelta(days=import_max_age_days)
    imports = []
    imports_root = data_root / "research-imports"
    if imports_root.is_symlink():
        raise ValueError(f"导入快照目录不能为符号链接：{imports_root}")
    for directory in imports_root.iterdir() if imports_root.exists() else ():
        if directory.is_symlink() or not directory.is_dir() or not _HEX32.fullmatch(directory.name) or directory.name in references:
            continue
        try:
            manifest = _open_envelope(_safe_child(directory, "manifest.json"))
            if manifest.get("import_id") != directory.name:
                continue
            for filename, expected in manifest.get("hashes", {}).items():
                file_path = _safe_child(directory, filename)
                if _digest(file_path.read_bytes()) != expected:
                    raise ValueError(f"导入文件摘要不匹配：{file_path}")
            source = _safe_child(directory, manifest["source_file"])
            if _digest(source.read_bytes()) != manifest.get("source_sha256"):
                raise ValueError(f"导入源文件摘要不匹配：{source}")
            imported = datetime.fromisoformat(manifest["imported_at"])
            if imported.tzinfo is None or imported.astimezone(timezone.utc) < cutoff:
                if imported.tzinfo is None:
                    raise ValueError("导入时间缺少时区")
                imports.append(directory)
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    plan = {"answer_versions": sorted(answer_versions), "imports": sorted(imports)}
    fingerprints = []
    for path in (*plan["answer_versions"], *plan["imports"]):
        fingerprints.append((str(path), _tree_fingerprint(path)))
    plan["plan_id"] = _digest(_json(fingerprints).encode())
    plan["answer_bytes"] = _tree_bytes(plan["answer_versions"])
    plan["import_bytes"] = _tree_bytes(plan["imports"])
    return plan


def cleanup(root, *, apply=False, plan_id=None, now=None):
    root_resolved = Path(root).resolve(strict=True)
    data_root = (root_resolved / ".dy_superpowers").resolve()
    plan = plan_cleanup(root_resolved, now=now)
    result = {"planned_answer_versions": plan["answer_versions"], "planned_imports": plan["imports"],
              "plan_id": plan["plan_id"], "answer_bytes": plan["answer_bytes"],
              "import_bytes": plan["import_bytes"], "deleted": [], "deleted_imports": []}
    if not apply:
        return result
    if not plan_id:
        raise ValueError("执行删除必须提供预览输出的计划摘要")
    if plan_id != plan["plan_id"]:
        raise ValueError("清理候选已变化，请重新预览并确认新计划")
    for path in plan["answer_versions"]:
        if path.is_symlink() or _has_symlink_ancestor(root_resolved, path) or not path.resolve().is_relative_to(data_root):
            raise ValueError(f"拒绝删除越界或符号链接路径：{path}")
        shutil.rmtree(path)
        result["deleted"].append(path)
    for path in plan["imports"]:
        if path.is_symlink() or _has_symlink_ancestor(root_resolved, path) or not path.resolve().is_relative_to(data_root):
            raise ValueError(f"拒绝删除越界或符号链接路径：{path}")
        shutil.rmtree(path)
        result["deleted_imports"].append(path)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path.cwd())
    parser.add_argument("--apply", action="store_true", help="执行删除；默认仅预览")
    parser.add_argument("--plan-id", help="仅在预览后再次确认时提供该计划摘要")
    args = parser.parse_args(argv)
    result = cleanup(args.workspace, apply=args.apply, plan_id=args.plan_id)
    printable = {key: ([str(path) for path in value] if isinstance(value, list) else value)
                 for key, value in result.items()}
    print(json.dumps(printable, ensure_ascii=False, indent=2))
    print("已执行删除。" if args.apply else "预览模式，未删除文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
