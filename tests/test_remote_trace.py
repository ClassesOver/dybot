import json

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.plugin_management.tracing.remote_trace import RemoteTrace
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Store
from dybot.plugin_management.tracing.runner import sync_rotated_trace, sync_trace


def test_trace_retry_rotation_scope_and_metadata(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'trace.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    trace = RemoteTrace(store.engine)
    credentials = {}
    for env, user in (("a", "alice"), ("b", "bob")):
        store.add_user(user, "test-password")
        store.add_environment(env, env.upper(), "https://odoo.example", env, "odoo", "PASSWORD")
        store.grant_environment(user, env)
        answers = ResearchAnswers(store.engine)
        answers.register_scope("scope-" + env, "project-" + env, env)
        answers.grant("scope-" + env, user, True)
        credentials[user] = store.issue(user, "mcp")[0]
        trace.register("source-" + env, "scope-" + env, "workspace", user, "r1", env * 40)
    trace.register("source-a-new", "scope-b", "workspace", "bob", "r2", "c" * 40)

    log = tmp_path / "trace.jsonl"
    start = b'{"trace_id":"shared","event":"tool.start","tool":"lookup","arguments":{"password":"private-value"}}\n'
    error = b'{"trace_id":"shared","event":"tool.error","error_code":42,"message":"private-value"}\n'
    log.write_bytes(start + error[:-1])

    with TestClient(create_app(store), base_url="https://testserver") as api:
        class RunnerClient:
            def __init__(self, token):
                self.headers = {"Authorization": f"Bearer {token}"}
                self.lose_ack = False
                self.sent = None

            def get(self, path):
                return api.get(path, headers=self.headers)

            def post(self, path, *, json):
                assert "private-value" not in str(json)
                self.sent = path, json
                result = api.post(path, json=json, headers=self.headers)
                if self.lose_ack:
                    assert result.is_success
                    raise httpx.ReadTimeout("Response interrupted")
                return result

        runner = RunnerClient("a" * 40)
        runner.lose_ack = True
        with pytest.raises(httpx.ReadTimeout):
            sync_trace(runner, "source-a", log)
        runner.lose_ack = False
        path, batch = runner.sent
        assert runner.post(path, json=batch).json() == {"cursor": len(start)}
        rotated = log.with_suffix(".jsonl.1")
        log.rename(rotated)
        with rotated.open("ab") as output:
            output.write(b"\n")
        log.write_bytes(start)
        assert sync_trace(runner, "source-a", rotated) == len(start + error)
        assert sync_trace(RunnerClient("b" * 40), "source-b", log) == len(start)
        assert sync_trace(RunnerClient("c" * 40), "source-a-new", log) == len(start)
        assert RunnerClient("c" * 40).get("/api/trace-sources/source-a/cursor").status_code == 404
        conflict = {"lines": [{**batch["lines"][0], "event": {"trace_id": "shared", "event": "tool.error"}}]}
        assert runner.post(path, json=conflict).status_code == 409

        def read(username, source):
            payload = {"jsonrpc": "2.0", "id": 1, "method": "resources/read",
                       "params": {"uri": f"dybot://trace/{source}/shared/0"}}
            return api.post("/mcp", headers={"Authorization": f"Bearer {credentials[username]}",
                                             "Accept": "application/json, text/event-stream"}, json=payload).json()

        a = json.loads(read("alice", "source-a")["result"]["contents"][0]["text"])
        b = json.loads(read("bob", "source-b")["result"]["contents"][0]["text"])
        assert [event["event"] for event in a["events"]] == ["tool.start", "tool.error"]
        assert [event["event"] for event in b["events"]] == ["tool.start"]
        assert (a["scope_id"], a["revision"]) == ("scope-a", "r1")
        assert "error" in read("bob", "source-a")
        assert api.post("/api/session", json={"username": "alice", "password": "test-password"}).is_success
        sources = api.get("/api/trace-sources").json()
        assert [row["source_id"] for row in sources] == ["source-a"]
        web = api.get("/api/trace-sources/source-a/events", params={"trace_id": "shared"})
        assert web.json() == a
        assert "private-value" not in web.text
        assert rotated.read_bytes() == start + error


def test_managed_trace_follows_rename_and_reports_expired_file(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'rotated.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("alice", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "a", "odoo", "PASSWORD")
    store.grant_environment("alice", "a")
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.grant("scope-a", "alice", False)
    RemoteTrace(store.engine).register("watch", "scope-a", "workspace", "alice", "r1", "t" * 40)

    log = tmp_path / "trace.jsonl"
    state = tmp_path / "rotation-state.json"
    start = b'{"trace_id":"shared","event":"tool.start"}\n'
    end = b'{"trace_id":"shared","event":"tool.end"}\n'
    log.write_bytes(start + end[:-1])
    with TestClient(create_app(store), base_url="https://testserver",
                    headers={"Authorization": "Bearer " + "t" * 40}) as api:
        class InterruptedRegistration:
            source_id = None

            def post(self, path, *, json):
                result = api.post(path, json=json)
                assert result.is_success
                self.source_id = result.json()["source_id"]
                raise httpx.ReadTimeout("Registration acknowledgement lost")

        interrupted = InterruptedRegistration()
        with pytest.raises(httpx.ReadTimeout):
            sync_rotated_trace(interrupted, "watch", log, state)
        retired = tmp_path / "retired.jsonl"
        log.rename(retired)
        trace = RemoteTrace(store.engine)
        old = interrupted.source_id
        assert sync_rotated_trace(api, "watch", log, state) == {}
        missing = trace.read("alice", old, "shared", 0, 50)
        assert missing["gap"] == {"after": 0, "reason": "source_file_unavailable"}
        assert missing["events"] == []
        assert sync_rotated_trace(api, "watch", log, state) == {}
        retired.rename(log)
        first = sync_rotated_trace(api, "watch", log, state)
        assert first == {old: len(start)}
        assert trace.read("alice", old, "shared", 0, 50)["gap"] is None
        rotated = log.with_suffix(".jsonl.1")
        log.rename(rotated)
        with rotated.open("ab") as file:
            file.write(b"\n")
        log.write_bytes(start)
        second = sync_rotated_trace(api, "watch", log, state)
        new, = second.keys() - first.keys()
        assert second == {old: len(start + end), new: len(start)}

        rotated.rename(retired)
        assert sync_rotated_trace(api, "watch", log, state) == {new: len(start)}
        old_trace = trace.read("alice", old, "shared", 0, 50)
        assert old_trace["gap"] == {"after": len(start + end), "reason": "source_file_unavailable"}
        assert [event["event"] for event in old_trace["events"]] == ["tool.start", "tool.end"]
        assert trace.read("alice", new, "shared", 0, 50)["gap"] is None
        retired.rename(rotated)
        assert sync_rotated_trace(api, "watch", log, state) == second
        assert trace.read("alice", old, "shared", 0, 50)["gap"] is None
        assert trace.revoke("watch")
        assert api.post("/api/trace-sources/watch/generations", json={"generation": "f" * 32}).status_code == 404
        for source in (old, new):
            base = f"/api/trace-sources/{source}"
            assert api.get(f"{base}/cursor").status_code == 404
            assert api.put(f"{base}/availability", json={"unavailable": True}).status_code == 404
            assert api.post(f"{base}/events", json={"lines": [
                {"offset": 0, "end": 1, "event": None},
            ]}).status_code == 404
        assert trace.read("alice", old, "shared", 0, 50)["events"] == old_trace["events"]
