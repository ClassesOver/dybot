"""Prepare isolated, verified Odoo browser sessions for trusted Testbot scripts."""

import os
from contextlib import contextmanager
from threading import Event, Thread
from urllib.parse import urlsplit

from dybot.runtime.runner import CheckError, RPC_ERRORS, odoo_base_url, odoo_rpc
from dybot.runtime.store import ENVIRONMENT_PASSWORD_REF, decrypt_environment_password
from dybot.testbot.batches import WRITE_LEASE_SECONDS

WRITE_HEARTBEAT_INTERVAL = WRITE_LEASE_SECONDS / 3


def verified_run_page(browser, batches, run_id, role, *, write_token=None, observe=None, trace=None):
    """Resolve a registered role in the authorized run's environment."""
    environment, account = batches.browser_target(run_id, role, write_token=write_token)
    if account.password_ciphertext:
        password = decrypt_environment_password(account.password_ciphertext)
    elif account.password_ref == ENVIRONMENT_PASSWORD_REF:
        password = (decrypt_environment_password(environment.password_ciphertext)
                    if environment.password_ciphertext else None)
    else:
        password = os.environ.get(account.password_ref)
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


def _check_identity(session, database, uid, company_id):
    if (session.get("db") != database or type(session.get("uid")) is not int
            or session["uid"] != uid or type(session.get("company_id")) is not int
            or session["company_id"] != company_id):
        raise CheckError("browser_identity_mismatch")


@contextmanager
def verified_odoo_page(browser, environment, *, role_login, password, company_id, observe=None, trace=None):
    """Yield a page only after the target and role agree across RPC and browser."""
    if type(company_id) is not int or company_id < 1:
        raise CheckError("invalid_company")
    base = odoo_base_url(environment.url)
    if not password:
        raise CheckError("missing_role_credentials")
    rpc_extra = {k: v for k, v in (("observe", observe), ("trace", trace)) if v is not None}
    try:
        with odoo_rpc(environment, login=role_login, password=password, **rpc_extra) as (uid, execute):
            users = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
    except RPC_ERRORS as exc:
        raise CheckError("role_rpc_failed") from exc
    if len(users) != 1 or users[0].get("id") != uid:
        raise CheckError("role_rpc_identity_mismatch")
    company = users[0].get("company_id")
    if not isinstance(company, (list, tuple)) or not company or company[0] != company_id:
        raise CheckError("role_rpc_company_mismatch")

    context = browser.new_context()
    try:
        session = _web_session(context, base + "/web/session/authenticate", {
            "db": environment.database, "login": role_login, "password": password,
        })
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
    finally:
        context.close()
