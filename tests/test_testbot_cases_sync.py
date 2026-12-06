import asyncio
from contextlib import asynccontextmanager

from dybot.testbot.cases import sync


def test_sync_saves_each_script_with_only_its_case_revisions(tmp_path, monkeypatch):
    cases = [
        {
            "id": "GL-900-A",
            "expected_revision": 0,
            "module": "dy_fin_acc",
            "role": None,
            "priority": "P0",
            "preconditions": "",
            "steps": "Create",
            "expected": "Created",
            "assertions": [],
        },
        {
            "id": "GL-900-B",
            "expected_revision": 0,
            "module": "dy_fin_acc",
            "role": None,
            "priority": "P1",
            "preconditions": "",
            "steps": "Post",
            "expected": "Posted",
            "assertions": [],
        },
    ]
    first_script = tmp_path / "first.py"
    second_script = tmp_path / "second.py"
    first_script.write_text("def test_first(): pass\n", encoding="utf-8")
    second_script.write_text("def test_second(): pass\n", encoding="utf-8")
    monkeypatch.setitem(sync.MODULES, "test_sync", {
        "cases": cases,
        "scripts": [
            {"path": "test_sync/first.py", "file": first_script, "case_ids": ("GL-900-A",)},
            {"path": "test_sync/second.py", "file": second_script, "case_ids": ("GL-900-B",)},
        ],
    })
    monkeypatch.setattr(sync, "validate_upstream", lambda *_args, **_kwargs: None)

    @asynccontextmanager
    async def fake_upstream_session(_endpoint, _token_ref):
        yield object(), None

    monkeypatch.setattr(sync, "upstream_session", fake_upstream_session)
    saved_scripts = []

    async def fake_call(_session, name, arguments):
        if name == "test_case_list":
            return []
        if name == "test_case_save":
            return [{"id": item["id"], "revision": 1} for item in arguments["items"]]
        if name == "test_repository_get":
            return {"id": "repo-1"}
        if name == "test_repository_script_list":
            return []
        if name == "test_repository_script_save":
            data = arguments["data"]
            saved_scripts.append(data)
            return {
                "script_revision": "r1",
                "executor": "odoo-e2e-pytest",
                "cases": data["cases"],
            }
        raise AssertionError(f"Unexpected Testbot call: {name}")

    monkeypatch.setattr(sync, "_call", fake_call)
    asyncio.run(sync.sync_module("env-1", "test_sync", "https://testbot.example/mcp", "TOKEN"))

    assert [item["path"] for item in saved_scripts] == ["test_sync/first.py", "test_sync/second.py"]
    assert [item["cases"] for item in saved_scripts] == [
        [{"case_id": "GL-900-A", "revision": 1}],
        [{"case_id": "GL-900-B", "revision": 1}],
    ]


def test_case_comparison_includes_priority():
    current = {
        "module": "dy_fin_acc",
        "role": None,
        "priority": "P1",
        "preconditions": "",
        "steps": "Create",
        "expected": "Created",
        "assertions": [],
    }
    assert sync._same_case(current, dict(current))
    assert not sync._same_case(current, {**current, "priority": "P0"})
