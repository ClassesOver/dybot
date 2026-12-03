"""Run pytest for a frozen plugin candidate on a trusted container host."""

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from dybot.artifacts import MAX_ARTIFACT_BYTES
from dybot.testbot.pytest_runner import pytest_container, run_pytest_container, validate_pytest_image

BOOTSTRAP = """import os, sys
from zipfile import ZipFile
with ZipFile('/input/candidate.zip') as archive:
    archive.extractall('/tmp/candidate')
os.chdir('/tmp/candidate')
os.execv(sys.executable, [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider',
                          '--junitxml=/output/junit.xml'])
"""


def run_plugin_test(releases, scope_id, draft_id, revision, image, *, timeout=120):
    validate_pytest_image(image)
    package, digest = releases.export_candidate(scope_id, draft_id, revision)
    name = "dybot-plugin-test-" + uuid4().hex
    with TemporaryDirectory(prefix="dybot-plugin-test-") as directory:
        root = Path(directory).resolve()
        if "," in str(root):
            raise ValueError("Docker bind source cannot contain a comma")
        candidate = root / "candidate.zip"
        candidate.write_bytes(package)
        candidate.chmod(0o644)
        report = root / "junit.xml"
        report.touch(mode=0o666)
        report.chmod(0o666)
        command = pytest_container(name) + [
            "--ulimit", f"fsize={MAX_ARTIFACT_BYTES}:{MAX_ARTIFACT_BYTES}",
            "--mount", f"type=bind,source={candidate},target=/input/candidate.zip,readonly",
            "--mount", f"type=bind,source={report},target=/output/junit.xml",
            "--env=PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "--env=PYTHONDONTWRITEBYTECODE=1",
            "--entrypoint=python", image, "-c", BOOTSTRAP,
        ]
        exit_code = run_pytest_container(command, name, timeout)
        if exit_code is None:
            raise ValueError("Plugin test timed out; no release report recorded")
        if exit_code not in (0, 1, 2, 3, 4, 5):
            raise ValueError(f"Plugin test container exited with status {exit_code}")
        with report.open("rb") as source:
            junit = source.read(MAX_ARTIFACT_BYTES + 1)
        if not junit:
            raise ValueError(f"Plugin test exited with status {exit_code} without a JUnit report")
    result = releases.record_test(scope_id, draft_id, revision, digest, junit, exit_code)
    return {**result, "exit_code": exit_code, "image": image}
