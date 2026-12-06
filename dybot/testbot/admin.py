"""Import test plans and verified outcomes from the trusted execution host."""

import argparse
import json
import logging
import os
import re
import ssl
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx

from dybot.runtime.store import Store
from dybot.testbot.batches import (
    ODOO_CHECK, ODOO_CHECK_REVISION, Batches, Completion, RoleSettings,
    cases_schema,
)
from dybot.runtime.runner import CheckError, odoo_base_url
from dybot.testbot.pytest_runner import run_offline_pytest
from dybot.testbot.retention import prune_history
from dybot.testbot.repositories import Repositories, TriggerDispatch
from dybot.testbot.scheduler import TestbotScheduler

MAX_INPUT_BYTES = 8 * 1024 * 1024


def read_document(path):
    with path.open("rb") as source:
        content = source.read(MAX_INPUT_BYTES + 1)
    if len(content) > MAX_INPUT_BYTES:
        raise ValueError("Testbot input cannot exceed 8 MiB")
    return content


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    register = commands.add_parser("register")
    for name in ("script_id", "revision", "sha256"):
        register.add_argument(name)
    register.add_argument("case_plan", type=Path)
    commands.add_parser("register-odoo-check")
    role = commands.add_parser("register-role")
    role.add_argument("environment_id")
    role.add_argument("role")
    role.add_argument("login")
    role.add_argument("password_ref")
    role.add_argument("company_id", type=int)
    database = commands.add_parser("register-write-database")
    database.add_argument("environment_id")
    database.add_argument("physical_database")
    claim = commands.add_parser("claim-write")
    claim.add_argument("run_id")
    claim.add_argument("reference")
    heartbeat = commands.add_parser("heartbeat-write")
    heartbeat.add_argument("run_id")
    heartbeat.add_argument("token")
    evidence = commands.add_parser("archive-attempt")
    evidence.add_argument("run_id")
    evidence.add_argument("token")
    evidence.add_argument("outcome", type=Path)
    release = commands.add_parser("release-write")
    release.add_argument("run_id")
    release.add_argument("token")
    unknown = commands.add_parser("mark-write-unknown")
    unknown.add_argument("run_id")
    unknown.add_argument("token")
    reconcile = commands.add_parser("reconcile-run")
    reconcile.add_argument("run_id")
    reconcile.add_argument("token")
    reconcile.add_argument("outcome", type=Path)
    reconcile.add_argument("--execution-stopped", action="store_true", required=True)
    complete = commands.add_parser("complete")
    complete.add_argument("run_id")
    complete.add_argument("outcome", type=Path)
    complete.add_argument("--token", help="Required when finalizing a run with a physical database write claim")
    offline = commands.add_parser("run-offline-pytest")
    offline.add_argument("run_id")
    offline.add_argument("package", type=Path)
    offline.add_argument("image")
    rotate_token = commands.add_parser("rotate-workflow-token")
    rotate_token.add_argument("username")
    rotate_token.add_argument("workflow_id")
    revoke_token = commands.add_parser("revoke-workflow-token")
    revoke_token.add_argument("username")
    revoke_token.add_argument("workflow_id")
    trigger_wf = commands.add_parser("trigger-workflow")
    trigger_wf.add_argument("endpoint")
    trigger_wf.add_argument("workflow_id")
    trigger_wf.add_argument("token_ref")
    trigger_wf.add_argument("--request-id")
    trigger_wf.add_argument("--ref")
    trigger_wf.add_argument("--commit-sha")
    trigger_wf.add_argument("--reason")
    wait_batch = commands.add_parser("wait-batch")
    wait_batch.add_argument("username")
    wait_batch.add_argument("batch_id")
    wait_batch.add_argument("--timeout", type=int, default=300)
    wait_batch.add_argument("--poll-interval", type=float, default=1.0)
    prune = commands.add_parser("prune-history")
    prune.add_argument("--keep-days", type=int, default=90)
    prune.add_argument("--keep-min-batches", type=int, default=20)
    prune.add_argument("--execute", action="store_true", help="Delete the eligible history instead of previewing it")
    sched = commands.add_parser("run-scheduler")
    sched.add_argument("--once", action="store_true", help="Run a single scheduler tick and exit")
    sched.add_argument("--poll-interval", type=float, default=30.0)
    sched.add_argument("--retention-keep-days", type=int, default=None)
    sched.add_argument("--retention-keep-min-batches", type=int, default=20)
    args = parser.parse_args()
    try:
        if args.action == "trigger-workflow":
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", args.workflow_id):
                raise ValueError("Invalid workflow_id")
            base = odoo_base_url(args.endpoint)
            token = os.getenv(args.token_ref, "")
            if not token:
                raise ValueError("Missing workflow trigger token in environment")
            payload = TriggerDispatch(
                request_id=args.request_id or uuid4().hex,
                ref=args.ref,
                commit_sha=args.commit_sha,
                reason=args.reason,
            ).model_dump(exclude_none=True)
            with httpx.Client(timeout=15, verify=ssl.create_default_context(), trust_env=False) as client:
                response = client.post(
                    f"{base}/api/test-workflows/{args.workflow_id}/trigger",
                    headers={"Authorization": f"Bearer {token}"},
                    json=payload,
                )
                response.raise_for_status()
                print(json.dumps(response.json(), ensure_ascii=False))
            return
        batches = Batches(Store(os.environ["DYBOT_DATABASE_URL"]).engine)
        if args.action == "prune-history":
            result = prune_history(
                batches.engine,
                keep_days=args.keep_days,
                keep_min_batches=args.keep_min_batches,
                dry_run=not args.execute,
            )
            print(json.dumps(result, ensure_ascii=False))
            return
        if args.action == "run-scheduler":
            scheduler = TestbotScheduler(
                batches,
                poll_interval_seconds=args.poll_interval,
                retention_keep_days=args.retention_keep_days,
                retention_keep_min_batches=args.retention_keep_min_batches,
            )
            if args.once:
                print(json.dumps(scheduler.run_once(), ensure_ascii=False))
                return
            while True:
                try:
                    scheduler.run_once()
                except Exception:
                    logging.getLogger(__name__).exception("Testbot scheduler tick failed")
                time.sleep(scheduler.poll_interval_seconds)
        if args.action == "rotate-workflow-token":
            result = Repositories(batches).rotate_trigger_token(args.username, args.workflow_id)
            if result is None:
                raise ValueError("Test workflow not found")
            print(json.dumps(result, ensure_ascii=False))
            return
        if args.action == "revoke-workflow-token":
            result = Repositories(batches).revoke_trigger_token(args.username, args.workflow_id)
            if result is None:
                raise ValueError("Test workflow not found")
            print(json.dumps(result, ensure_ascii=False))
            return
        if args.action == "wait-batch":
            if args.timeout < 1 or args.poll_interval <= 0:
                raise ValueError("Expected positive timeout and poll interval")
            deadline = time.monotonic() + args.timeout
            while True:
                trace = batches.get_trace(args.username, args.batch_id)
                if trace is None:
                    raise ValueError("Batch not found")
                if trace["conclusion"] != "pending":
                    print(json.dumps({
                        "batch_id": trace["batch_id"],
                        "conclusion": trace["conclusion"],
                        "summary": trace["summary"],
                    }, ensure_ascii=False))
                    if trace["conclusion"] != "passed":
                        sys.exit(2)
                    return
                if time.monotonic() >= deadline:
                    print(json.dumps({
                        "batch_id": trace["batch_id"],
                        "conclusion": "timed_out",
                        "summary": trace["summary"],
                    }, ensure_ascii=False))
                    sys.exit(2)
                time.sleep(min(args.poll_interval, max(0.05, deadline - time.monotonic())))
        if args.action == "register":
            cases = cases_schema.validate_json(read_document(args.case_plan))
            batches.register_script(args.script_id, args.revision, args.sha256, cases)
        elif args.action == "register-odoo-check":
            batches.register_odoo_check()
            print(f"{ODOO_CHECK} {ODOO_CHECK_REVISION}")
        elif args.action == "register-role":
            batches.register_role(args.environment_id, RoleSettings(
                role=args.role, login=args.login, password_ref=args.password_ref, company_id=args.company_id,
            ))
        elif args.action == "register-write-database":
            batches.register_database(args.environment_id, args.physical_database)
        elif args.action == "claim-write":
            print(batches.claim_write(args.run_id, args.reference))
        elif args.action == "heartbeat-write":
            print(batches.heartbeat_write(args.run_id, args.token))
        elif args.action == "archive-attempt":
            completion = Completion.model_validate_json(read_document(args.outcome))
            print(json.dumps(batches.archive_attempt_evidence(args.run_id, args.token, completion), ensure_ascii=False))
        elif args.action == "release-write":
            batches.release_write(args.run_id, args.token)
        elif args.action == "mark-write-unknown":
            batches.mark_write_unknown(args.run_id, args.token)
        elif args.action == "reconcile-run":
            completion = Completion.model_validate_json(read_document(args.outcome))
            result = batches.complete_reconciliation(args.run_id, args.token, completion)
            print(json.dumps(result, ensure_ascii=False))
        elif args.action == "run-offline-pytest":
            result = run_offline_pytest(batches, args.run_id, read_document(args.package), args.image)
            print(json.dumps(result, ensure_ascii=False))
        else:
            completion = Completion.model_validate_json(read_document(args.outcome))
            print(json.dumps(batches.complete(args.run_id, completion, write_token=args.token), ensure_ascii=False))
    except (CheckError, OSError, ValueError, httpx.HTTPError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
