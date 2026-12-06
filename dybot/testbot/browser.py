"""Prepare isolated, verified Odoo browser sessions for trusted Testbot scripts."""

import os
import secrets
import time
from contextlib import contextmanager
from threading import Event, Thread
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken

from dybot.runtime.runner import CheckError, OdooRPCError, RPC_ERRORS, odoo_base_url, odoo_rpc
from dybot.runtime.store import ENVIRONMENT_PASSWORD_REF, decrypt_environment_password
from dybot.testbot.batches import WRITE_LEASE_SECONDS

WRITE_HEARTBEAT_INTERVAL = WRITE_LEASE_SECONDS / 3


def verified_run_page(browser, batches, run_id, role, *, write_token=None, observe=None, trace=None):
    """Resolve a registered role in the authorized run's environment."""
    environment, account = batches.browser_target(run_id, role, write_token=write_token)
    try:
        if account.password_ciphertext:
            password = decrypt_environment_password(account.password_ciphertext)
        elif account.password_ref == ENVIRONMENT_PASSWORD_REF:
            password = (decrypt_environment_password(environment.password_ciphertext)
                        if environment.password_ciphertext else None)
        else:
            from dybot.testbot.e2e_runner import is_allowed_role_password_ref
            if not is_allowed_role_password_ref(account.password_ref):
                raise CheckError("invalid_environment_credentials")
            password = os.environ.get(account.password_ref)
    except (RuntimeError, InvalidToken) as exc:
        raise CheckError("invalid_environment_credentials") from exc
    extra = {k: v for k, v in (("observe", observe), ("trace", trace)) if v is not None}
    page = verified_odoo_page(
        browser, environment, role_login=account.login,
        password=password, company_id=account.company_id, **extra,
    )
    return _keep_write_alive(page, batches, run_id, write_token) if write_token else page


@contextmanager
def _keep_write_alive(page, batches, run_id, token):
    stopped = Event()
    failures = []

    def renew():
        while not stopped.wait(WRITE_HEARTBEAT_INTERVAL):
            try:
                batches.heartbeat_write(run_id, token)
            except Exception as exc:
                failures.append(exc)
                return

    worker = Thread(target=renew, name="testbot-write-heartbeat")
    try:
        batches.heartbeat_write(run_id, token)
        worker.start()
        try:
            with page as checked_page:
                if failures:
                    raise CheckError("write_heartbeat_failed") from failures[0]
                batches.heartbeat_write(run_id, token)
                yield checked_page
        finally:
            stopped.set()
            worker.join()
        if failures:
            raise CheckError("write_heartbeat_failed") from failures[0]
        batches.heartbeat_write(run_id, token)
    except BaseException as exc:
        try:
            batches.mark_write_unknown(run_id, token)
        except Exception as mark_error:
            exc.add_note(f"Could not mark write claim for reconciliation: {type(mark_error).__name__}")
        raise


def _web_session(context, endpoint, params):
    response = context.request.post(endpoint, data={
        "jsonrpc": "2.0", "method": "call", "id": 1, "params": params,
    }, max_redirects=0, timeout=15000)
    try:
        if not response.ok or response.url != endpoint:
            raise CheckError("browser_session_endpoint_mismatch")
        try:
            payload = response.json()
        except ValueError as exc:
            raise CheckError("browser_session_invalid_response") from exc
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, dict) or "error" in payload:
            raise CheckError("browser_session_failed")
        return result
    finally:
        response.dispose()


class BrowserDatasetError(OdooRPCError, CheckError):
    """保留浏览器 RPC 的既有错误分类，同时允许用例识别业务校验。"""


def _web_dataset_call(context, endpoint, model, method, args, kwargs=None, *, observe=None, trace=None):
    span_id = secrets.token_hex(8)
    headers = {"traceparent": f"00-{trace[0]}-{span_id}-01"} if trace else None
    record = {
        "service": "object", "method": "execute_kw", "model": model, "operation": method,
        "span_id": span_id, "started_at_ms": time.time_ns() // 1_000_000, "retried": False,
    }
    started = time.perf_counter()
    stage = "transport"
    try:
        post_kwargs = {"data": {
            "jsonrpc": "2.0", "method": "call", "id": 1,
            "params": {"model": model, "method": method, "args": args, "kwargs": kwargs or {}},
        }, "max_redirects": 0, "timeout": 15000}
        if headers is not None:
            post_kwargs["headers"] = headers
        response = context.request.post(endpoint, **post_kwargs)
        try:
            stage = "http"
            status_code = getattr(response, "status", None)
            if isinstance(status_code, int):
                record["http_status"] = status_code
            if not response.ok or response.url != endpoint:
                raise CheckError("browser_dataset_endpoint_mismatch")
            stage = "protocol"
            try:
                payload = response.json()
            except ValueError as exc:
                raise CheckError("browser_dataset_invalid_response") from exc
            if isinstance(payload, dict) and "error" in payload:
                stage = "remote"
                raise BrowserDatasetError(payload["error"], "browser_dataset_call_failed")
            if not isinstance(payload, dict) or "result" not in payload:
                raise CheckError("browser_dataset_call_failed")
            result = payload["result"]
        finally:
            response.dispose()
    except Exception:
        if observe is not None:
            observe({**record, "status": "error", "error_stage": stage,
                     "duration_ms": int((time.perf_counter() - started) * 1000)})
        raise
    if observe is not None:
        observe({**record, "status": "ok",
                 "duration_ms": int((time.perf_counter() - started) * 1000)})
    return result


def _destroy_web_session(context, endpoint):
    response = context.request.post(endpoint, data={
        "jsonrpc": "2.0", "method": "call", "id": 1, "params": {},
    }, max_redirects=0, timeout=15000)
    try:
        if not response.ok or response.url != endpoint:
            raise CheckError("browser_session_destroy_failed")
        try:
            payload = response.json()
        except ValueError as exc:
            raise CheckError("browser_session_destroy_failed") from exc
        if not isinstance(payload, dict) or "error" in payload:
            raise CheckError("browser_session_destroy_failed")
    finally:
        response.dispose()


def _check_identity(session, database, uid, company_id=None, login=None):
    if (session.get("db") != database or type(session.get("uid")) is not int
            or session["uid"] != uid or type(session.get("company_id")) is not int
            or (company_id is not None and session["company_id"] != company_id)
            or (login is not None and session.get("username") is not None
                and session.get("username") != login)):
        raise CheckError("browser_identity_mismatch")


@contextmanager
def verified_odoo_session(context, environment, *, login=None, password=None, selected_odoo_user=None, observe=None, trace=None):
    """Authenticate once, optionally switch through dy-base, then destroy the session."""
    base = odoo_base_url(environment.url)
    login = login or environment.login
    if not password and login == environment.login:
        password = getattr(environment, "password", None)
    password_ciphertext = getattr(environment, "password_ciphertext", None)
    if not password and login == environment.login and password_ciphertext:
        try:
            password = decrypt_environment_password(password_ciphertext)
        except (RuntimeError, InvalidToken) as exc:
            raise CheckError("invalid_environment_credentials") from exc
    if not password and login == environment.login:
        password = os.environ.get("DYBOT_E2E_ENV_PASSWORD")
    if not password:
        raise CheckError("missing_credentials")
    endpoint = base + "/web/session/authenticate"
    authenticated = _web_session(context, endpoint, {
        "db": environment.database, "login": login, "password": password,
    })
    uid = authenticated.get("uid")
    if type(uid) is not int or uid < 1:
        raise CheckError("browser_session_authentication_failed")
    failed = False
    try:
        expected_login = login
        if selected_odoo_user is not None:
            selected_uid = selected_odoo_user["id"]
            selected_login = selected_odoo_user["login"]
            wizard_ids = _web_dataset_call(context, base + "/web/dataset/call_kw",
                                           "dy.switch.user", "create", [[{"user_id": selected_uid}]],
                                           observe=observe, trace=trace)
            if not isinstance(wizard_ids, (list, tuple)) or len(wizard_ids) != 1:
                raise CheckError("odoo_user_switch_failed")
            _web_dataset_call(context, base + "/web/dataset/call_kw",
                              "dy.switch.user", "confirm", [[wizard_ids[0]]],
                              observe=observe, trace=trace)
            uid = selected_uid
            expected_login = selected_login
        session = _web_session(context, base + "/web/session/get_session_info", {})
        _check_identity(session, environment.database, uid, login=expected_login)
        execute = lambda model, method, args, kwargs=None: _web_dataset_call(
            context, base + "/web/dataset/call_kw", model, method, args, kwargs,
            observe=observe, trace=trace,
        )
        yield uid, execute
    except BaseException:
        failed = True
        raise
    finally:
        try:
            _destroy_web_session(context, base + "/web/session/destroy")
        except Exception:
            if not failed:
                raise


@contextmanager
def verified_odoo_page(browser, environment, *, role_login=None, password=None, company_id=None,
                        selected_odoo_user=None, observe=None, trace=None):
    """Yield a page only after the target and role agree across RPC and browser."""
    if company_id is not None and (type(company_id) is not int or company_id < 1):
        raise CheckError("invalid_company")
    base = odoo_base_url(environment.url)
    context = browser.new_context()
    try:
        if selected_odoo_user is None and role_login is not None:
            try:
                rpc_extra = {key: value for key, value in (("observe", observe), ("trace", trace))
                             if value is not None}
                with odoo_rpc(environment, login=role_login, password=password, **rpc_extra) as (uid, execute):
                    users = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
            except RPC_ERRORS as exc:
                raise CheckError("role_rpc_failed") from exc
            if len(users) != 1 or users[0].get("id") != uid:
                raise CheckError("role_rpc_identity_mismatch")
            company = users[0].get("company_id")
            if not isinstance(company, (list, tuple)) or not company or (
                company_id is not None and company[0] != company_id
            ):
                raise CheckError("role_rpc_company_mismatch")
            session = _web_session(context, base + "/web/session/authenticate", {
                "db": environment.database, "login": role_login, "password": password,
            })
            failed = False
            try:
                _check_identity(session, environment.database, uid, company_id)
                page = context.new_page()
                page.goto(base + "/web", timeout=15000)
                target = urlsplit(base)
                actual = urlsplit(page.url)
                if (actual.scheme, actual.netloc, actual.path.rstrip("/")) != (
                    target.scheme, target.netloc, target.path + "/web",
                ):
                    raise CheckError("browser_route_mismatch")
                session = _web_session(context, base + "/web/session/get_session_info", {})
                _check_identity(session, environment.database, uid, company_id)
                yield page
            except BaseException:
                failed = True
                raise
            finally:
                try:
                    _destroy_web_session(context, base + "/web/session/destroy")
                except Exception:
                    if not failed:
                        raise
            return
        with verified_odoo_session(
            context, environment, login=role_login, password=password,
            selected_odoo_user=selected_odoo_user, observe=observe, trace=trace,
        ) as (uid, execute):
            if company_id is not None:
                users = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
                company = users[0].get("company_id") if users else None
                if not isinstance(company, (list, tuple)) or not company or company[0] != company_id:
                    raise CheckError("role_rpc_company_mismatch")
            page = context.new_page()
            page.goto(base + "/web", timeout=15000)
            target = urlsplit(base)
            actual = urlsplit(page.url)
            if (actual.scheme, actual.netloc, actual.path.rstrip("/")) != (
                target.scheme, target.netloc, target.path + "/web",
            ):
                raise CheckError("browser_route_mismatch")
            yield page
    finally:
        context.close()
