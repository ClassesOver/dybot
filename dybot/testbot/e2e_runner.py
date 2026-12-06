"""Execute generic Odoo E2E pytest + Playwright scripts and map JUnit XML results to frozen cases."""

import json
import os
import signal
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from dybot.testbot.batches import MAX_RPC_EVENTS, Completion
from dybot.testbot.pytest_runner import (
    MAX_PYTEST_LOG_BYTES,
    MAX_PYTEST_REPORT_BYTES,
    MAX_PYTEST_TESTS,
    PytestCancelled,
    parse_junit_root,
    wait_for_pytest,
)
from dybot.testbot.reports import CasePlan, Evidence
from dybot.runtime.store import decrypt_environment_password

E2E_PYTEST_TIMEOUT = 180
REPO_ROOT = str(Path(__file__).resolve().parents[2])

SAFE_ENV_KEYS = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE",
    "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES",
    "PLAYWRIGHT_BROWSERS_PATH", "DYBOT_E2E_BROWSER_CHANNEL", "DYBOT_QUNIT_TEST_BROWSER_CHANNEL",
    "DYBOT_E2E_ISOLATED_ENVIRONMENTS",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "LANG", "LC_ALL",
)

PYTEST_INI = """[pytest]
junit_family = legacy
markers =
    case(case_id): Bind an E2E test to a standardized Testbot case ID
"""

CONFTEST_SOURCE = '''"""Managed Testbot E2E pytest plugin providing verified Odoo page and JSON-RPC fixtures."""

from contextlib import ExitStack
from dataclasses import dataclass
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from threading import Lock

import pytest

from dybot.runtime.runner import CheckError, odoo_base_url, odoo_rpc as open_odoo_rpc
from dybot.testbot.browser import verified_odoo_page, verified_odoo_session


def _load_runtime():
    raw_path = os.environ.pop("DYBOT_E2E_CONFIG", "")
    if not raw_path:
        raise RuntimeError("Missing DYBOT_E2E_CONFIG for Testbot E2E execution")
    config_path = Path(raw_path)
    data = json.loads(config_path.read_text(encoding="utf-8"))
    try:
        config_path.unlink()
    except OSError:
        pass
    return data


_RUNTIME = _load_runtime()


@dataclass(frozen=True)
class E2EContext:
    environment_id: str
    base_url: str
    database: str
    reference: str
    default_role: str | None
    roles: tuple[str, ...]


@dataclass(frozen=True)
class E2ECase:
    id: str
    revision: int
    module: str
    role: str | None
    preconditions: str
    steps: str
    expected: str
    assertions: tuple[dict, ...]

    def __call__(self):
        raise TypeError("e2e_case is a fixture object, not a function. Read fields such as e2e_case.steps and e2e_case.expected without parentheses.")


def _append_rpc(record: dict):
    rpc_path = Path(_RUNTIME["rpc_log_path"])
    with rpc_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\\n")


def _env_object():
    env = _RUNTIME["environment"]
    return SimpleNamespace(
        id=env["id"],
        url=env["url"],
        database=env["database"],
        login=env["login"],
        password_ref=env["password_ref"],
    )


def _trace_pair():
    trace = _RUNTIME.get("trace")
    return tuple(trace) if isinstance(trace, list) and len(trace) == 2 else None


def _node_default_role(node) -> str | None:
    """按测试项绑定的标准用例解析岗位，必要时使用本次运行的唯一默认岗位。"""
    case_roles = _RUNTIME.get("case_roles") or {}
    case_ids = [
        str(marker.args[0])
        for marker in node.iter_markers(name="case")
        if marker.args and str(marker.args[0]).strip()
    ]
    mapped_roles = {case_roles[case_id] for case_id in case_ids if case_roles.get(case_id)}
    if len(mapped_roles) == 1:
        return next(iter(mapped_roles))
    return _RUNTIME.get("default_role")


def _resolve_role(node, requested: str | None, *, require_company: bool):
    role_name = requested if requested is not None else _node_default_role(node)
    roles = _RUNTIME.get("roles") or {}
    if role_name is not None:
        account = roles.get(role_name)
        if account is None:
            pytest.fail(f"Testbot role {role_name!r} is not registered in environment {_RUNTIME['environment']['id']!r}")
        return role_name, account["login"], account["password_ref"], account["company_id"]
    if require_company:
        pytest.fail("odoo_page requires a registered Testbot role (pass role=... or bind a case with a registered role)")
    env = _RUNTIME["environment"]
    return None, env["login"], env["password_ref"], None


def pytest_collection_modifyitems(items):
    for item in items:
        for marker in item.iter_markers(name="case"):
            for arg in marker.args:
                text = str(arg).strip()
                if text:
                    item.user_properties.append(("case_id", text))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed:
        item._dybot_call_failed = True


def _safe_artifact_filename(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in (".", "_", "-") else "_" for ch in str(name).strip())
    cleaned = cleaned.strip(".")[:80]
    reserved = {"pytest.log", "pytest.junit.xml", "pytest.receipt.json", "report.html", "report.junit.xml"}
    if not cleaned or cleaned in reserved:
        cleaned = f"artifact_{len(cleaned)}.bin"
    return cleaned


def _write_artifact_file(name: str, data: bytes | str) -> str | None:
    raw_dir = _RUNTIME.get("artifacts_dir")
    if not raw_dir:
        return None
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(p for p in target_dir.iterdir() if p.is_file())
    filename = _safe_artifact_filename(name)
    target = target_dir / filename
    if not target.exists() and len(existing) >= 4:
        return None
    payload = data.encode("utf-8", errors="replace") if isinstance(data, str) else bytes(data)
    if len(payload) > 512 * 1024:
        payload = payload[:512 * 1024]
    target.write_bytes(payload)
    return filename


@pytest.fixture
def capture_artifact():
    return _write_artifact_file


@pytest.fixture
def e2e_context(request) -> E2EContext:
    env = _RUNTIME["environment"]
    roles = tuple(sorted((_RUNTIME.get("roles") or {}).keys()))
    return E2EContext(
        environment_id=env["id"],
        base_url=odoo_base_url(env["url"]),
        database=env["database"],
        reference=_RUNTIME["reference"],
        default_role=_node_default_role(request.node),
        roles=roles,
    )


@pytest.fixture
def run_reference() -> str:
    return _RUNTIME["reference"]


@pytest.fixture
def e2e_case(request) -> E2ECase:
    markers = list(request.node.iter_markers(name="case"))
    if len(markers) != 1 or len(markers[0].args) != 1:
        pytest.fail("e2e_case requires exactly one @pytest.mark.case(case_id) marker")
    case_id = str(markers[0].args[0])
    case = (_RUNTIME.get("case_data") or {}).get(case_id)
    if case is None:
        pytest.fail(f"Frozen case {case_id!r} is unavailable in this E2E revision")
    role = case.get("role")
    return E2ECase(
        id=case_id,
        revision=int(case["revision"]),
        module=str(case["module"]),
        role=str(role) if role not in (None, "") else None,
        preconditions=str(case.get("preconditions", "")),
        steps=str(case["steps"]),
        expected=str(case.get("expected", "")),
        assertions=tuple(case.get("assertions", ())),
    )


@pytest.fixture
def feature_gate(request):
    checked = {}

    def require(capability_id, probe, reason):
        if (
            not isinstance(capability_id, str)
            or not capability_id.strip()
            or capability_id != capability_id.strip()
        ):
            pytest.fail("feature_gate capability_id must be a trimmed, non-empty string")
        if not callable(probe):
            pytest.fail("feature_gate probe must be callable")
        if not isinstance(reason, str) or not reason.strip():
            pytest.fail("feature_gate reason must be a non-empty string")
        if capability_id not in checked:
            connect = request.getfixturevalue("odoo_rpc")
            _, execute = connect()
            available = probe(execute)
            if type(available) is not bool:
                pytest.fail(f"feature_gate probe for {capability_id!r} must return bool")
            checked[capability_id] = available
        if not checked[capability_id]:
            pytest.skip(f"{capability_id}: {reason}")

    return SimpleNamespace(require=require)


@pytest.fixture
def voucher_interface(request):
    checked = {}

    def is_new(role=None):
        if role not in checked:
            uid, execute = request.getfixturevalue("odoo_rpc")(role)
            users = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
            company = users[0].get("company_id") if len(users) == 1 and users[0].get("id") == uid else None
            if not isinstance(company, (list, tuple)) or not company or not isinstance(company[0], int):
                pytest.fail("Unable to resolve the current user's company for voucher interface selection")
            companies = execute("res.company", "read", [[company[0]]], {"fields": ["is_new_acc"]})
            if len(companies) != 1 or companies[0].get("id") != company[0]:
                pytest.fail("Unable to read res.company.is_new_acc for the current user's company")
            value = companies[0].get("is_new_acc")
            if type(value) is not bool:
                pytest.fail("res.company.is_new_acc must return bool")
            checked[role] = value
        return checked[role]

    def require(expected_new, role=None):
        if type(expected_new) is not bool:
            pytest.fail("voucher_interface.require expected_new must be bool")
        actual_new = is_new(role)
        if actual_new != expected_new:
            expected = "new" if expected_new else "old"
            actual = "new" if actual_new else "old"
            pytest.skip(f"voucher interface is {actual}, case requires {expected}")

    return SimpleNamespace(is_new=is_new, require=require)


@pytest.fixture
def record_assertion(request):
    markers = list(request.node.iter_markers(name="case"))
    if len(markers) != 1 or len(markers[0].args) != 1:
        pytest.fail("record_assertion requires exactly one @pytest.mark.case(case_id) marker")
    case_id = str(markers[0].args[0])
    case = (_RUNTIME.get("case_data") or {}).get(case_id)
    if case is None:
        pytest.fail(f"Frozen case {case_id!r} is unavailable in this E2E revision")
    assertion_ids = {item["id"] for item in case.get("assertions", ())}

    def record(assertion_id: str, actual):
        if assertion_id not in assertion_ids:
            pytest.fail(f"Unknown assertion {assertion_id!r} for case {case_id!r}")
        property_name = "testbot_assertion:" + assertion_id
        if any(name == property_name for name, _ in request.node.user_properties):
            pytest.fail(f"Assertion {assertion_id!r} was recorded more than once")
        try:
            value = json.dumps(actual, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            pytest.fail(f"Assertion {assertion_id!r} actual value must be JSON serializable")
        request.node.user_properties.append((property_name, value))

    return record


def _ssl_cert_spki_args() -> list[str]:
    cert_file = os.getenv("SSL_CERT_FILE")
    if not cert_file or not Path(cert_file).is_file():
        return []
    try:
        import base64
        import hashlib
        from cryptography import x509
        from cryptography.hazmat.primitives import serialization

        certs = x509.load_pem_x509_certificates(Path(cert_file).read_bytes())
        pins = [
            base64.b64encode(hashlib.sha256(
                cert.public_key().public_bytes(
                    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
                )
            ).digest()).decode("ascii")
            for cert in certs
        ]
        return [f"--ignore-certificate-errors-spki-list={','.join(pins)}"] if pins else []
    except Exception:
        return []


@pytest.fixture(scope="session")
def _playwright_browser():
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    channel = os.getenv("DYBOT_E2E_BROWSER_CHANNEL") or os.getenv("DYBOT_QUNIT_TEST_BROWSER_CHANNEL") or None
    browser_args = _ssl_cert_spki_args()
    with sync_playwright() as playwright:
        if channel:
            browser = playwright.chromium.launch(headless=True, channel=channel, args=browser_args)
        else:
            try:
                browser = playwright.chromium.launch(headless=True, args=browser_args)
            except PlaywrightError:
                browser = playwright.chromium.launch(headless=True, channel="chrome", args=browser_args)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def odoo_rpc(request):
    env = _env_object()
    trace = _trace_pair()
    with ExitStack() as stack:
        stack_lock = Lock()
        def _enter_locked(manager):
            value = manager.__enter__()
            try:
                with stack_lock:
                    stack.callback(manager.__exit__, None, None, None)
            except BaseException:
                manager.__exit__(*sys.exc_info())
                raise
            return value

        def connect(role: str | None = None, *, retry: bool = True):
            if role is not None:
                role_name, login, password_ref, company_id = _resolve_role(request.node, role, require_company=False)
                password = os.environ.get(password_ref)
                if not password:
                    raise CheckError("missing_role_credentials")
                # 网络认证在锁外并发执行；锁仅保护共享 ExitStack 的清理回调登记。
                uid, execute = _enter_locked(
                    open_odoo_rpc(env, login=login, password=password, retry=retry,
                                  observe=_append_rpc, trace=trace)
                )
                if company_id is not None:
                    users = execute("res.users", "read", [[uid]], {"fields": ["company_id"]})
                    company = users[0].get("company_id") if len(users) == 1 and users[0].get("id") == uid else None
                    if not isinstance(company, (list, tuple)) or not company or company[0] != company_id:
                        raise CheckError("role_rpc_company_mismatch")
                return uid, execute
            selected = _RUNTIME.get("selected_odoo_user")
            if selected is None:
                password = os.environ.get(env.password_ref)
                return _enter_locked(open_odoo_rpc(
                    env, login=env.login, password=password,
                    retry=retry, observe=_append_rpc, trace=trace,
                ))
            browser = request.getfixturevalue("_playwright_browser")
            context = browser.new_context()
            with stack_lock:
                stack.callback(context.close)
            return _enter_locked(verified_odoo_session(
                context, env, selected_odoo_user=selected,
                observe=_append_rpc, trace=trace,
            ))

        yield connect


@pytest.fixture
def odoo_page(request):
    env = _env_object()
    trace = _trace_pair()
    pages = []
    with ExitStack() as stack:
        def open_page(role: str | None = None):
            browser = request.getfixturevalue("_playwright_browser")
            selected = _RUNTIME.get("selected_odoo_user")
            if role is None:
                login, password, company_id = None, None, None
            else:
                _, login, password_ref, company_id = _resolve_role(request.node, role, require_company=False)
                password = os.environ.get(password_ref)
                selected = None
            page = stack.enter_context(
                verified_odoo_page(
                    browser, env, role_login=login, password=password,
                    company_id=company_id, selected_odoo_user=selected,
                    observe=_append_rpc, trace=trace,
                )
            )
            pages.append(page)
            return page

        try:
            yield open_page
        finally:
            if getattr(request.node, "_dybot_call_failed", False) and pages:
                raw_dir = _RUNTIME.get("artifacts_dir")
                if raw_dir:
                    target_dir = Path(raw_dir)
                    target_dir.mkdir(parents=True, exist_ok=True)
                    base = _safe_artifact_filename(f"failure_{request.node.name}")[:60]
                    for idx, page in enumerate(pages[:2], 1):
                        suffix = "" if idx == 1 else f"_{idx}"
                        shot_name = _safe_artifact_filename(f"{base}{suffix}.png")
                        try:
                            if not page.is_closed():
                                data = page.screenshot(full_page=False, timeout=5000)
                                if data and len(data) <= 512 * 1024:
                                    _write_artifact_file(shot_name, data)
                        except Exception:
                            pass
'''


FORBIDDEN_ROLE_PASSWORD_REF_PREFIXES = (
    "DYBOT_", "DY_", "PYTHON", "PYTEST_", "LD_", "DYLD_",
    "NODE_", "PLAYWRIGHT_", "UV_", "PIP_", "SSL_", "REQUESTS_", "CURL_",
    "AWS_", "GITHUB_",
)
FORBIDDEN_ROLE_PASSWORD_REFS = frozenset({
    *(key.upper() for key in SAFE_ENV_KEYS),
    "PYTHONPATH", "DATABASE_URL", "SECRET_KEY",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})


def is_allowed_role_password_ref(ref: str | None) -> bool:
    if not isinstance(ref, str) or not ref:
        return False
    upper = ref.upper()
    if upper in FORBIDDEN_ROLE_PASSWORD_REFS:
        return False
    if upper.startswith(FORBIDDEN_ROLE_PASSWORD_REF_PREFIXES):
        return False
    return True


def _sanitized_env(
    environment,
    roles: dict[str, dict],
    config_path: Path,
    extra_secrets: dict[str, str] | None = None,
) -> dict[str, str]:
    child = {key: value for key in SAFE_ENV_KEYS if (value := os.environ.get(key)) is not None}
    if "SSL_CERT_FILE" in child and "NODE_EXTRA_CA_CERTS" not in child:
        child["NODE_EXTRA_CA_CERTS"] = child["SSL_CERT_FILE"]
    secret_refs = {
        item["password_ref"] for item in roles.values() if item.get("password_ref")
    } - {"DYBOT_E2E_ENV_PASSWORD", "DYBOT_E2E_ROLE_PASSWORD"}
    for ref in secret_refs:
        if is_allowed_role_password_ref(ref) and (secret := os.environ.get(ref)) is not None:
            child[ref] = secret
    if extra_secrets:
        child.update(extra_secrets)
    if getattr(environment, "password_ciphertext", None):
        child["DYBOT_E2E_ENV_PASSWORD"] = decrypt_environment_password(environment.password_ciphertext)
    child["PYTHONPATH"] = REPO_ROOT
    child["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    child["PYTHONDONTWRITEBYTECODE"] = "1"
    child["PYTHONUTF8"] = "1"
    child["DYBOT_E2E_CONFIG"] = str(config_path)
    return child


def _redact_secrets(content: bytes, secret_values, *, resolve_env: bool = True) -> bytes:
    encoded_secrets = []
    for value in secret_values:
        secret = os.environ.get(value, value) if resolve_env else value
        if secret:
            encoded_secrets.append(secret.encode("utf-8"))
    for encoded in sorted(set(encoded_secrets), key=len, reverse=True):
        content = content.replace(encoded, b"*" * len(encoded))
    return content


def _secret_overlap(secret_values, *, resolve_env: bool = True) -> int:
    return max((
        len(secret.encode("utf-8"))
        for value in secret_values
        if (secret := (os.environ.get(value, value) if resolve_env else value))
    ), default=0)


def _terminate_process_tree(process: subprocess.Popen):
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def e2e_receipt(exit_code: int | None, digest: str, *, cancelled: bool = False,
                started: bool = True) -> dict[str, object]:
    outcome = "cancelled" if cancelled else {
        None: "timed_out", 0: "passed", 1: "test_failure", 2: "interrupted", 3: "execution_error",
        4: "usage_error", 5: "no_tests",
    }.get(exit_code, "execution_error")
    return {
        "outcome": outcome,
        "exit_code": exit_code,
        "sha256": digest,
        "runner": "odoo-e2e-pytest",
        "started": started,
    }


def execute_odoo_e2e_pytest(
    package: bytes,
    expected_digest: str,
    environment,
    *,
    roles: dict[str, dict] | None = None,
    case_roles: dict[str, str] | None = None,
    case_data: dict[str, dict] | None = None,
    reference: str,
    trace: tuple[str, str] | None = None,
    timeout: int = E2E_PYTEST_TIMEOUT,
    log: bytearray | None = None,
    log_lock=None,
    junit: bytearray | None = None,
    rpc_calls: list[dict] | None = None,
    extra_artifacts: dict[str, bytes] | None = None,
    selected_odoo_user: dict | None = None,
    should_stop=None,
) -> dict[str, object]:
    digest = sha256(package).hexdigest()
    if digest != expected_digest:
        raise ValueError("Package SHA-256 does not match the frozen script revision")
    raw_role_map = dict(roles or {})
    role_map: dict[str, dict] = {}
    decrypted_role_env: dict[str, str] = {}
    for idx, (r_name, r_info) in enumerate(sorted(raw_role_map.items())):
        cipher = r_info.get("password_ciphertext")
        if cipher:
            ephemeral_ref = f"DYBOT_E2E_ROLE_PW_{idx}"
            decrypted_role_env[ephemeral_ref] = decrypt_environment_password(cipher)
            role_map[r_name] = {
                "login": r_info["login"],
                "password_ref": ephemeral_ref,
                "company_id": r_info.get("company_id"),
            }
        else:
            role_map[r_name] = {
                "login": r_info["login"],
                "password_ref": r_info["password_ref"],
                "company_id": r_info.get("company_id"),
            }
    secret_refs = {
        item["password_ref"] for item in role_map.values() if item.get("password_ref")
    } - {"DYBOT_E2E_ENV_PASSWORD", "DYBOT_E2E_ROLE_PASSWORD"}
    secret_values = [
        os.environ[ref] for ref in secret_refs
        if is_allowed_role_password_ref(ref) and os.environ.get(ref)
    ]
    secret_values.extend(decrypted_role_env.values())
    if getattr(environment, "password_ciphertext", None):
        secret_values.append(decrypt_environment_password(environment.password_ciphertext))
    case_role_map = dict(case_roles or {})
    distinct_roles = {role for role in case_role_map.values() if role}
    default_role = next(iter(distinct_roles)) if len(distinct_roles) == 1 else None

    with TemporaryDirectory(prefix="dybot-e2e-") as temp_root:
        root = Path(temp_root).resolve()
        work_dir = root / "work"
        meta_dir = root / "meta"
        work_dir.mkdir()
        meta_dir.mkdir()

        ini_path = work_dir / "pytest.ini"
        conftest_path = work_dir / "conftest.py"
        script_path = work_dir / "test_e2e.py"
        junit_path = meta_dir / "junit.xml"
        rpc_log_path = meta_dir / "rpc.jsonl"
        config_path = meta_dir / "config.json"
        artifacts_dir = meta_dir / "artifacts"
        artifacts_dir.mkdir()

        ini_path.write_text(PYTEST_INI, encoding="utf-8")
        conftest_path.write_text(CONFTEST_SOURCE, encoding="utf-8")
        script_path.write_bytes(package)
        rpc_log_path.touch()

        runtime_payload = {
            "environment": {
                "id": environment.id,
                "url": environment.url,
                "database": environment.database,
                "login": environment.login,
                "password_ref": "DYBOT_E2E_ENV_PASSWORD",
            },
            "roles": role_map,
            "case_roles": case_role_map,
            "case_data": dict(case_data or {}),
            "default_role": default_role,
            "selected_odoo_user": selected_odoo_user,
            "reference": reference,
            "trace": list(trace) if trace else None,
            "rpc_log_path": str(rpc_log_path),
            "artifacts_dir": str(artifacts_dir),
        }
        config_path.write_text(json.dumps(runtime_payload, ensure_ascii=False), encoding="utf-8")

        command = [
            sys.executable, "-m", "pytest",
            "-c", str(ini_path),
            "--rootdir", str(work_dir),
            "-p", "no:cacheprovider",
            f"--junitxml={junit_path}",
            str(script_path),
        ]
        child_env = _sanitized_env(environment, role_map, config_path, extra_secrets=decrypted_role_env)
        cancelled = False
        exit_code = None

        if should_stop is not None and should_stop():
            return e2e_receipt(None, digest, cancelled=True, started=False)

        with subprocess.Popen(
            command, cwd=str(work_dir), env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
        ) as process:
            def _append_log(data: bytes, capture_limit: int):
                if log_lock is not None:
                    with log_lock:
                        remaining = max(0, capture_limit - len(log))
                        if remaining:
                            log.extend(data[:remaining])
                else:
                    remaining = max(0, capture_limit - len(log))
                    if remaining:
                        log.extend(data[:remaining])

            def capture():
                overlap = _secret_overlap(secret_values, resolve_env=False)
                capture_limit = MAX_PYTEST_LOG_BYTES + overlap
                pending = bytearray()
                for block in iter(lambda: process.stdout.read(8192), b""):
                    if log is None:
                        continue
                    pending.extend(block)
                    if overlap and len(pending) > overlap:
                        flush_len = len(pending) - overlap
                        redacted = _redact_secrets(bytes(pending), secret_values, resolve_env=False)
                        _append_log(redacted[:flush_len], capture_limit)
                        pending[:] = redacted[flush_len:]
                    elif not overlap:
                        _append_log(bytes(pending), capture_limit)
                        pending.clear()
                if log is not None and pending:
                    redacted = _redact_secrets(bytes(pending), secret_values, resolve_env=False)
                    _append_log(redacted, capture_limit)

            reader = Thread(target=capture)
            reader.start()
            try:
                exit_code = wait_for_pytest(process, timeout, should_stop)
            except PytestCancelled:
                cancelled = True
                _terminate_process_tree(process)
            except subprocess.TimeoutExpired:
                exit_code = None
                _terminate_process_tree(process)
            except Exception:
                _terminate_process_tree(process)
                raise
            finally:
                reader.join(timeout=5)

        if rpc_calls is not None and rpc_log_path.exists() and not rpc_log_path.is_symlink():
            max_rpc_line_bytes = 65536
            with rpc_log_path.open("r", encoding="utf-8", errors="replace") as handle:
                count = 0
                while count < MAX_RPC_EVENTS:
                    line = handle.readline(max_rpc_line_bytes + 1)
                    if not line:
                        break
                    if len(line) > max_rpc_line_bytes:
                        while line and not line.endswith("\n"):
                            line = handle.readline(max_rpc_line_bytes + 1)
                        count += 1
                        continue
                    count += 1
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        rpc_calls.append(parsed)

        if log is not None:
            if log_lock is not None:
                with log_lock:
                    redacted_log = _redact_secrets(bytes(log), secret_values, resolve_env=False)
                    log.clear()
                    log.extend(redacted_log[:MAX_PYTEST_LOG_BYTES])
            else:
                redacted_log = _redact_secrets(bytes(log), secret_values, resolve_env=False)
                log.clear()
                log.extend(redacted_log[:MAX_PYTEST_LOG_BYTES])

        if not cancelled and junit is not None and junit_path.exists() and not junit_path.is_symlink():
            with junit_path.open("rb") as output:
                junit.extend(_redact_secrets(
                    output.read(MAX_PYTEST_REPORT_BYTES + _secret_overlap(secret_values, resolve_env=False) + 1),
                    secret_values, resolve_env=False,
                )[:MAX_PYTEST_REPORT_BYTES + 1])

        if extra_artifacts is not None and artifacts_dir.exists() and not artifacts_dir.is_symlink():
            reserved = {"pytest.log", "pytest.junit.xml", "pytest.receipt.json", "report.html", "report.junit.xml"}
            artifact_overlap = _secret_overlap(secret_values, resolve_env=False)
            for path in sorted(artifacts_dir.iterdir()):
                if len(extra_artifacts) >= 4:
                    break
                if path.is_symlink() or not path.is_file() or path.name in reserved or len(path.name) > 80:
                    continue
                should_redact = path.suffix.lower() not in (
                    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico",
                )
                read_limit = 512 * 1024 + (artifact_overlap if should_redact else 0)
                with path.open("rb") as handle:
                    content = handle.read(read_limit)
                if should_redact:
                    content = _redact_secrets(content, secret_values, resolve_env=False)
                extra_artifacts[path.name] = content[:512 * 1024]

        return e2e_receipt(exit_code, digest, cancelled=cancelled, started=True)


def read_e2e_junit(junit: bytes | bytearray) -> list[dict[str, object]]:
    root = parse_junit_root(junit)
    tests: list[dict[str, object]] = []
    for node in root.iter("testcase"):
        if len(tests) >= MAX_PYTEST_TESTS or not node.get("name"):
            raise ValueError("Invalid or oversized pytest test collection")
        raw_name = node.get("name") or ""
        name = "::".join(filter(None, (node.get("classname"), raw_name)))[:500]
        case_ids = []
        assertions = {}
        for prop in node.findall("./properties/property"):
            if prop.get("name") == "case_id":
                value = (prop.get("value") or "").strip()
                if value and value not in case_ids:
                    case_ids.append(value)
            elif (prop.get("name") or "").startswith("testbot_assertion:"):
                assertion_id = prop.get("name", "")[len("testbot_assertion:"):]
                if not assertion_id or assertion_id in assertions:
                    raise ValueError("Duplicate or empty assertion evidence")
                try:
                    assertions[assertion_id] = json.loads(prop.get("value") or "null")
                except json.JSONDecodeError as exc:
                    raise ValueError("Invalid assertion evidence") from exc
        for status, tag in (("error", "error"), ("failed", "failure"), ("skipped", "skipped")):
            child = node.find(tag)
            if child is not None:
                detail = (child.get("message") or (child.text or "").strip())[:500]
                tests.append({
                    "name": name,
                    "func_name": raw_name,
                    "status": status,
                    "diagnostic": detail,
                    "case_ids": case_ids,
                    "assertions": assertions,
                })
                break
        else:
            tests.append({
                "name": name,
                "func_name": raw_name,
                "status": "passed",
                "diagnostic": "",
                "case_ids": case_ids,
                "assertions": assertions,
            })
    return tests


def e2e_completion(receipt: dict[str, object] | None, junit: bytes | bytearray,
                   cases: tuple[CasePlan, ...]) -> tuple[Completion, list[dict[str, str]] | None]:
    if receipt is None:
        return Completion(outcome="execution_error", diagnostic="e2e_runner_error"), None
    started = bool(receipt.get("started", True))
    if receipt["outcome"] == "cancelled":
        return Completion(outcome="cancelled", cleanup_ok=not started), None

    outcome = str(receipt["outcome"])
    parsed: list[dict[str, object]] | None = None
    if junit or outcome in ("passed", "test_failure"):
        try:
            parsed = read_e2e_junit(junit)
        except ValueError:
            if outcome in ("passed", "test_failure"):
                outcome = "pytest_report_invalid"

    public_tests = (
        [{"name": str(item["name"]), "status": str(item["status"]), "diagnostic": str(item["diagnostic"])}
         for item in parsed]
        if parsed is not None else None
    )

    if outcome == "timed_out":
        return Completion(outcome="timed_out", diagnostic="timed_out", cleanup_ok=False), public_tests
    if outcome in ("no_tests",) or (outcome == "passed" and not parsed):
        return Completion(outcome="zero_collection", diagnostic="no_tests", cleanup_ok=True), public_tests
    if outcome == "usage_error":
        return Completion(outcome="execution_error", diagnostic=outcome, cleanup_ok=True), public_tests
    if outcome not in ("passed", "test_failure") or parsed is None:
        return Completion(outcome="execution_error", diagnostic=outcome, cleanup_ok=False), public_tests

    all_statuses = {str(item["status"]) for item in parsed}
    if "error" in all_statuses:
        first_err = next((str(item["diagnostic"]) for item in parsed if item["status"] == "error" and item["diagnostic"]),
                         "pytest_error")
        return Completion(outcome="execution_error", diagnostic=first_err[:500], cleanup_ok=False), public_tests

    planned_ids = {case.id for case in cases}
    by_case: dict[str, list[dict[str, object]]] = {case.id: [] for case in cases}
    unmapped: list[dict[str, object]] = []

    for item in parsed:
        explicit = [cid for cid in item["case_ids"] if cid in planned_ids]
        unknown_explicit = [cid for cid in item["case_ids"] if cid not in planned_ids]
        if unknown_explicit:
            return (
                Completion(
                    outcome="execution_error",
                    diagnostic=f"Unknown case marker: {unknown_explicit[0]}"[:500],
                    cleanup_ok=True,
                ),
                public_tests,
            )
        if not explicit:
            unmapped.append(item)
            continue
        for cid in explicit:
            by_case[cid].append(item)

    if unmapped:
        name = str(unmapped[0]["name"])
        return Completion(
            outcome="execution_error", diagnostic=f"Unbound pytest test: {name}"[:500], cleanup_ok=True,
        ), public_tests

    evidence: list[Evidence] = []
    diagnostics: list[str] = []

    for case in cases:
        items = by_case[case.id]
        if not items:
            diagnostics.append(f"unmapped_case:{case.id}")
            continue
        statuses = {str(item["status"]) for item in items}
        if "skipped" in statuses:
            diagnostics.append(f"skipped:{case.id}")
        if "failed" in statuses:
            failed_item = next(item for item in items if item["status"] == "failed")
            if failed_item["diagnostic"]:
                diagnostics.append(str(failed_item["diagnostic"]))
        observed = {}
        for item in items:
            for assertion_id, actual in item["assertions"].items():
                if assertion_id not in {assertion.id for assertion in case.assertions}:
                    return Completion(
                        outcome="execution_error",
                        diagnostic=f"Unknown assertion marker: {assertion_id}"[:500],
                        cleanup_ok=True,
                    ), public_tests
                if assertion_id in observed:
                    return Completion(
                        outcome="execution_error",
                        diagnostic=f"Duplicate assertion evidence: {case.id}/{assertion_id}"[:500],
                        cleanup_ok=True,
                    ), public_tests
                observed[assertion_id] = (actual, str(item["name"]))
        for assertion in case.assertions:
            result = observed.get(assertion.id)
            if result is None and assertion.id == "e2e_passed" and assertion.expected is True and statuses == {"passed"}:
                result = (True, str(items[0]["name"]))
            if result is None and assertion.id == "e2e_passed" and assertion.expected is True and "failed" in statuses:
                result = (False, str(next(item["name"] for item in items if item["status"] == "failed")))
            if result is not None:
                actual, test_name = result
                evidence.append(Evidence(
                    case_id=case.id,
                    assertion_id=assertion.id,
                    actual=actual,
                    source="verified_pytest",
                    reference=f"pytest:{test_name}"[:500],
                ))

    summary_diag = "; ".join(dict.fromkeys(d for d in diagnostics if d))[:500]
    return Completion(
        outcome="completed",
        cleanup_ok=True,
        diagnostic=summary_diag,
        evidence=tuple(evidence),
    ), public_tests
