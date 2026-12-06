import argparse
import codecs
import ipaddress
import logging
import os
import secrets
import socket
import ssl
import subprocess
import time
from contextlib import contextmanager
from functools import partial
from itertools import count
from threading import Event, Lock, Thread
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
import httpx

from dybot.tools.mcp_collection import MCPCollections
from dybot.runtime.store import Store, decrypt_environment_password
from dybot.testbot.batches import Batches, CHECK_ASSERTION, CHECK_CASE, WRITE_LEASE_SECONDS, Completion
from dybot.testbot.e2e_runner import E2E_PYTEST_TIMEOUT, e2e_completion, execute_odoo_e2e_pytest
from dybot.testbot.pytest_runner import PYTEST_TIMEOUT, execute_offline_pytest, pytest_completion, validate_pytest_image
from dybot.testbot.reports import Evidence
from dybot.testbot.repositories import Repositories
from dybot.testbot.scheduler import scheduler_interval

RPC_ERRORS = (OSError, ValueError, httpx.HTTPError)
logger = logging.getLogger(__name__)


class CheckError(Exception):
    pass


class OdooRPCError(ValueError):
    """保留业务校验所需的错误字段，异常文本和日志继续使用固定诊断。"""

    def __init__(self, error, diagnostic="Invalid or unsuccessful Odoo JSON-RPC response"):
        super().__init__(diagnostic)
        data = error.get("data") if isinstance(error, dict) else None
        data = data if isinstance(data, dict) else {}
        self.odoo_name = data.get("name")
        self.odoo_message = data.get("message")


def odoo_base_url(url):
    parsed = urlsplit(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise CheckError("invalid_endpoint") from exc
    private_http = False
    if parsed.scheme == "http" and parsed.hostname:
        try:
            addr = ipaddress.ip_address(parsed.hostname)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            private_http = addr.is_private and not (
                addr.is_link_local or addr.is_unspecified or addr.is_multicast
            )
        except ValueError:
            private_http = False
    if (parsed.scheme != "https" and not private_http or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise CheckError("invalid_endpoint")
    return url.rstrip("/")


@contextmanager
def odoo_rpc(environment, *, login, password=None, retry=True, observe=None, trace=None):
    """Open an authenticated Odoo JSON-RPC session.

    ``observe`` receives a whitelisted timing summary per call (no arguments or results).
    ``trace`` is an optional ``(trace_id, parent_span_id)`` pair propagated as W3C ``traceparent``.
    """
    endpoint = odoo_base_url(environment.url) + "/jsonrpc"
    if password is None and login == getattr(environment, "login", None):
        password = getattr(environment, "password", None)
        if password is None and getattr(environment, "password_ciphertext", None):
            try:
                password = decrypt_environment_password(environment.password_ciphertext)
            except (RuntimeError, InvalidToken) as exc:
                raise CheckError("invalid_environment_credentials") from exc
    if not password:
        raise CheckError("missing_credentials")
    request_ids = count(1)
    with httpx.Client(timeout=15, verify=ssl.create_default_context(), trust_env=False) as client:
        def call(service, method, args, *, retry):
            request_id = next(request_ids)
            payload = {
                "jsonrpc": "2.0", "method": "call", "id": request_id,
                "params": {"service": service, "method": method, "args": args},
            }
            span_id = secrets.token_hex(8)
            headers = {"traceparent": f"00-{trace[0]}-{span_id}-01"} if trace else None
            record = {"service": service, "method": method, "span_id": span_id,
                      "started_at_ms": time.time_ns() // 1_000_000, "retried": False}
            if service == "object" and method == "execute_kw":
                record.update(model=args[3], operation=args[4])
            started = time.perf_counter()
            stage = "transport"
            try:
                try:
                    response = client.post(endpoint, json=payload, headers=headers)
                except (httpx.RemoteProtocolError, httpx.ReadError):
                    if not retry:
                        raise
                    record["retried"] = True
                    response = client.post(endpoint, json=payload, headers=headers)
                stage = "http"
                record["http_status"] = response.status_code
                response.raise_for_status()
                stage = "protocol"
                result = response.json()
                if (not isinstance(result, dict) or result.get("jsonrpc") != "2.0"
                        or type(result.get("id")) is not int or result["id"] != request_id):
                    raise ValueError("Invalid or unsuccessful Odoo JSON-RPC response")
                if "error" in result:
                    stage = "remote"
                    raise OdooRPCError(result["error"])
                if "result" not in result:
                    raise ValueError("Invalid or unsuccessful Odoo JSON-RPC response")
            except Exception:
                if observe is not None:
                    observe({**record, "status": "error", "error_stage": stage,
                             "duration_ms": int((time.perf_counter() - started) * 1000)})
                raise
            if observe is not None:
                observe({**record, "status": "ok",
                         "duration_ms": int((time.perf_counter() - started) * 1000)})
            return result["result"]

        uid = call("common", "authenticate", [environment.database, login, password, {}], retry=True)
        if type(uid) is not int or uid <= 0:
            raise CheckError("authentication_failed")

        def execute(model, method, args, kwargs):
            return call("object", "execute_kw",
                        [environment.database, uid, password, model, method, args, kwargs], retry=retry)

        yield uid, execute


@contextmanager
def odoo_connection(environment, *, observe=None, trace=None):
    with odoo_rpc(environment, login=environment.login,
                  observe=observe, trace=trace) as (uid, execute):
        def read(model, ids, fields):
            return execute(model, "read", [ids], {"fields": fields})
        yield uid, read


def check_odoo(environment, *, observe=None, trace=None):
    with odoo_connection(environment, observe=observe, trace=trace) as (uid, read):
        rows = read("res.users", [uid], ["id"])
    if rows != [{"id": uid}]:
        raise CheckError("unexpected_user_record")
    return {"uid": uid}


def run_once(store, probe=check_odoo):
    claim = store.claim_check()
    if claim is None:
        return False
    run_id, lease, environment, issue = claim
    if environment is None:
        store.finish_check(run_id, lease, "not_executed", {"code": issue})
        return True
    try:
        result = probe(environment)
    except CheckError as exc:
        store.finish_check(run_id, lease, "failed", {"code": str(exc)})
    except RPC_ERRORS:
        store.finish_check(run_id, lease, "failed", {"code": "odoo_rpc_failed"})
    else:
        store.finish_check(run_id, lease, "succeeded", result)
    return True


def runner_identity():
    """Stable, non-secret Runner name recorded with each claim for operator tracing."""
    value = os.getenv("DYBOT_RUNNER_ID") or socket.gethostname()
    cleaned = "".join(char if char.isascii() and (char.isalnum() or char in "._-") else "-" for char in value)
    return cleaned[:80] or "runner"


def run_test_once(store, probe=None, *, runner_id=None):
    batches = Batches(store.engine)
    claim = batches.claim_odoo_check(runner_id)
    if claim is None:
        return False
    rpc_calls = []
    if claim.environment is None:
        completion = Completion(outcome="not_executed", diagnostic=claim.diagnostic)
    else:
        try:
            if probe is None:
                # The batch ID is a 32-hex trace ID; the attempt ID prefix is the parent span.
                result = check_odoo(claim.environment, observe=rpc_calls.append,
                                    trace=(claim.batch_id, claim.attempt_id[:16]))
            else:
                result = probe(claim.environment)
            uid = result["uid"]
        except CheckError as exc:
            completion = Completion(outcome="execution_error", diagnostic=str(exc))
        except RPC_ERRORS:
            completion = Completion(outcome="execution_error", diagnostic="odoo_rpc_failed")
        else:
            completion = Completion(outcome="completed", cleanup_ok=True, evidence=(Evidence(
                case_id=CHECK_CASE, assertion_id=CHECK_ASSERTION, actual=True,
                source="verified_rpc", reference=f"res.users:{uid}",
            ),))
    batches.complete_odoo_check(claim, completion, rpc_calls)
    return True


def _make_log_flusher(batches, claim, log: bytearray, log_lock: Lock):
    sent = {"offset": 0, "seq": 0}
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def flush_log(*, final: bool = False):
        with log_lock:
            if len(log) <= sent["offset"]:
                raw = b""
            else:
                raw = bytes(log[sent["offset"]:])
        if not raw and not final:
            return
        pos = 0
        while pos < len(raw):
            chunk_bytes = raw[pos:pos + 16384]
            is_last = final and (pos + len(chunk_bytes) >= len(raw))
            decoder_state = decoder.getstate()
            chunk_text = decoder.decode(chunk_bytes, final=is_last)
            if chunk_text:
                try:
                    batches.append_run_log(claim.run_id, claim.attempt_id, sent["seq"] + 1, chunk_text)
                except Exception:
                    decoder.setstate(decoder_state)
                    logger.warning("Failed to append live log chunk for run %s", claim.run_id, exc_info=True)
                    return
                sent["seq"] += 1
            pos += len(chunk_bytes)
            sent["offset"] += len(chunk_bytes)
        if final and not raw:
            decoder_state = decoder.getstate()
            tail = decoder.decode(b"", final=True)
            if tail:
                try:
                    batches.append_run_log(claim.run_id, claim.attempt_id, sent["seq"] + 1, tail)
                    sent["seq"] += 1
                except Exception:
                    decoder.setstate(decoder_state)
                    logger.warning("Failed to append trailing live log chunk for run %s", claim.run_id, exc_info=True)

    return flush_log


def run_repository_pytest_once(store, image, *, runner_id=None, sweep_cancellations=True):
    batches = Batches(store.engine)
    expired = sweep_cancellations and batches.expire_pytest_cancellations()
    claim = batches.claim_repository_pytest(runner_id)
    if claim is None:
        return expired
    log = bytearray()
    junit = bytearray()
    tests = None
    receipt = None
    if claim.environment is None:
        completion = Completion(outcome="not_executed", diagnostic=claim.diagnostic)
    else:
        log_lock = Lock()
        flush_log = _make_log_flusher(batches, claim, log, log_lock)

        def should_stop():
            flush_log()
            return batches.pytest_should_stop(claim)

        try:
            package, digest = batches.repository_pytest_package(claim)
            _, receipt = execute_offline_pytest(
                package, digest, image, timeout=claim.timeout_seconds or PYTEST_TIMEOUT,
                log=log, log_lock=log_lock, junit=junit, should_stop=should_stop,
            )
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.exception("Repository pytest runner failed for run %s", claim.run_id)
        flush_log(final=True)
        completion, tests = pytest_completion(receipt, junit)
    batches.complete_repository_pytest(claim, completion, bytes(log) if log else None, tests=tests,
                                      junit=bytes(junit) if tests is not None else None, receipt=receipt)
    return True


def run_odoo_e2e_pytest_once(store, *, runner_id=None, sweep_cancellations=True):
    batches = Batches(store.engine)
    expired = sweep_cancellations and batches.expire_pytest_cancellations()
    claim = batches.claim_odoo_e2e_pytest(runner_id)
    if claim is None:
        return expired
    log = bytearray()
    junit = bytearray()
    rpc_calls = []
    extra_artifacts: dict[str, bytes] = {}
    tests = None
    receipt = None
    if claim.environment is None:
        completion = Completion(outcome="not_executed", diagnostic=claim.diagnostic)
    else:
        log_lock = Lock()
        flush_log = _make_log_flusher(batches, claim, log, log_lock)
        cases = ()
        stopped = Event()
        heartbeat = None
        try:
            package, digest, cases, roles, case_roles, case_data, reference, selected_odoo_user = batches.e2e_pytest_context(claim)

            def renew_lease():
                while not stopped.wait(WRITE_LEASE_SECONDS / 3):
                    try:
                        if not batches.heartbeat_e2e(claim):
                            return
                    except Exception:
                        return

            def should_stop():
                flush_log()
                return batches.pytest_should_stop(claim)

            heartbeat = Thread(target=renew_lease, name="testbot-e2e-heartbeat", daemon=True)
            heartbeat.start()
            receipt = execute_odoo_e2e_pytest(
                package, digest, claim.environment,
                roles=roles, case_roles=case_roles, case_data=case_data, reference=reference,
                selected_odoo_user=selected_odoo_user,
                trace=(claim.batch_id, claim.attempt_id[:16]),
                timeout=claim.timeout_seconds or E2E_PYTEST_TIMEOUT,
                log=log, log_lock=log_lock, junit=junit, rpc_calls=rpc_calls,
                extra_artifacts=extra_artifacts,
                should_stop=should_stop,
            )
        except (OSError, ValueError, RuntimeError, InvalidToken, subprocess.SubprocessError):
            logger.exception("Odoo E2E pytest runner failed for run %s", claim.run_id)
        finally:
            stopped.set()
            if heartbeat is not None:
                heartbeat.join(timeout=2)
        flush_log(final=True)
        completion, tests = e2e_completion(receipt, junit, cases)
    batches.complete_odoo_e2e_pytest(
        claim, completion, bytes(log) if log else None,
        tests=tests, junit=bytes(junit) if tests is not None else None,
        receipt=receipt, rpc_calls=rpc_calls,
        extra_artifacts=extra_artifacts or None,
    )
    return True


def run_cycle(store, *, once=False, runner_id=None, pytest_image=None, dispatch_schedules=True):
    batches = Batches(store.engine)
    scheduled = dispatch_schedules and Repositories(batches).dispatch_due_schedules()
    expired = batches.expire_write_claims()
    cancelled = batches.expire_pytest_cancellations()
    checked = run_once(store)
    tested = run_test_once(store, runner_id=runner_id) if not once or not checked else False
    e2e_ran = (run_odoo_e2e_pytest_once(store, runner_id=runner_id, sweep_cancellations=False)
               if not once or not (checked or tested) else False)
    pytest_ran = (run_repository_pytest_once(store, pytest_image, runner_id=runner_id, sweep_cancellations=False)
                  if pytest_image and (not once or not (checked or tested or e2e_ran)) else False)
    collected = (MCPCollections(store.engine).run_once()
                 if not once or not (checked or tested or e2e_ran or pytest_ran) else False)
    return bool(scheduled or expired or cancelled or checked or tested or e2e_ran or pytest_ran or collected)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--repository-pytest", action="store_true", help="Only claim repository pytest jobs")
    parser.add_argument("--e2e-pytest", action="store_true", help="Only claim Odoo E2E pytest jobs")
    args = parser.parse_args()
    if sum((args.repository_pytest, args.e2e_pytest)) > 1:
        parser.error("Choose at most one dedicated runner mode")
    pytest_image = os.getenv("DYBOT_REPOSITORY_PYTEST_IMAGE")
    if args.repository_pytest and not pytest_image:
        parser.error("--repository-pytest requires DYBOT_REPOSITORY_PYTEST_IMAGE")
    if pytest_image:
        try:
            validate_pytest_image(pytest_image)
        except ValueError as exc:
            parser.error(str(exc))
    store = Store(os.environ["DYBOT_DATABASE_URL"])
    runner_id = runner_identity()
    if args.repository_pytest:
        work = partial(run_repository_pytest_once, store, pytest_image, runner_id=runner_id)
    elif args.e2e_pytest:
        work = partial(run_odoo_e2e_pytest_once, store, runner_id=runner_id)
    else:
        work = partial(run_cycle, store, once=args.once, runner_id=runner_id, pytest_image=pytest_image,
                       dispatch_schedules=scheduler_interval() <= 0)
    if args.once:
        work()
        return
    while True:
        try:
            if not work():
                time.sleep(2)
        except KeyboardInterrupt:
            raise
        except Exception:
            logger.exception("Runner cycle failed; retrying after backoff")
            time.sleep(2)


if __name__ == "__main__":
    main()
