"""Plugins administration commands."""

import json
import subprocess
from pathlib import Path

from sqlalchemy.exc import IntegrityError

from dybot.artifacts import MAX_ARTIFACT_BYTES
from dybot.plugin_management.deployments import PluginDeployments
from dybot.plugin_management.drafts import PluginDrafts
from dybot.plugin_management.releases import RELEASE_CHECKS, PluginReleases
from dybot.plugin_management.test_runner import run_plugin_test
from dybot.plugin_management.project_data.research_answers import ResearchAnswers


def register_scope_commands(commands):
    scope = commands.add_parser("register-plugin-scope")
    for name in ("scope_id", "project", "environment_id"):
        scope.add_argument(name)
    member = commands.add_parser("grant-plugin-scope")
    member.add_argument("scope_id")
    member.add_argument("username")
    member.add_argument("level", choices=("read", "write", "restore"))


def register_release_commands(commands):
    baseline = commands.add_parser("import-plugin-baseline")
    baseline.add_argument("scope_id")
    baseline.add_argument("repository", type=Path)
    baseline.add_argument("commit")
    baseline.add_argument("package_directory")
    candidate = commands.add_parser("export-plugin-candidate")
    test_report = commands.add_parser("record-plugin-test")
    release_check = commands.add_parser("record-plugin-release-check")
    release = commands.add_parser("publish-plugin-release")
    plugin_test = commands.add_parser("run-plugin-test")
    plugin_test.add_argument("image")
    for plugin_command in (candidate, test_report, release_check, release, plugin_test):
        plugin_command.add_argument("scope_id")
        plugin_command.add_argument("draft_id")
        plugin_command.add_argument("revision", type=int)
    candidate.add_argument("output", type=Path)
    test_report.add_argument("candidate_sha256")
    test_report.add_argument("exit_code", type=int)
    test_report.add_argument("junit", type=Path)
    release_check.add_argument("check", choices=RELEASE_CHECKS)
    release_check.add_argument("candidate_sha256")
    release_check.add_argument("exit_code", type=int)
    release_check.add_argument("junit", type=Path)
    release.add_argument("version")
    endpoint = commands.add_parser("register-plugin-endpoint")
    for argument in ("binding_id", "username", "version", "release_scope_id", "access_scope_id",
                     "endpoint", "token_ref", "package_sha256"):
        endpoint.add_argument(argument)
    selection = commands.add_parser("select-plugin-release")
    for argument in ("binding_id", "release_scope_id", "version"):
        selection.add_argument(argument)
    selection.add_argument("expected_sequence", type=int)
    host_check = commands.add_parser("verify-plugin-host")
    host_check.add_argument("binding_id")
    host_check.add_argument("username")
    host_check.add_argument("expected_sequence", type=int)
    host_check.add_argument("installed_directory", type=Path)


def execute(args, store, parser):
    if args.command in ('register-plugin-endpoint', 'select-plugin-release', 'verify-plugin-host'):
        deployments = PluginDeployments(store.engine)
        try:
            if args.command == "register-plugin-endpoint":
                deployments.register(args.binding_id, args.username, args.version, args.release_scope_id,
                                     args.access_scope_id, args.endpoint, args.token_ref, args.package_sha256)
            elif args.command == "select-plugin-release":
                print(json.dumps(deployments.activate(args.binding_id, args.release_scope_id,
                                                      args.version, args.expected_sequence)))
            else:
                print(json.dumps(deployments.verify_host(args.binding_id, args.username, args.expected_sequence,
                                                         args.installed_directory)))
        except IntegrityError:
            parser.error("Release endpoint is already registered")
        except ValueError as exc:
            parser.error(str(exc))
        return True

    if args.command in ('export-plugin-candidate', 'publish-plugin-release', 'record-plugin-release-check', 'record-plugin-test', 'run-plugin-test'):
        releases = PluginReleases(store.engine)
        try:
            if args.command == "export-plugin-candidate":
                content, digest = releases.export_candidate(args.scope_id, args.draft_id, args.revision)
                with args.output.open("xb") as destination:
                    destination.write(content)
                result = {"sha256": digest}
            elif args.command == "record-plugin-test":
                with args.junit.open("rb") as source:
                    junit = source.read(MAX_ARTIFACT_BYTES + 1)
                result = releases.record_test(args.scope_id, args.draft_id, args.revision,
                                              args.candidate_sha256, junit, args.exit_code)
            elif args.command == "record-plugin-release-check":
                with args.junit.open("rb") as source:
                    junit = source.read(MAX_ARTIFACT_BYTES + 1)
                result = releases.record_release_check(args.scope_id, args.draft_id, args.revision, args.check,
                                                       args.candidate_sha256, junit, args.exit_code)
            elif args.command == "run-plugin-test":
                result = run_plugin_test(releases, args.scope_id, args.draft_id, args.revision, args.image)
            else:
                result = releases.publish(args.scope_id, args.draft_id, args.revision, args.version)
            print(json.dumps(result))
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return True

    if args.command == 'import-plugin-baseline':
        try:
            result = PluginDrafts(store.engine).import_baseline(
                args.scope_id, args.repository, args.commit, args.package_directory,
            )
            print(json.dumps(result))
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            parser.error(str(exc))
        return True

    if args.command in ('grant-plugin-scope', 'register-plugin-scope'):
        answers = ResearchAnswers(store.engine)
        try:
            if args.command == "register-plugin-scope":
                answers.register_scope(args.scope_id, args.project, args.environment_id)
            else:
                answers.grant(args.scope_id, args.username, args.level != "read", can_restore=args.level == "restore")
        except ValueError as exc:
            parser.error(str(exc))
        return True
    return False
