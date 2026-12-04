"""Run digest-pinned offline pytest checks in a Linux container."""

import json
import re
import subprocess
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from uuid import uuid4

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from dybot.testbot.batches import Completion
from dybot.testbot.reports import Evidence

MAX_PYTEST_REPORT_BYTES = 1024 * 1024
MAX_PYTEST_TESTS = 1000
MAX_PYTEST_LOG_BYTES = 128 * 1024
PYTEST_TIMEOUT = 60


def validate_pytest_image(image):
    if not re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[a-f0-9]{64}", image):
        raise ValueError("A digest-pinned pytest container image is required")


def pytest_container(name):
    return [
        "docker", "run", "--rm", "--name", name, "--pull=never", "--platform=linux/amd64",
        "--network=none", "--user=65534:65534", "--read-only", "--cap-drop=ALL",
        "--security-opt=no-new-privileges", "--memory=256m", "--memory-swap=256m",
        "--cpus=1", "--pids-limit=64", "--log-driver=none",
        "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777", "--workdir=/tmp",
    ]


class PytestCancelled(Exception):
    pass


def wait_for_pytest(process, timeout, should_stop):
    if should_stop is None:
        return process.wait(timeout=timeout)
    deadline = monotonic() + timeout
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        try:
            return process.wait(timeout=min(1, remaining))
        except subprocess.TimeoutExpired:
            if should_stop():
                raise PytestCancelled from None


def run_pytest_container(command, name, timeout, *, log=None, log_lock=None, should_stop=None):
    try:
        if log is None and should_stop is None:
            return subprocess.run(command, timeout=timeout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
            def capture():
                for block in iter(lambda: process.stdout.read(8192), b""):
                    if log is not None:
                        if log_lock is not None:
                            with log_lock:
                                log.extend(block[:max(0, MAX_PYTEST_LOG_BYTES - len(log))])
                        else:
                            log.extend(block[:max(0, MAX_PYTEST_LOG_BYTES - len(log))])
            reader = Thread(target=capture)
            reader.start()
            try:
                return wait_for_pytest(process, timeout, should_stop)
            except Exception:
                process.kill()
                raise
            finally:
                reader.join(timeout=5)
    except Exception as exc:
        cleanup = subprocess.run(
            ["docker", "rm", "-f", name], timeout=15,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        stderr_text = (cleanup.stderr or b"").decode("utf-8", errors="replace").lower()
        if cleanup.returncode != 0 and "no such container" not in stderr_text:
            raise ValueError(f"Could not confirm cleanup of stopped container {name}")
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        return None


def execute_offline_pytest(package, expected, image, *, timeout=120, log=None, log_lock=None, junit=None, should_stop=None):
    validate_pytest_image(image)
    digest = sha256(package).hexdigest()
    if digest != expected:
        raise ValueError("Package SHA-256 does not match the frozen script revision")

    name = "dybot-pytest-" + uuid4().hex
    with TemporaryDirectory(prefix="dybot-pytest-") as directory:
        source = Path(directory).resolve() / "test_package.py"
        if "," in str(source):
            raise ValueError("Docker bind source cannot contain a comma")
        source.write_bytes(package)
        source.chmod(0o644)
        command = pytest_container(name)
        if junit is not None:
            report = source.with_name("junit.xml")
            report.touch()
            report.chmod(0o666)
            command.extend([
                "--ulimit", f"fsize={MAX_PYTEST_REPORT_BYTES}:{MAX_PYTEST_REPORT_BYTES}",
                "--mount", f"type=bind,source={report},target=/output/junit.xml",
            ])
        command.extend([
            "--mount", f"type=bind,source={source},target=/package/test_package.py,readonly",
            "--env=PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "--env=PYTHONDONTWRITEBYTECODE=1",
            "--entrypoint=python", image,
            "-m", "pytest", "-c", "/dev/null", "-p", "no:cacheprovider",
        ])
        if junit is not None:
            command.append("--junitxml=/output/junit.xml")
        command.append("/package/test_package.py")
        try:
            if should_stop is not None and should_stop():
                raise PytestCancelled
            exit_code = run_pytest_container(command, name, timeout, log=log, log_lock=log_lock, should_stop=should_stop)
        except PytestCancelled:
            return name, pytest_receipt(None, digest, image, cancelled=True)
        if junit is not None:
            with report.open("rb") as output:
                junit.extend(output.read(MAX_PYTEST_REPORT_BYTES + 1))
    return name, pytest_receipt(exit_code, digest, image)


def pytest_receipt(exit_code, digest, image, *, cancelled=False):
    outcome = "cancelled" if cancelled else {
        None: "timed_out", 0: "passed", 1: "test_failure", 2: "interrupted", 3: "execution_error",
        4: "usage_error", 5: "no_tests",
    }.get(exit_code, "container_error")
    return {"outcome": outcome, "exit_code": exit_code, "sha256": digest, "image": image}


def parse_junit_root(junit):
    if not 0 < len(junit) <= MAX_PYTEST_REPORT_BYTES:
        raise ValueError("Missing or oversized pytest JUnit report")
    try:
        root = ElementTree.fromstring(bytes(junit), forbid_dtd=True)
    except (ElementTree.ParseError, DefusedXmlException) as exc:
        raise ValueError("Invalid pytest JUnit report") from exc
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("Invalid pytest JUnit root")
    return root


def read_pytest_results(junit):
    root = parse_junit_root(junit)
    tests = []
    for case in root.iter("testcase"):
        if len(tests) >= MAX_PYTEST_TESTS or not case.get("name"):
            raise ValueError("Invalid or oversized pytest test collection")
        name = "::".join(filter(None, (case.get("classname"), case.get("name"))))[:500]
        for status, tag in (("error", "error"), ("failed", "failure"), ("skipped", "skipped")):
            node = case.find(tag)
            if node is not None:
                tests.append({"name": name, "status": status, "diagnostic": (node.get("message") or "")[:500]})
                break
        else:
            tests.append({"name": name, "status": "passed", "diagnostic": ""})
    return tests


def pytest_completion(receipt, junit):
    if receipt is None:
        return Completion(outcome="execution_error", diagnostic="pytest_runner_error"), None
    if receipt["outcome"] == "cancelled":
        return Completion(outcome="cancelled", cleanup_ok=True), None
    outcome, tests = receipt["outcome"], None
    if junit or outcome in ("passed", "test_failure"):
        try:
            tests = read_pytest_results(junit)
        except ValueError:
            if outcome in ("passed", "test_failure"):
                outcome = "pytest_report_invalid"
    states = {test["status"] for test in tests or ()}
    if outcome == "passed" and not states:
        completion = Completion(outcome="zero_collection", diagnostic="no_tests", cleanup_ok=True)
    elif outcome == "passed" and "skipped" in states and states <= {"passed", "skipped"}:
        completion = Completion(outcome="completed", diagnostic="pytest_skipped", cleanup_ok=True)
    elif ((outcome == "passed" and states == {"passed"})
          or (outcome == "test_failure" and "failed" in states and "error" not in states)):
        completion = Completion(outcome="completed", cleanup_ok=True, evidence=(Evidence(
            case_id="pytest", assertion_id="suite_passed", actual=outcome == "passed",
            source="verified_pytest", reference=f'pytest:exit:{receipt["exit_code"]}',
        ),))
    else:
        completion = Completion(
            outcome={"timed_out": "timed_out", "no_tests": "zero_collection"}.get(outcome, "execution_error"),
            diagnostic=outcome, cleanup_ok=True,
        )
    return completion, tests


def run_offline_pytest(batches, run_id, package, image, *, timeout=120):
    expected = batches.offline_script_digest(run_id)
    name, receipt = execute_offline_pytest(package, expected, image, timeout=timeout)
    artifact = batches.artifacts.publish(
        run_id, f"pytest-offline-{name.removeprefix('dybot-pytest-')}.json", json.dumps(receipt).encode(),
    )
    return {**receipt, "artifact": artifact}
