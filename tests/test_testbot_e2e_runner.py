"""End-to-end tests for MCP standardized case authoring and generic Odoo E2E pytest + Playwright execution."""

from contextlib import contextmanager
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import ssl
import subprocess
import sys
import threading
import textwrap
import time

import pytest
from alembic import command
from alembic.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.runtime.runner import run_cycle
from dybot.runtime.store import Environment, EnvironmentGrant, Run, Store, encrypt_environment_password
from dybot.testbot.batches import Batches, Completion, EnvironmentDatabase, RoleSettings, Target, WriteSlot
from dybot.testbot.e2e_runner import (
    CONFTEST_SOURCE,
    MAX_PYTEST_LOG_BYTES,
    _redact_secrets,
    _sanitized_env,
    _secret_overlap,
    _terminate_process_tree,
    e2e_completion,
)
from dybot.testbot.reports import AssertionPlan, CasePlan, Evidence


def test_e2e_case_fixture_value_explains_that_it_is_not_callable():
    from dataclasses import dataclass

    start = CONFTEST_SOURCE.index("@dataclass(frozen=True)\nclass E2ECase:")
    end = CONFTEST_SOURCE.index("\n\ndef _append_rpc", start)
    namespace = {"dataclass": dataclass}
    exec(CONFTEST_SOURCE[start:end], namespace)
    case = namespace["E2ECase"]("CASE-1", 1, "dy_fin_acc", None, "", "Create a voucher", "Voucher is saved", ())
    assert case.role is None

    with pytest.raises(TypeError, match=r"fixture object.*without parentheses"):
        case()


def test_e2e_case_fixture_preserves_an_unconfigured_role_as_none():
    from dataclasses import dataclass

    start = CONFTEST_SOURCE.index("@dataclass(frozen=True)\nclass E2ECase:")
    end = CONFTEST_SOURCE.index("\n\ndef _append_rpc", start)
    class_start = CONFTEST_SOURCE.index("@pytest.fixture\ndef e2e_case(request)", end)
    class_end = CONFTEST_SOURCE.index("\n\n@pytest.fixture", class_start + 1)
    namespace = {
        "dataclass": dataclass,
        "pytest": pytest,
        "E2ECase": None,
        "_RUNTIME": {"case_data": {"GL-001": {
            "revision": 1,
            "module": "dy_fin_acc",
            "role": None,
            "steps": "Create a voucher",
            "expected": "Voucher is saved",
        }}},
    }
    exec(CONFTEST_SOURCE[start:end], namespace)
    exec(CONFTEST_SOURCE[class_start:class_end], namespace)

    class Marker:
        args = ("GL-001",)

    class Request:
        node = type("Node", (), {"iter_markers": lambda _self, name: [Marker()]})()

    case = namespace["e2e_case"].__wrapped__(Request())
    assert case.role is None


@pytest.mark.parametrize(
    ("case_roles", "default_role", "expected_role"),
    [
        ({"GL-001": "auditor", "GL-002": "poster"}, None, "auditor"),
        ({"GL-001": "auditor"}, "auditor", "auditor"),
        ({"GL-002": "poster"}, None, None),
        ({}, "default", "default"),
    ],
)
def test_node_default_role_uses_case_mapping_and_shared_default(case_roles, default_role, expected_role):
    start = CONFTEST_SOURCE.index("def _node_default_role(node)")
    end = CONFTEST_SOURCE.index("\n\ndef _resolve_role", start)
    namespace = {"_RUNTIME": {"case_roles": case_roles, "default_role": default_role}}
    exec(CONFTEST_SOURCE[start:end], namespace)

    class Marker:
        args = ("GL-001",)

    class Node:
        def iter_markers(self, name):
            assert name == "case"
            return [Marker()]

    assert namespace["_node_default_role"](Node()) == expected_role


def test_resolve_role_uses_registered_credentials_for_case_mapping():
    """确认用例岗位映射最终选择对应的已登记账号凭据。"""
    start = CONFTEST_SOURCE.index("def _node_default_role(node)")
    end = CONFTEST_SOURCE.index("\n\ndef pytest_collection_modifyitems", start)
    namespace = {
        "pytest": pytest,
        "_RUNTIME": {
            "case_roles": {"GL-001": "auditor"},
            "default_role": None,
            "roles": {"auditor": {
                "login": "audit-user",
                "password_ref": "DYBOT_E2E_ROLE_PW_0",
                "company_id": 3,
            }},
            "environment": {"id": "test-environment", "login": "default-user",
                             "password_ref": "DYBOT_E2E_ENV_PASSWORD"},
        },
    }
    exec(CONFTEST_SOURCE[start:end], namespace)

    class Marker:
        args = ("GL-001",)

    class Node:
        def iter_markers(self, name):
            assert name == "case"
            return [Marker()]

    assert namespace["_resolve_role"](Node(), None, require_company=True) == (
        "auditor", "audit-user", "DYBOT_E2E_ROLE_PW_0", 3,
    )


def _fixture_source(name):
    marker = f"@pytest.fixture\ndef {name}(request):"
    start = CONFTEST_SOURCE.index(marker)
    end = CONFTEST_SOURCE.index("\n\n@pytest.fixture", start + 1)
    return CONFTEST_SOURCE[start:end]


def test_feature_gate_resolves_odoo_rpc_only_when_needed_and_caches_probes():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("feature_gate"), namespace)
    rpc_calls = []
    probe_calls = []

    def execute(*args):
        rpc_calls.append(args)
        return 1

    class Request:
        def getfixturevalue(self, name):
            assert name == "odoo_rpc"
            return lambda: (7, execute)

    gate = namespace["feature_gate"].__wrapped__(Request())
    assert rpc_calls == []

    def probe(rpc):
        probe_calls.append(rpc)
        return rpc("res.company", "search_count", [[]], {}) > 0

    gate.require("ledger", probe, "Ledger addon is unavailable")
    gate.require("ledger", lambda _rpc: False, "The cached probe must be reused")

    assert len(rpc_calls) == 1
    assert len(probe_calls) == 1


def test_feature_gate_skips_with_reason_when_capability_is_unavailable():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("feature_gate"), namespace)

    class Request:
        def getfixturevalue(self, name):
            assert name == "odoo_rpc"
            return lambda: (7, lambda *_args: 0)

    gate = namespace["feature_gate"].__wrapped__(Request())
    with pytest.raises(pytest.skip.Exception, match="budget_accounting: budget addon is unavailable"):
        gate.require("budget_accounting", lambda _execute: False, "budget addon is unavailable")


def test_feature_gate_rejects_non_boolean_probe_results():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("feature_gate"), namespace)

    class Request:
        def getfixturevalue(self, name):
            assert name == "odoo_rpc"
            return lambda: (7, lambda *_args: None)

    gate = namespace["feature_gate"].__wrapped__(Request())
    with pytest.raises(pytest.fail.Exception, match="must return bool"):
        gate.require("cash_flow", lambda _execute: None, "cash flow is unavailable")


def test_feature_gate_validates_a_probe_even_when_the_capability_is_cached():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("feature_gate"), namespace)
    fixture_calls = []

    class Request:
        def getfixturevalue(self, name):
            assert name == "odoo_rpc"
            fixture_calls.append(name)
            return lambda: (7, lambda *_args: True)

    gate = namespace["feature_gate"].__wrapped__(Request())
    gate.require("ledger", lambda _execute: True, "Ledger addon is unavailable")
    with pytest.raises(pytest.fail.Exception, match="probe must be callable"):
        gate.require("ledger", None, "Ledger addon is unavailable")
    assert fixture_calls == ["odoo_rpc"]


def test_voucher_interface_uses_company_flag_and_caches_company_read():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("voucher_interface"), namespace)
    calls = []

    def execute(model, method, args, kwargs):
        calls.append((model, method, args, kwargs))
        if model == "res.users":
            return [{"id": 7, "company_id": [31, "Company"]}]
        return [{"id": 31, "is_new_acc": True}]

    class Request:
        def getfixturevalue(self, name):
            assert name == "odoo_rpc"
            return lambda role=None: (7, execute)

    interface = namespace["voucher_interface"].__wrapped__(Request())
    assert interface.is_new() is True
    assert interface.is_new() is True
    assert [call[0] for call in calls] == ["res.users", "res.company"]


def test_voucher_interface_skips_a_case_for_the_other_company_interface():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("voucher_interface"), namespace)

    def execute(model, method, args, kwargs):
        if model == "res.users":
            return [{"id": 7, "company_id": [31, "Company"]}]
        return [{"id": 31, "is_new_acc": True}]

    class Request:
        def getfixturevalue(self, name):
            return lambda role=None: (7, execute)

    interface = namespace["voucher_interface"].__wrapped__(Request())
    with pytest.raises(pytest.skip.Exception, match="voucher interface is new, case requires old"):
        interface.require(False)


def test_voucher_interface_rejects_non_boolean_company_configuration():
    from types import SimpleNamespace

    namespace = {"pytest": pytest, "SimpleNamespace": SimpleNamespace}
    exec(_fixture_source("voucher_interface"), namespace)

    def execute(model, method, args, kwargs):
        if model == "res.users":
            return [{"id": 7, "company_id": [31, "Company"]}]
        return [{"id": 31, "is_new_acc": "yes"}]

    class Request:
        def getfixturevalue(self, name):
            return lambda role=None: (7, execute)

    interface = namespace["voucher_interface"].__wrapped__(Request())
    with pytest.raises(pytest.fail.Exception, match="must return bool"):
        interface.is_new()


@contextmanager
def mock_odoo_https_server(tmp_path: Path, *, database: str = "erp_uat"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "odoo-cert.pem"
    key_path = tmp_path / "odoo-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )

    records: dict[str, dict[int, dict]] = {"purchase.order": {}, "stock.picking": {}}
    next_id = 100
    state_lock = threading.Lock()
    accounts = {
        ("reader", "reader-secret"): {"uid": 2, "company_id": 1},
        ("buyer-user", "buyer-secret"): {"uid": 11, "company_id": 4},
        ("warehouse-user", "warehouse-secret"): {"uid": 12, "company_id": 4},
    }
    sessions: dict[str, dict] = {}
    switch_events = []
    destroy_events = []
    switch_wizards = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _json(self, payload: dict, *, cookie: str | None = None):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            nonlocal next_id
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            req_id = body.get("id", 1)
            params = body.get("params") or {}

            if self.path == "/web/session/authenticate":
                account = accounts.get((params.get("login"), params.get("password")))
                if params.get("db") != database or account is None:
                    self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "Auth failed"}})
                    return
                sid = f"sid-{account['uid']}"
                info = {"db": database, "uid": account["uid"], "company_id": account["company_id"],
                        "username": params.get("login")}
                sessions[sid] = info
                self._json({"jsonrpc": "2.0", "id": req_id, "result": info}, cookie=f"session_id={sid}; Path=/; Secure")
                return

            if self.path == "/web/session/get_session_info":
                cookie_header = self.headers.get("Cookie") or ""
                sid = ""
                for part in cookie_header.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == "session_id":
                        sid = v
                info = sessions.get(sid)
                if info is None:
                    self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "No session"}})
                else:
                    self._json({"jsonrpc": "2.0", "id": req_id, "result": info})
                return

            if self.path == "/web/session/destroy":
                cookie_header = self.headers.get("Cookie") or ""
                for part in cookie_header.split(";"):
                    key, _, value = part.strip().partition("=")
                    if key == "session_id":
                        destroy_events.append(sessions.pop(value, None))
                self._json({"jsonrpc": "2.0", "id": req_id, "result": True})
                return

            if self.path == "/web/dataset/call_kw":
                cookie_header = self.headers.get("Cookie") or ""
                sid = next((part.strip().split("=", 1)[1] for part in cookie_header.split(";")
                            if part.strip().startswith("session_id=")), "")
                session = sessions.get(sid)
                model = params.get("model")
                method = params.get("method")
                args = params.get("args") or []
                if session is None or model != "dy.switch.user":
                    self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "Denied"}})
                    return
                if method == "create":
                    wizard_id = len(switch_wizards) + 1
                    switch_wizards[wizard_id] = args[0][0]["user_id"]
                    self._json({"jsonrpc": "2.0", "id": req_id, "result": [wizard_id]})
                    return
                if method == "confirm":
                    target_uid = switch_wizards[args[0][0]]
                    target_login, account = next((login, account) for (login, _), account in accounts.items()
                                                 if account["uid"] == target_uid)
                    new_sid = f"sid-{target_uid}-switched-{len(switch_events) + 1}"
                    sessions.pop(sid, None)
                    sessions[new_sid] = {"db": database, "uid": target_uid,
                                         "company_id": account["company_id"], "username": target_login}
                    switch_events.append(target_uid)
                    self._json({"jsonrpc": "2.0", "id": req_id, "result": True},
                               cookie=f"session_id={new_sid}; Path=/; Secure")
                    return
                self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "Unsupported"}})
                return

            if self.path == "/jsonrpc":
                service = params.get("service")
                method = params.get("method")
                args = params.get("args") or []
                if service == "common" and method == "authenticate":
                    db_name, login, password, _ = args
                    account = accounts.get((login, password))
                    uid = account["uid"] if db_name == database and account else False
                    self._json({"jsonrpc": "2.0", "id": req_id, "result": uid})
                    return
                if service == "object" and method == "execute_kw":
                    db_name, uid, password, model, op, m_args, m_kwargs = args
                    valid = any(
                        db_name == database and acc["uid"] == uid and pw == password
                        for (_, pw), acc in accounts.items()
                    )
                    if not valid:
                        self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "Denied"}})
                        return
                    if model == "res.users" and op == "read":
                        target_uid = m_args[0][0]
                        company_id = next(
                            acc["company_id"] for acc in accounts.values() if acc["uid"] == target_uid
                        )
                        self._json({
                            "jsonrpc": "2.0", "id": req_id,
                            "result": [{"id": target_uid, "company_id": [company_id, "ERP Corp"]}],
                        })
                        return
                    with state_lock:
                        table = records.setdefault(model, {})
                        if op == "create":
                            vals = dict(m_args[0])
                            next_id += 1
                            rec_id = next_id
                            table[rec_id] = {"id": rec_id, "state": "draft", **vals}
                            self._json({"jsonrpc": "2.0", "id": req_id, "result": rec_id})
                            return
                        if op == "write":
                            ids, vals = m_args
                            for rec_id in ids:
                                table[rec_id].update(vals)
                            self._json({"jsonrpc": "2.0", "id": req_id, "result": True})
                            return
                        if op == "read":
                            ids = m_args[0]
                            fields = m_kwargs.get("fields")
                            out = [
                                {k: v for k, v in table[i].items() if not fields or k in fields or k == "id"}
                                for i in ids if i in table
                            ]
                            self._json({"jsonrpc": "2.0", "id": req_id, "result": out})
                            return
                        if op == "search_read":
                            domain = m_args[0] if m_args else []
                            out = []
                            for row in table.values():
                                if all(row.get(f) == val for f, op_sym, val in domain if op_sym == "="):
                                    out.append(dict(row))
                            self._json({"jsonrpc": "2.0", "id": req_id, "result": out})
                            return
                self._json({"jsonrpc": "2.0", "id": req_id, "error": {"message": "Unsupported RPC"}})
                return

            if self.path == "/api/confirm":
                with state_lock:
                    model = params.get("model")
                    rec_id = int(params.get("id"))
                    new_state = params.get("state", "confirmed")
                    records[model][rec_id]["state"] = new_state
                self._json({"ok": True, "state": new_state})
                return

            self.send_error(404)

        def do_GET(self):
            if self.path.startswith("/web"):
                html = """<!doctype html>
<html>
<body>
  <h1 id="odoo-shell">Odoo Generic Web Client</h1>
  <div id="status-badge">draft</div>
  <button name="button_confirm" onclick="confirmRecord()">Confirm</button>
  <script>
    async function confirmRecord() {
      const hash = new URLSearchParams(window.location.hash.slice(1));
      const model = hash.get('model') || 'purchase.order';
      const id = Number(hash.get('id') || '0');
      const nextState = model === 'purchase.order' ? 'purchase' : 'done';
      await fetch('/api/confirm', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({params: {model, id, state: nextState}}),
      });
      document.getElementById('status-badge').textContent = nextState;
    }
  </script>
</body>
</html>""".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ssl_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{port}", cert_path, records, {
            "switch_events": switch_events,
            "destroy_events": destroy_events,
            "sessions": sessions,
        }
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_authoring_and_generic_odoo_e2e_pytest_end_to_end(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'e2e.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")
    command.upgrade(Config("alembic.ini"), "head")

    with mock_odoo_https_server(tmp_path) as (odoo_url, cert_path, odoo_records, session_events):
        monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
        store = Store(url)
        store.add_user("ai-author", "test-password")
        store.add_environment("uat", "UAT ERP", odoo_url, "erp_uat", "reader", "")
        store.add_environment("uat-alias", "UAT Alias", odoo_url, "erp_uat", "reader", "")
        for env_id in ("uat", "uat-alias"):
            with Session(store.engine) as db, db.begin():
                db.get(Environment, env_id).password_ciphertext = encrypt_environment_password("reader-secret")
            store.grant_environment("ai-author", env_id)
            with Session(store.engine) as db, db.begin():
                db.get(EnvironmentGrant, ("ai-author", env_id)).test_case_edit = True

        batches = Batches(store.engine)
        batches.register_database("uat", "shared-erp-uat")
        batches.register_database("uat-alias", "shared-erp-uat")
        for env_id in ("uat", "uat-alias"):
            batches.register_role(env_id, RoleSettings(
                role="buyer", login="buyer-user", password="buyer-secret", company_id=4,
            ))
            batches.register_role(env_id, RoleSettings(
                role="warehouse", login="warehouse-user", password="warehouse-secret", company_id=4,
            ))
        batches.register_role("uat-alias", RoleSettings(
            role="reader", login="reader", use_environment_password=True, company_id=1,
        ))

        mcp_token, _ = store.issue("ai-author", "mcp")
        with TestClient(create_app(store), base_url="https://testserver") as client:
            def mcp(name: str, arguments: dict):
                res = client.post(
                    "/mcp",
                    headers={
                        "Authorization": f"Bearer {mcp_token}",
                        "Accept": "application/json, text/event-stream",
                    },
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments}},
                ).json()["result"]
                assert not res.get("isError"), res
                if "structuredContent" in res:
                    return res["structuredContent"]
                return json.loads(res["content"][0]["text"])

            # 1. AI writes standardized cases across Purchase & Stock modules via MCP
            saved_cases = mcp("test_case_save", {
                "environment_id": "uat",
                "items": [
                    {
                        "id": "PURCHASE-001",
                        "expected_revision": 0,
                        "module": "purchase",
                        "role": "buyer",
                        "preconditions": "Buyer role registered",
                        "steps": "Create RFQ via RPC, confirm in Odoo web form, assert state == purchase",
                        "expected": "Purchase order reaches purchase state",
                        "assertions": [{"id": "state", "expected": "purchase"}],
                    },
                    {
                        "id": "STOCK-001",
                        "expected_revision": 0,
                        "module": "stock",
                        "role": "warehouse",
                        "steps": "Create stock picking and validate in Odoo web form",
                        "expected": "Stock picking reaches done state",
                        "assertions": [{"id": "state", "expected": "done"}],
                    },
                ],
            })["result"]
            assert [(c["id"], c["revision"], c["status"]) for c in saved_cases] == [
                ("PURCHASE-001", 1, "ready"),
                ("STOCK-001", 1, "ready"),
            ]

            # 2. AI creates repository & saves generic multi-module E2E pytest + Playwright script via MCP
            repo = mcp("test_repository_create", {
                "data": {"environment_id": "uat", "slug": "erp-e2e", "name": "ERP E2E Suite"},
            })
            e2e_code = textwrap.dedent("""
                import os
                import pytest
                from playwright.sync_api import expect

                @pytest.mark.case("PURCHASE-001")
                def test_purchase_rfq_confirmation(odoo_page, odoo_rpc, e2e_context, e2e_case, record_assertion):
                    # Center database URL must never leak into the E2E subprocess
                    assert "DYBOT_DATABASE_URL" not in os.environ
                    assert (e2e_case.module, e2e_case.role, e2e_case.steps) == (
                        "purchase", "buyer", "Create RFQ via RPC, confirm in Odoo web form, assert state == purchase"
                    )
                    assert e2e_case.expected == "Purchase order reaches purchase state"
                    uid, execute = odoo_rpc("buyer")
                    assert uid == 11
                    po_id = execute("purchase.order", "create", [{"partner_ref": e2e_context.reference}], {})
                    page = odoo_page("buyer")
                    page.goto(f"{e2e_context.base_url}/web#id={po_id}&model=purchase.order&view_type=form")
                    page.locator('button[name="button_confirm"]').click()
                    expect(page.locator("#status-badge")).to_have_text("purchase")
                    rows = execute("purchase.order", "read", [[po_id]], {"fields": ["state", "partner_ref"]})
                    assert rows == [{"id": po_id, "state": "purchase", "partner_ref": e2e_context.reference}]
                    record_assertion("state", rows[0]["state"])

                @pytest.mark.case("STOCK-001")
                def test_stock_picking_validation(odoo_page, odoo_rpc, e2e_context, e2e_case, record_assertion):
                    uid, execute = odoo_rpc("warehouse")
                    assert uid == 12
                    assert (e2e_case.module, e2e_case.role) == ("stock", "warehouse")
                    pick_id = execute("stock.picking", "create", [{"origin": e2e_context.reference}], {})
                    page = odoo_page("warehouse")
                    page.goto(f"{e2e_context.base_url}/web#id={pick_id}&model=stock.picking&view_type=form")
                    page.locator('button[name="button_confirm"]').click()
                    expect(page.locator("#status-badge")).to_have_text("done")
                    rows = execute("stock.picking", "read", [[pick_id]], {"fields": ["state"]})
                    assert rows == [{"id": pick_id, "state": "done"}]
                    record_assertion("state", rows[0]["state"])
            """).lstrip()

            script = mcp("test_repository_script_save", {
                "repository_id": repo["id"],
                "data": {
                    "path": "tests/test_erp_e2e.py",
                    "expected_revision": 0,
                    "content": e2e_code,
                    "cases": [
                        {"case_id": "PURCHASE-001", "revision": 1},
                        {"case_id": "STOCK-001", "revision": 1},
                    ],
                },
            })
            assert script["executor"] == "odoo-e2e-pytest"

            # 3. Also set up an alias environment script sharing the same physical DB to verify write-slot serialization
            mcp("test_case_save", {
                "environment_id": "uat-alias",
                "items": [{
                    "id": "ALIAS-001",
                    "expected_revision": 0,
                    "module": "purchase",
                    "role": "reader",
                    "steps": "Check write slot serialization and environment credentials",
                }],
            })
            alias_repo = mcp("test_repository_create", {
                "data": {"environment_id": "uat-alias", "slug": "alias-e2e", "name": "Alias E2E"},
            })
            alias_script = mcp("test_repository_script_save", {
                "repository_id": alias_repo["id"],
                "data": {
                    "path": "tests/test_alias.py",
                    "expected_revision": 0,
                    "content": (
                        "import pytest\n\n@pytest.mark.case('ALIAS-001')\n"
                        "def test_alias(odoo_rpc, record_assertion):\n"
                        "    uid, _ = odoo_rpc()\n"
                        "    assert uid == 2\n"
                        "    record_assertion('e2e_passed', uid == 2)\n"
                    ),
                    "cases": [{"case_id": "ALIAS-001", "revision": 1}],
                },
            })

            started = mcp("test_batch_start", {
                "targets": [
                    {"environment_id": "uat", "script_id": script["script_id"], "revision": "r1"},
                    {"environment_id": "uat-alias", "script_id": alias_script["script_id"], "revision": "r1"},
                ],
                "request_id": "e2e-batch-1",
            })
            queue_info = mcp("test_runner_list", {"environment_id": "uat"})
            assert queue_info["queue"]["queued_e2e"] == 1

            # Verify physical DB write-slot mutual exclusion: claiming first locks out second on same physical DB
            first_claim = batches.claim_odoo_e2e_pytest("test-worker")
            assert first_claim is not None
            assert batches.claim_odoo_e2e_pytest("test-worker-2") is None
            # Expire lease without touching WriteSlot? No, revert first_claim cleanly or complete via runner:
            with Session(store.engine) as db, db.begin():
                db.query(WriteSlot).delete()
                db.execute(update(Run).where(Run.id == first_claim.run_id).values(
                    status="test_queued", lease_token=None, lease_until=None,
                ))

            # Execute both queued E2E runs through the standard Runner cycle
            assert run_cycle(store, once=True, runner_id="center-e2e")
            assert run_cycle(store, once=True, runner_id="center-e2e")

            batch_result = mcp("test_batch_get", {"batch_id": started["id"]})
            assert batch_result["all_passed"] is True, json.dumps(batch_result["runs"], ensure_ascii=False)

            uat_run_id = next(r["id"] for r in batch_result["runs"] if r["environment_id"] == "uat")
            report = mcp("test_report_get", {"run_id": uat_run_id})
            assert report["result"]["result"] == "passed"
            assert [c["id"] for c in report["result"]["cases"]] == ["PURCHASE-001", "STOCK-001"]
            assert all(c["result"] == "passed" for c in report["result"]["cases"])
            assert [c["assertions"][0]["actual"] for c in report["result"]["cases"]] == ["purchase", "done"]
            assert len(report["result"]["pytest_tests"]) == 2

            trace = mcp("test_batch_trace_get", {"batch_id": started["id"]})
            assert trace["conclusion"] == "passed"
            assert trace["summary"]["rpc_calls"] > 0
            assert trace["runs"][0]["write_claim"] is None
            assert len(odoo_records["purchase.order"]) == 1
            assert len(odoo_records["stock.picking"]) == 1

            mcp("test_case_save", {
                "environment_id": "uat",
                "items": [{
                    "id": "SWITCH-001",
                    "expected_revision": 0,
                    "module": "general",
                    "steps": "Run using the selected Odoo account",
                    "assertions": [
                        {"id": "rpc_uid", "expected": 11},
                        {"id": "browser_page", "expected": True},
                    ],
                }],
            })
            selected_script = mcp("test_repository_script_save", {
                "repository_id": repo["id"],
                "data": {
                    "path": "tests/test_selected_user.py",
                    "expected_revision": 0,
                    "content": (
                        "import pytest\n\n"
                        "@pytest.mark.case('SWITCH-001')\n"
                        "def test_selected_user(odoo_rpc, odoo_page, e2e_context, record_assertion):\n"
                        "    uid, _ = odoo_rpc()\n"
                        "    assert uid == 11\n"
                        "    record_assertion('rpc_uid', uid)\n"
                        "    page = odoo_page()\n"
                        "    page.goto(f'{e2e_context.base_url}/web')\n"
                        "    record_assertion('browser_page', page.locator('#odoo-shell').inner_text() == 'Odoo Generic Web Client')\n"
                    ),
                    "cases": [{"case_id": "SWITCH-001", "revision": 1}],
                },
            })
            selected_batch = batches.start("ai-author", [Target(
                environment_id="uat", script_id=selected_script["script_id"], revision="r1",
                odoo_user_uid=11, odoo_user_login="buyer-user",
            )], "selected-user-e2e")
            selected_run_id = selected_batch["runs"][0]["id"]
            assert run_cycle(store, once=True, runner_id="center-selected-user")
            selected_report = mcp("test_report_get", {"run_id": selected_run_id})
            assert selected_report["result"]["result"] == "passed", selected_report["result"]
            assert {item["id"]: item["actual"] for item in selected_report["result"]["cases"][0]["assertions"]} == {
                "rpc_uid": 11, "browser_page": True,
            }
            assert session_events["switch_events"] == [11, 11]
            destroyed = session_events["destroy_events"]
            assert len(destroyed) >= 2 and all(item["uid"] == 11 for item in destroyed[-2:])
            assert not any(item["uid"] == 11 for item in session_events["sessions"].values())

            # 4. Verify JUnit failure -> business_failure and missing/skipped case -> unverified
            failing_and_missing = textwrap.dedent("""
                import pytest

                @pytest.mark.case("PURCHASE-001")
                def test_purchase_fails(record_assertion):
                    record_assertion("state", "draft")
            """).lstrip()
            rev2 = mcp("test_repository_script_save", {
                "repository_id": repo["id"],
                "data": {
                    "path": "tests/test_erp_e2e.py",
                    "expected_revision": 1,
                    "content": failing_and_missing,
                },
            })
            assert rev2["revision"] == 2
            fail_start = mcp("test_run_start", {
                "environment_id": "uat",
                "script_id": script["script_id"],
                "script_revision": "r2",
                "request_id": "e2e-fail-1",
            })
            assert run_cycle(store, once=True, runner_id="center-e2e")
            fail_report = mcp("test_report_get", {"run_id": fail_start["run_id"]})
            assert fail_report["result"]["result"] == "business_failure"
            case_outcomes = {c["id"]: c["result"] for c in fail_report["result"]["cases"]}
            assert case_outcomes == {
                "PURCHASE-001": "business_failure",
                "STOCK-001": "unverified",
            }
            failed_case = next(c for c in fail_report["result"]["cases"] if c["id"] == "PURCHASE-001")
            assert failed_case["assertions"][0]["actual"] == "draft"

            # 5. Verify crashed E2E runner holding WriteSlot transitions to reconciling and reconciles via CLI
            crash_start = mcp("test_run_start", {
                "environment_id": "uat",
                "script_id": script["script_id"],
                "script_revision": "r1",
                "request_id": "e2e-crash-1",
            })
            crashed_claim = batches.claim_odoo_e2e_pytest("crashed-worker")
            assert crashed_claim.run_id == crash_start["run_id"]
            with Session(store.engine) as db, db.begin():
                db.execute(update(Run).where(Run.id == crashed_claim.run_id).values(lease_until=0))
                db.execute(update(WriteSlot).where(WriteSlot.run_id == crashed_claim.run_id).values(expires_at=0))

            assert batches.expire_write_claims() == 1
            assert batches.get_run("ai-author", crashed_claim.run_id)["status"] == "reconciling"
            # Alias run on same physical DB remains blocked while uat is reconciling
            blocked = mcp("test_run_start", {
                "environment_id": "uat-alias",
                "script_id": alias_script["script_id"],
                "script_revision": "r1",
                "request_id": "e2e-blocked-1",
            })
            assert batches.claim_odoo_e2e_pytest("healthy-worker") is None

            batches.complete_reconciliation(
                crashed_claim.run_id,
                crashed_claim.lease,
                Completion(
                    outcome="completed",
                    cleanup_ok=True,
                    evidence=(
                        Evidence(case_id="PURCHASE-001", assertion_id="state", actual="purchase",
                                 source="verified_pytest", reference="reconciled"),
                        Evidence(case_id="STOCK-001", assertion_id="state", actual="done",
                                 source="verified_pytest", reference="reconciled"),
                    ),
                ),
            )
            assert run_cycle(store, once=True, runner_id="healthy-worker")
            assert mcp("test_report_get", {"run_id": blocked["run_id"]})["result"]["result"] == "passed"

            unregistered = mcp("test_run_start", {
                "environment_id": "uat",
                "script_id": script["script_id"],
                "script_revision": "r1",
                "request_id": "e2e-no-write-database-1",
            })
            with Session(store.engine) as db, db.begin():
                db.execute(delete(EnvironmentDatabase).where(EnvironmentDatabase.environment_id == "uat"))
            assert run_cycle(store, once=True, runner_id="unregistered-db-worker")
            unregistered_report = mcp("test_report_get", {"run_id": unregistered["run_id"]})
            assert unregistered_report["result"]["result"] == "not_executed"
            unregistered_events = mcp("test_run_events_get", {"run_id": unregistered["run_id"]})["events"]
            assert any(
                event["kind"] == "runner_claim_rejected"
                and event["details"].get("reason") == "physical_database_not_registered"
                for event in unregistered_events
            )


def test_e2e_output_redacts_environment_and_role_credentials(monkeypatch):
    monkeypatch.setenv("READER_PW", "reader-secret")
    monkeypatch.setenv("BUYER_PW", "buyer-secret")

    redacted = _redact_secrets(
        b"reader-secret buyer-secret safe",
        {"READER_PW", "BUYER_PW"},
    )

    assert redacted == b"************* ************ safe"


def test_e2e_subprocess_does_not_inherit_host_pythonpath_or_pytest_plugin_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DYBOT_ENCRYPTION_KEY", "test-encryption-key")
    monkeypatch.setenv("PYTHONPATH", "C:/runner/private-modules")
    monkeypatch.setenv("PYTEST_PLUGINS", "host_plugin")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p host_plugin")
    monkeypatch.setenv("ODOO_PASSWORD", "environment-secret")
    monkeypatch.setenv("DYBOT_E2E_ENV_PASSWORD", "host-password")
    monkeypatch.setenv("UNRELATED_SECRET", "unrelated-secret")
    monkeypatch.setenv("DB_HOST", "private-database")
    environment = type("Environment", (), {
        "password_ref": "",
        "password_ciphertext": encrypt_environment_password("environment-secret"),
    })()
    role = {"buyer": {"password_ref": "BUYER_PW"}}
    monkeypatch.setenv("BUYER_PW", "buyer-secret")

    child = _sanitized_env(environment, role, tmp_path / "config.json")

    assert child["PYTHONPATH"] == str(Path(__file__).resolve().parents[1])
    assert child["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert "PYTEST_PLUGINS" not in child
    assert "PYTEST_ADDOPTS" not in child
    assert "ODOO_PASSWORD" not in child
    assert child["DYBOT_E2E_ENV_PASSWORD"] == "environment-secret"
    assert "UNRELATED_SECRET" not in child
    assert "DB_HOST" not in child
    assert child["BUYER_PW"] == "buyer-secret"

    environment.password_ciphertext = None
    environment.password_ref = "ODOO_PASSWORD"
    child = _sanitized_env(environment, {}, tmp_path / "config.json")
    assert "DYBOT_E2E_ENV_PASSWORD" not in child
    assert "ODOO_PASSWORD" not in child


def test_e2e_subprocess_passes_only_explicit_isolated_environment_allowlist(tmp_path, monkeypatch):
    """受管 E2E 子进程仅继承显式配置的隔离环境标识。"""
    monkeypatch.setenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS", "staging-a,staging-b")
    environment = type("Environment", (), {"password_ref": "", "password_ciphertext": None})()

    child = _sanitized_env(environment, {}, tmp_path / "config.json")

    assert child["DYBOT_E2E_ISOLATED_ENVIRONMENTS"] == "staging-a,staging-b"

    monkeypatch.delenv("DYBOT_E2E_ISOLATED_ENVIRONMENTS")
    child = _sanitized_env(environment, {}, tmp_path / "config.json")
    assert "DYBOT_E2E_ISOLATED_ENVIRONMENTS" not in child


def test_e2e_output_redacts_credentials_crossing_log_limit(monkeypatch):
    secret = "reader-secret-at-log-boundary"
    monkeypatch.setenv("READER_PW", secret)
    output = b"x" * (MAX_PYTEST_LOG_BYTES - 4) + secret.encode() + b" trailing output"
    captured = output[:MAX_PYTEST_LOG_BYTES + _secret_overlap({"READER_PW"})]

    redacted = _redact_secrets(captured, {"READER_PW"})[:MAX_PYTEST_LOG_BYTES]

    assert secret.encode() not in redacted
    assert redacted.endswith(b"*" * 4)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group termination")
def test_e2e_termination_stops_child_processes(tmp_path):
    marker = tmp_path / "child-survived"
    child_code = f"import time; time.sleep(0.5); open({str(marker)!r}, 'w').write('alive')"
    parent_code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        "print('ready', flush=True); time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", parent_code],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert process.stdout.readline().strip() == "ready"

    _terminate_process_tree(process)
    time.sleep(0.8)

    assert not marker.exists()


def test_e2e_completion_rejects_unbound_passing_tests():
    case = CasePlan(id="CASE-001", revision=1, assertions=(AssertionPlan(id="passed", expected=True),))
    junit = b'<testsuite><testcase classname="test_e2e" name="test_unrelated" /></testsuite>'

    completion, _ = e2e_completion(
        {"outcome": "passed"}, junit, (case,),
    )

    assert completion.outcome == "execution_error"
    assert completion.diagnostic == "Unbound pytest test: test_e2e::test_unrelated"


def test_e2e_completion_requires_and_accepts_explicit_case_binding():
    case = CasePlan(id="CASE-001", revision=1, assertions=(AssertionPlan(id="passed", expected=True),))
    junit = b'''<testsuite><testcase classname="test_e2e" name="test_case">
      <properties><property name="case_id" value="CASE-001" /></properties>
    </testcase></testsuite>'''

    completion, _ = e2e_completion(
        {"outcome": "passed"}, junit, (case,),
    )

    assert completion.outcome == "completed"
    assert completion.evidence == ()


def test_e2e_completion_uses_recorded_assertion_actual_values():
    case = CasePlan(id="CASE-001", revision=1, assertions=(
        AssertionPlan(id="state", expected="purchase"),
        AssertionPlan(id="amount", expected=200),
    ))
    junit = b'''<testsuite><testcase classname="test_e2e" name="test_case">
      <properties>
        <property name="case_id" value="CASE-001" />
        <property name="testbot_assertion:state" value="&quot;draft&quot;" />
      </properties>
    </testcase></testsuite>'''

    completion, _ = e2e_completion(
        {"outcome": "passed"}, junit, (case,),
    )

    assert [(item.assertion_id, item.actual) for item in completion.evidence] == [("state", "draft")]
