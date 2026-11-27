import argparse
import http.client
import os
import ssl
import time
import xmlrpc.client
from urllib.parse import urlsplit

from dybot.store import Store
from dybot.testbot.batches import Batches, CHECK_ASSERTION, CHECK_CASE, Completion
from dybot.testbot.reports import Evidence

RPC_ERRORS = (OSError, ValueError, xmlrpc.client.Error, http.client.HTTPException)


class CheckError(Exception):
    pass


class TimeoutTransport(xmlrpc.client.SafeTransport):
    def make_connection(self, host):
        # All calls target the registered endpoint and use TLS verification.
        if self._connection and host == self._connection[0]:
            return self._connection[1]
        connection_host, self._extra_headers, _ = self.get_host_info(host)
        connection = http.client.HTTPSConnection(
            connection_host, timeout=15, context=ssl.create_default_context()
        )
        self._connection = host, connection
        return connection


def check_odoo(environment):
    parsed = urlsplit(environment.url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise CheckError("invalid_endpoint")
    password = os.environ.get(environment.password_ref)
    if not password:
        raise CheckError("missing_credentials")
    base = environment.url.rstrip("/") + "/xmlrpc/2"
    with xmlrpc.client.ServerProxy(base + "/common", transport=TimeoutTransport()) as common:
        uid = common.authenticate(environment.database, environment.login, password, {})
    if type(uid) is not int or uid <= 0:
        raise CheckError("authentication_failed")
    with xmlrpc.client.ServerProxy(base + "/object", transport=TimeoutTransport()) as rpc:
        rows = rpc.execute_kw(environment.database, uid, password, "res.users", "read",
                              [[uid]], {"fields": ["id"]})
    if rows != [{"id": uid}]:
        raise CheckError("unexpected_user_record")
    return {"uid": uid}


def run_once(store, probe=check_odoo):
    claim = store.claim_check()
    if claim is None:
        return False
    run_id, lease, environment = claim
    if environment is None:
        store.finish_check(run_id, lease, "not_executed", {"code": "authorization_revoked"})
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


def run_test_once(store, probe=check_odoo):
    batches = Batches(store.engine)
    claim = batches.claim_odoo_check()
    if claim is None:
        return False
    if claim.environment is None:
        completion = Completion(outcome="not_executed", diagnostic="authorization_revoked")
    else:
        try:
            uid = probe(claim.environment)["uid"]
        except CheckError as exc:
            completion = Completion(outcome="execution_error", diagnostic=str(exc))
        except RPC_ERRORS:
            completion = Completion(outcome="execution_error", diagnostic="odoo_rpc_failed")
        else:
            completion = Completion(outcome="completed", cleanup_ok=True, evidence=(Evidence(
                case_id=CHECK_CASE, assertion_id=CHECK_ASSERTION, actual=True,
                source="verified_rpc", reference=f"res.users:{uid}",
            ),))
    batches.complete_odoo_check(claim, completion)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    store = Store(os.environ["DYBOT_DATABASE_URL"])
    if args.once:
        if not run_once(store):
            run_test_once(store)
        return
    while True:
        checked = run_once(store)
        tested = run_test_once(store)
        if not checked and not tested:
            time.sleep(2)


if __name__ == "__main__":
    main()
