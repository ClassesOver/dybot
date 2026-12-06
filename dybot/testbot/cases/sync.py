"""Synchronize a standard case module and its pytest script to Testbot."""

import argparse
import asyncio
import json
import os
from pathlib import Path

from dybot.tools.mcp_contract import upstream_session, validate_upstream
from dybot.testbot.cases.catalog import MODULES


def _result_value(result):
    if result.isError:
        detail = "; ".join(item.text for item in result.content if hasattr(item, "text"))
        raise ValueError(detail or "Testbot MCP call failed")
    value = result.structuredContent
    if value is not None:
        return value.get("result", value) if isinstance(value, dict) else value
    for item in result.content:
        if hasattr(item, "text"):
            return json.loads(item.text)
    return None


async def _call(session, name, arguments):
    return _result_value(await session.call_tool(name, arguments))


def _same_case(current, expected):
    fields = ("module", "role", "priority", "preconditions", "steps", "expected", "assertions")
    return all(current.get(field) == expected.get(field) for field in fields)


async def sync_module(environment_id, module, endpoint, token_ref):
    details = MODULES[module]
    validate_upstream(endpoint, token_ref, allow_query=True)
    async with upstream_session(endpoint, token_ref) as (session, _):
        current_cases = await _call(session, "test_case_list", {"environment_id": environment_id})
        case_by_id = {item["id"]: item for item in current_cases}
        references = []
        saves = []

        for case in details["cases"]:
            current = case_by_id.get(case["id"])
            expected = {key: value for key, value in case.items() if key != "expected_revision"}
            if current and _same_case(current, expected):
                references.append({"case_id": case["id"], "revision": current["revision"]})
                print(f"unchanged {case['id']} r{current['revision']}")
                continue
            if current:
                for field in ("module", "role", "priority", "preconditions", "steps", "expected", "assertions"):
                    if current.get(field) != expected.get(field):
                        print(f"{field}: current={current.get(field)!r} library={expected.get(field)!r}")
                answer = input(f"Update {case['id']} from r{current['revision']} to the library definition? [y/N] ")
                if answer.strip().lower() not in {"y", "yes"}:
                    print(f"skipped {case['id']}; no script revision was published")
                    return
                case = {**case, "expected_revision": current["revision"]}
            saves.append(case)

        if saves:
            saved = await _call(session, "test_case_save", {
                "environment_id": environment_id,
                "items": saves,
            })
            references.extend({"case_id": item["id"], "revision": item["revision"]} for item in saved)
            for item in saved:
                print(f"saved {item['id']} r{item['revision']}")

        repository = await _call(session, "test_repository_get", {"environment_id": environment_id})
        scripts = await _call(session, "test_repository_script_list", {"repository_id": repository["id"]})
        case_references = {item["case_id"]: item for item in references}
        current_by_path = {item["path"]: item for item in scripts}
        for script in details["scripts"]:
            path = script["path"]
            current_script = current_by_path.get(path)
            script_references = sorted(
                (case_references[case_id] for case_id in script["case_ids"]),
                key=lambda item: item["case_id"],
            )
            content = Path(script["file"]).read_text(encoding="utf-8")
            if current_script:
                stored_script = await _call(session, "test_repository_script_get", {
                    "repository_id": repository["id"],
                    "path": path,
                })
                stored_references = sorted(
                    ({"case_id": item["id"], "revision": item["revision"]} for item in stored_script["cases"]),
                    key=lambda item: item["case_id"],
                )
                if stored_script["content"] == content and stored_references == script_references:
                    print(f"unchanged script {path} {current_script['script_revision']}")
                    continue
            saved_script = await _call(session, "test_repository_script_save", {
                "repository_id": repository["id"],
                "data": {
                    "path": path,
                    "expected_revision": current_script["current_revision"] if current_script else 0,
                    "content": content,
                    "cases": script_references,
                },
            })
            print(json.dumps({
                "environment_id": environment_id,
                "module": module,
                "script_path": path,
                "script_revision": saved_script["script_revision"],
                "executor": saved_script["executor"],
                "cases": saved_script["cases"],
            }, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--module", choices=sorted(MODULES), required=True)
    parser.add_argument("--url", default=os.getenv("DYBOT_MCP_URL"))
    parser.add_argument("--token-ref", default="DYBOT_MCP_TOKEN")
    args = parser.parse_args()
    if not args.url:
        parser.error("Set DYBOT_MCP_URL or pass --url")
    try:
        asyncio.run(sync_module(args.environment, args.module, args.url, args.token_ref))
    except Exception as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
