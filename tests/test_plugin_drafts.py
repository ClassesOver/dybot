import subprocess
import sys
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from dybot.api import create_app
from dybot.plugin_management.drafts import PluginDraftConflict, PluginDrafts
from dybot.plugin_management.releases import RELEASE_CHECKS, PluginRelease, PluginReleases
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Store


def test_git_baseline_and_draft_history(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args]).decode().strip()

    git("init", "-q")
    package = repo / "plugin"
    package.mkdir()
    skill = package / "SKILL.md"
    skill.write_bytes(b"baseline\n")
    (package / "test_skill.py").write_bytes(b"assert True\n")
    git("add", "plugin")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Baseline")
    commit = git("rev-parse", "HEAD")
    skill.write_bytes(b"uncommitted change\n")

    url = f"sqlite:///{tmp_path / 'plugins.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    scopes = ResearchAnswers(store.engine)
    scopes.register_scope("scope-a", "plugins", "a")
    for name in ("alice", "reader", "outsider"):
        store.add_user(name, "test-password")
        store.grant_environment(name, "a")
    scopes.grant("scope-a", "alice", True)
    scopes.grant("scope-a", "reader", False)
    assert PluginDrafts(store.engine).import_baseline("scope-a", repo, commit, "plugin")["files"] == 2

    with TestClient(create_app(store), base_url="https://testserver") as api:
        def login(name):
            return {"X-CSRF-Token": api.post("/api/session", json={
                "username": name, "password": "test-password",
            }).json()["csrf_token"]}

        csrf = login("alice")
        base = "/api/plugin-scopes/scope-a/drafts"
        initial = api.post(base, params={"commit": commit}, headers=csrf)
        assert initial.status_code == 201, initial.text
        draft = initial.json()
        assert draft["files"]["SKILL.md"] == "baseline\n"
        path = f"{base}/{draft['id']}"
        change = {"expected_revision": 1, "files": {
            "SKILL.md": "revised\n", "test_skill.py": None,
            "tests/test_skill.py": "def test_skill():\n    assert False\n",
        }}
        saved = api.patch(path, json=change, headers=csrf).json()
        assert saved["revision"] == 2 and saved["sha256"] != draft["sha256"]
        assert api.patch(path, json=change, headers=csrf).status_code == 409
        assert api.patch(path, json={"expected_revision": 2, "files": {"../escape": ""}},
                         headers=csrf).status_code == 422
        assert api.get(path, params={"revision": 1}).json() == draft
        diff = api.get(path, params={"diff": "true"}).json()["diff"]
        assert "+revised\n" in diff["SKILL.md"]
        assert "+++ /dev/null" in diff["test_skill.py"]
        assert "--- /dev/null" in diff["tests/test_skill.py"]
        releases = PluginReleases(store.engine)

        def run_candidate(revision):
            directory = tmp_path / f"candidate-{revision}"
            directory.mkdir()
            archive, digest = releases.export_candidate("scope-a", draft["id"], revision)
            assert digest == sha256(archive).hexdigest()
            with ZipFile(BytesIO(archive)) as package:
                package.extractall(directory)
            execution = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--junitxml=report.xml", "tests"],
                cwd=directory, capture_output=True, timeout=30,
            )
            return archive, digest, (directory / "report.xml").read_bytes(), execution.returncode

        _, failed_digest, failed_report, code = run_candidate(2)
        assert code == 1
        assert releases.record_test("scope-a", draft["id"], 2, failed_digest, failed_report, code)["passed"] is False
        with pytest.raises(PluginDraftConflict, match="passing test report"):
            releases.publish("scope-a", draft["id"], 2, "v1")

        saved = api.patch(path, json={"expected_revision": 2, "files": {
            "tests/test_skill.py": "def test_skill():\n    assert True\n",
        }}, headers=csrf).json()
        assert saved["revision"] == 3
        archive, digest, report, code = run_candidate(3)
        assert code == 0
        with pytest.raises(PluginDraftConflict, match="candidate archive"):
            releases.record_test("scope-a", draft["id"], 3, failed_digest, report, code)
        with pytest.raises(PluginDraftConflict, match="passing test report"):
            releases.publish("scope-a", draft["id"], 3, "v1")
        assert releases.record_test("scope-a", draft["id"], 3, digest, report, code)["passed"]
        checks_url = path + "/3/release-checks"
        pending = api.get(checks_url).json()
        assert pending["candidate_sha256"] == digest and not pending["ready"]
        assert pending["checks"][0] == {"check": "candidate_pytest", "status": "passed", "has_report": True}
        assert {item["status"] for item in pending["checks"][1:]} == {"pending"}
        with pytest.raises(PluginDraftConflict, match="missing passing release checks"):
            releases.publish("scope-a", draft["id"], 3, "v1")
        with pytest.raises(PluginDraftConflict, match="candidate archive"):
            releases.record_release_check("scope-a", draft["id"], 3, "native_http", failed_digest, report, code)
        skipped = b'<testsuite><testcase name="native_http"><skipped/></testcase></testsuite>'
        assert not releases.record_release_check("scope-a", draft["id"], 3, "native_http", digest, skipped, 0)["passed"]
        failed = {item["check"]: item for item in api.get(checks_url).json()["checks"]}
        assert failed["native_http"] == {"check": "native_http", "status": "failed", "has_report": True}
        assert api.get(path + "/3/test-report", params={"check": "native_http"}).content == skipped
        for check in set(RELEASE_CHECKS) - {"native_http"}:
            releases.record_release_check("scope-a", draft["id"], 3, check, digest, report, code)
        with pytest.raises(PluginDraftConflict, match="missing passing release checks: native_http"):
            releases.publish("scope-a", draft["id"], 3, "v1")
        releases.record_release_check("scope-a", draft["id"], 3, "native_http", digest, report, code)
        assert api.get(checks_url).json()["ready"]
        release = releases.publish("scope-a", draft["id"], 3, "v1")
        assert release["sha256"] == digest
        assert api.get("/api/plugin-scopes/scope-a/releases/v1").content == archive
        assert api.get(path + "/2/test-report").content == failed_report

        assert api.post(base, params={"commit": commit, "version": "v1"}, headers=csrf).status_code == 422
        assert api.post(base, params={"version": "missing"}, headers=csrf).status_code == 404
        assert api.patch(path, json={"expected_revision": 3, "files": {"SKILL.md": "unpublished\n"}},
                         headers=csrf).status_code == 200
        fork = api.post(base, params={"version": "v1"}, headers=csrf)
        assert fork.status_code == 201, fork.text
        fork = fork.json()
        assert fork["id"] != draft["id"] and fork["revision"] == 1
        assert fork["base_release"] == "v1" and fork["files"] == saved["files"]
        assert releases.export_candidate("scope-a", fork["id"], 1) == (archive, digest)
        fork_path = f"{base}/{fork['id']}"
        assert api.get(fork_path, params={"diff": True}).json()["diff"] == {}
        modified = api.patch(fork_path, json={"expected_revision": 1, "files": {
            "SKILL.md": "fork edit\n",
        }}, headers=csrf).json()
        assert modified["base_release"] == "v1"
        fork_diff = api.get(fork_path, params={"diff": True}).json()["diff"]
        assert set(fork_diff) == {"SKILL.md"}
        assert "-revised\n" in fork_diff["SKILL.md"] and "+fork edit\n" in fork_diff["SKILL.md"]
        with Session(store.engine) as db, db.begin():
            db.get(PluginRelease, ("scope-a", "v1")).content = b"damaged"
        assert api.post(base, params={"version": "v1"}, headers=csrf).status_code == 409

        csrf = login("reader")
        assert api.get("/api/plugin-scopes").json() == [{
            "scope_id": "scope-a",
            "project": "plugins",
            "environment_id": "a",
            "environment_name": "A",
            "can_write": False,
            "can_restore": False,
        }]
        versions = api.get("/api/plugin-scopes/scope-a/versions").json()
        assert versions["scope_id"] == "scope-a"
        assert versions["baselines"] == [{"commit": commit, "sha256": draft["sha256"], "files": 2}]
        assert len(versions["drafts"]) == 2
        assert versions["releases"] == [{
            "version": "v1", "draft_id": draft["id"], "revision": 3, "commit": commit, "sha256": digest,
        }]
        reader_token, _ = store.issue("reader", "mcp")
        outsider_token, _ = store.issue("outsider", "mcp")

        def mcp_call(token, name, arguments=None, endpoint="/mcp"):
            return api.post(endpoint, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            }).json()["result"]

        assert mcp_call(reader_token, "plugin_list")["structuredContent"]["result"] == api.get("/api/plugin-scopes").json()
        assert mcp_call(outsider_token, "plugin_list")["structuredContent"]["result"] == []
        assert mcp_call(reader_token, "plugin_version_list", {"scope_id": "scope-a"})["structuredContent"] == versions
        assert mcp_call(outsider_token, "plugin_version_list", {"scope_id": "scope-a"})["isError"]
        assert api.get(path, params={"revision": 3}).json() == saved
        assert api.post(base, params={"version": "v1"}, headers=csrf).status_code == 404
        assert api.patch(path, json={**change, "expected_revision": 2}, headers=csrf).status_code == 404
        login("outsider")
        assert api.get("/api/plugin-scopes").json() == []
        assert api.get("/api/plugin-scopes/scope-a/versions").status_code == 404
        assert api.get(path).status_code == 404
        assert api.get(path + "/3/test-report").status_code == 404
        assert api.get(checks_url).status_code == 404
        assert api.get(path + "/3/test-report", params={"check": "native_http"}).status_code == 404
        assert api.get("/api/plugin-scopes/scope-a/releases/v1").status_code == 404
