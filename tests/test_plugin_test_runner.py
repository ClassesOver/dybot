import os
import subprocess
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from dybot.plugin_management.releases import candidate_zip
from dybot.plugin_management.test_runner import run_plugin_test


IMAGE = "dybot/pytest@sha256:" + "a" * 64


@pytest.mark.parametrize("scenario", ["passed", "failed", "missing_report", "timeout"])
def test_plugin_runner_binds_report_to_frozen_candidate(monkeypatch, scenario):
    releases = Mock()
    archive = candidate_zip({"tests/test_skill.py": "def test_skill(): pass\n"})
    digest = sha256(archive).hexdigest()
    releases.export_candidate.return_value = archive, digest
    releases.record_test.return_value = {"candidate_sha256": digest, "passed": scenario == "passed"}
    report = b'<testsuite><testcase name="test_skill"/></testsuite>'
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if command[:3] == ["docker", "rm", "-f"]:
            return subprocess.CompletedProcess(command, 0)
        assert {"--network=none", "--read-only", "--user=65534:65534", "--pull=never", IMAGE} <= set(command)
        mounts = [command[i + 1] for i, option in enumerate(command) if option == "--mount"]
        source, output = [Path(mount.split("source=", 1)[1].split(",target=", 1)[0]) for mount in mounts]
        assert mounts[0].endswith("target=/input/candidate.zip,readonly")
        assert mounts[1].endswith("target=/output/junit.xml")
        assert source.read_bytes() == archive
        if scenario == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if scenario != "missing_report":
            output.write_bytes(report)
        return subprocess.CompletedProcess(command, 0 if scenario == "passed" else 1)

    monkeypatch.setattr("dybot.testbot.pytest_runner.subprocess.run", execute)
    with pytest.raises(ValueError, match="digest-pinned"):
        run_plugin_test(releases, "scope", "draft", 2, "pytest:latest")
    releases.export_candidate.assert_not_called()

    if scenario in ("passed", "failed"):
        result = run_plugin_test(releases, "scope", "draft", 2, IMAGE)
        assert result["passed"] is (scenario == "passed")
        releases.record_test.assert_called_once_with("scope", "draft", 2, digest, report, result["exit_code"])
    else:
        with pytest.raises(ValueError, match="timed out" if scenario == "timeout" else "without a JUnit report"):
            run_plugin_test(releases, "scope", "draft", 2, IMAGE)
        releases.record_test.assert_not_called()
        if scenario == "timeout":
            assert commands[-1] == ["docker", "rm", "-f", commands[0][commands[0].index("--name") + 1]]


def test_plugin_runner_executes_in_real_linux_container():
    image = os.getenv("DYBOT_DOCKER_PYTEST_IMAGE")
    if not image:
        pytest.skip("DYBOT_DOCKER_PYTEST_IMAGE is not configured")
    archive = candidate_zip({"tests/test_skill.py": "def test_skill(): assert 3 * 7 == 21\n"})
    digest = sha256(archive).hexdigest()
    releases = Mock()
    releases.export_candidate.return_value = archive, digest
    releases.record_test.side_effect = lambda s, d, r, dig, junit, code: {
        "candidate_sha256": dig, "passed": code == 0, "junit_bytes": len(junit),
    }
    result = run_plugin_test(releases, "scope", "draft", 1, image, timeout=45)
    assert result["passed"] is True and result["exit_code"] == 0 and result["junit_bytes"] > 100
