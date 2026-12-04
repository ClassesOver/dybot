import os
import subprocess
from hashlib import sha256
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config

from dybot.runtime.store import Store
from dybot.testbot.batches import Batches, Target
from dybot.testbot.pytest_runner import run_offline_pytest
from dybot.testbot.reports import AssertionPlan, CasePlan


@pytest.mark.parametrize(("exit_code", "outcome"), [(0, "passed"), (5, "no_tests"), (None, "timed_out")])
def test_offline_pytest_uses_isolated_container_and_archives(monkeypatch, exit_code, outcome):
    package = b"def test_example(): pass"
    image = "testbot/pytest@sha256:" + "a" * 64
    batches = Mock()
    batches.offline_script_digest.return_value = sha256(package).hexdigest()
    docker = Mock(side_effect=(
        [subprocess.TimeoutExpired("docker", 120), subprocess.CompletedProcess([], 0)]
        if exit_code is None else [subprocess.CompletedProcess([], exit_code)]
    ))
    monkeypatch.setattr("dybot.testbot.pytest_runner.subprocess.run", docker)
    with pytest.raises(ValueError, match="SHA-256"):
        run_offline_pytest(batches, "run", package + b" ", image)
    docker.assert_not_called()
    result = run_offline_pytest(batches, "run", package, image)
    assert (result["outcome"], result["exit_code"]) == (outcome, exit_code)
    command = docker.call_args_list[0].args[0]
    assert {"--network=none", "--read-only", "--user=65534:65534", "--pull=never", image} <= set(command)
    assert command[command.index("--mount") + 1].endswith("target=/package/test_package.py,readonly")
    if exit_code is None:
        assert docker.call_args_list[1].args[0] == ["docker", "rm", "-f", command[command.index("--name") + 1]]
    batches.artifacts.publish.assert_called_once()
    assert batches.artifacts.publish.call_args.args[0] == "run"
    batches.complete.assert_not_called()


def test_offline_pytest_reports_unconfirmed_container_cleanup(monkeypatch):
    package = b"def test_example(): pass"
    batches = Mock()
    batches.offline_script_digest.return_value = sha256(package).hexdigest()
    docker = Mock(side_effect=[
        subprocess.TimeoutExpired("docker", 120),
        subprocess.CompletedProcess([], 1),
    ])
    monkeypatch.setattr("dybot.testbot.pytest_runner.subprocess.run", docker)

    with pytest.raises(ValueError, match="Could not confirm cleanup.*dybot-pytest-"):
        run_offline_pytest(batches, "run", package, "testbot/pytest@sha256:" + "a" * 64)

    batches.artifacts.publish.assert_not_called()


def test_offline_pytest_enforces_linux_container_sandbox(tmp_path, monkeypatch):
    image = os.getenv("DYBOT_DOCKER_PYTEST_IMAGE")
    if not image:
        pytest.skip("DYBOT_DOCKER_PYTEST_IMAGE is not configured")
    url = f"sqlite:///{tmp_path / 'docker-pytest.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "alice-password")
    store.add_environment("a", "A", "https://odoo.example", "a", "reader", "ODOO_PASSWORD")
    store.grant_environment("alice", "a")
    batches = Batches(store.engine)
    package = (
        b"import pathlib, socket, pytest\n"
        b"def test_linux_sandbox_constraints():\n"
        b"    with pytest.raises(OSError):\n"
        b"        s = socket.socket()\n"
        b"        s.connect(('1.1.1.1', 80))\n"
        b"    with pytest.raises(OSError):\n"
        b"        pathlib.Path('/forbidden.txt').write_text('x')\n"
        b"    pathlib.Path('/tmp/scratch.txt').write_text('isolated')\n"
        b"    assert pathlib.Path('/tmp/scratch.txt').read_text() == 'isolated'\n"
    )
    batches.register_script("sandbox", "r1", sha256(package).hexdigest(), (
        CasePlan(id="case-1", revision=1, assertions=(AssertionPlan(id="ok", expected=True),)),
    ))
    run_id = batches.start("alice", [Target(environment_id="a", script_id="sandbox", revision="r1")], "r1")["runs"][0]["id"]
    try:
        receipt = run_offline_pytest(batches, run_id, package, image, timeout=45)
        assert (receipt["outcome"], receipt["exit_code"]) == ("passed", 0)
        assert len(batches.artifacts.list("alice", run_id)) == 1

        slow = b"import time\ndef test_hang(): time.sleep(10)\n"
        batches.register_script("sandbox", "r2", sha256(slow).hexdigest(), (
            CasePlan(id="case-1", revision=1, assertions=(AssertionPlan(id="ok", expected=True),)),
        ))
        timeout_run = batches.start("alice", [Target(environment_id="a", script_id="sandbox", revision="r2")], "r2")["runs"][0]["id"]
        timed_out = run_offline_pytest(batches, timeout_run, slow, image, timeout=2)
        assert (timed_out["outcome"], timed_out["exit_code"]) == ("timed_out", None)
    finally:
        store.engine.dispose()
