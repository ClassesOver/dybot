"""Workspace administration commands."""

import json
import os
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from dybot.artifacts import ArtifactIntegrityError
from dybot.plugin_management.project_data.project_memory import ProjectMemory
from dybot.plugin_management.workspace.recovery_audit import capture_recovery_inventory, compare_recovery_inventory
from dybot.plugin_management.tracing.remote_trace import RemoteTrace
from dybot.plugin_management.workspace.backup import SignedEntry, WorkspaceBackups
from dybot.plugin_management.workspace.restore import WorkspaceRestore


def register_commands(commands):
    memory = commands.add_parser("register-project-memory-file")
    memory.add_argument("scope_id")
    memory.add_argument("filename")
    backup = commands.add_parser("register-workspace-backup-runner")
    revoke_backup = commands.add_parser("revoke-workspace-backup-runner")
    revoke_backup.add_argument("scope_id")
    revoke_backup.add_argument("runner_id")
    commands.add_parser("backfill-workspace-backups").add_argument("scope_id")
    audit = commands.add_parser("audit-center-recovery")
    mode = audit.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture", type=Path)
    mode.add_argument("--compare", type=Path)
    rebuild = commands.add_parser("rebuild-workspace-backup-index")
    rebuild.add_argument("scope_id")
    rebuild.add_argument("workspace", type=Path)
    recover_export = commands.add_parser("recover-workbook-export")
    recover_export.add_argument("scope_id")
    recover_export.add_argument("entry", type=Path)
    trace = commands.add_parser("register-trace-source")
    for name in ("source_id", "scope_id", "workspace", "username", "revision", "token_ref"):
        trace.add_argument(name)
    trace.add_argument("--run-id")
    commands.add_parser("revoke-trace-source").add_argument("source_id")
    for name in ("scope_id", "runner_id", "token_ref"):
        backup.add_argument(name)


def execute(args, store, parser):
    if args.command == 'revoke-trace-source':
        if not RemoteTrace(store.engine).revoke(args.source_id):
            parser.error("Trace source not found")
        return True

    if args.command == 'revoke-workspace-backup-runner':
        if not WorkspaceBackups(store.engine).revoke(args.scope_id, args.runner_id):
            parser.error("Backup Runner assignment not found")
        return True

    if args.command == 'register-trace-source':
        try:
            RemoteTrace(store.engine).register(args.source_id, args.scope_id, args.workspace, args.username,
                                               args.revision, os.getenv(args.token_ref, ""), args.run_id)
        except ValueError as exc:
            parser.error(str(exc))
        return True

    if args.command == 'audit-center-recovery':
        try:
            inventory = capture_recovery_inventory(store.engine)
            if args.capture is not None:
                with args.capture.open("x", encoding="utf-8") as output:
                    json.dump(inventory, output, ensure_ascii=False, indent=2)
            else:
                expected = json.loads(args.compare.read_text(encoding="utf-8"))
                result = compare_recovery_inventory(expected, inventory)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                if not result["matches"]:
                    parser.exit(1)
        except (ValueError, OSError, ArtifactIntegrityError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'rebuild-workspace-backup-index':
        try:
            result = WorkspaceBackups(store.engine).rebuild_index(
                args.scope_id, args.workspace, os.getenv("DYBOT_BACKUP_VERIFY_KEY", ""),
            )
            print(json.dumps(result))
        except (ValueError, OSError, ArtifactIntegrityError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'recover-workbook-export':
        try:
            entry = SignedEntry.model_validate_json(args.entry.read_bytes())
            result = WorkspaceRestore(store.engine).recover_workbook_export(
                args.scope_id, entry, os.getenv("DYBOT_BACKUP_VERIFY_KEY", ""),
            )
            print(json.dumps(result))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'backfill-workspace-backups':
        try:
            print(json.dumps(WorkspaceBackups(store.engine).backfill(args.scope_id)))
        except (ValueError, ArtifactIntegrityError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'register-workspace-backup-runner':
        try:
            WorkspaceBackups(store.engine).register(args.scope_id, args.runner_id, os.getenv(args.token_ref, ""))
        except IntegrityError:
            parser.error("Runner credential already assigned to another scope")
        except ValueError as exc:
            parser.error(str(exc))
        return True

    if args.command == 'register-project-memory-file':
        try:
            ProjectMemory(store.engine).register_file(args.scope_id, args.filename)
        except ValueError as exc:
            parser.error(str(exc))
        return True
    return False
