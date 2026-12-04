"""Evaluate frozen case expectations against evidence supplied by the trusted executor."""

import json
from decimal import Decimal
from html import escape
from typing import Literal
from xml.etree import ElementTree as ET

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class AssertionPlan(Snapshot):
    id: str = Field(min_length=1)
    expected: JsonValue


class CasePlan(Snapshot):
    id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    assertions: tuple[AssertionPlan, ...]

    @model_validator(mode="after")
    def unique_assertions(self):
        if len({item.id for item in self.assertions}) != len(self.assertions):
            raise ValueError("Assertion IDs must be unique within a case revision")
        return self


def case_plan_for_revision(item, case_id: str, revision: int) -> CasePlan:
    if item is None:
        raise ValueError(f"Case revision not found: {case_id} r{revision}")
    if item.content.get("deleted"):
        raise ValueError(f"Case revision is deleted: {case_id} r{revision}")
    assertions = item.content.get("assertions")
    if not assertions:
        raise ValueError(f"Case revision has no assertions: {case_id} r{revision}")
    return CasePlan(id=item.case_id, revision=item.revision, assertions=assertions)


class Evidence(Snapshot):
    case_id: str = Field(min_length=1)
    assertion_id: str = Field(min_length=1)
    actual: JsonValue
    source: Literal["verified_rpc", "verified_browser", "verified_pytest"]
    reference: str = Field(min_length=1)


RunOutcome = Literal["completed", "execution_error", "cancelled", "timed_out", "not_executed", "zero_collection"]


class RunInput(Snapshot):
    environment_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    script_revision: str = Field(min_length=1)
    cases: tuple[CasePlan, ...]
    outcome: RunOutcome
    diagnostic: str = ""
    cleanup_ok: bool = False
    reports_archived: bool = False
    evidence: tuple[Evidence, ...] = ()

    @model_validator(mode="after")
    def validate_frozen_plan(self):
        case_ids = {case.id for case in self.cases}
        if len(case_ids) != len(self.cases):
            raise ValueError("Case IDs must be unique within an environment run")
        planned = {(case.id, item.id) for case in self.cases for item in case.assertions}
        observed = {(item.case_id, item.assertion_id) for item in self.evidence}
        if len(observed) != len(self.evidence) or not observed <= planned:
            raise ValueError("Evidence must identify a unique planned assertion")
        return self


class AssertionResult(Snapshot):
    id: str
    expected: JsonValue
    status: Literal["passed", "failed", "unverified"]
    actual: JsonValue = None
    evidence: Evidence | None = None


class CaseResult(Snapshot):
    id: str
    revision: int
    result: Literal["passed", "business_failure", "unverified"]
    assertions: tuple[AssertionResult, ...]


class RunResult(Snapshot):
    environment_id: str
    run_id: str
    script_revision: str
    result: str
    diagnostic: str
    cleanup_ok: bool
    reports_archived: bool
    cases: tuple[CaseResult, ...]


class BatchResult(Snapshot):
    all_passed: bool
    runs: tuple[RunResult, ...]


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def evaluate_assertion(planned, observed):
    if observed is None:
        return AssertionResult(id=planned.id, expected=planned.expected, status="unverified")
    if type(planned.expected) in (int, float) and type(observed.actual) in (int, float):
        matches = Decimal(str(planned.expected)) == Decimal(str(observed.actual))
    else:
        matches = canonical(planned.expected) == canonical(observed.actual)
    status = "passed" if matches else "failed"
    return AssertionResult(id=planned.id, expected=planned.expected, status=status,
                           actual=observed.actual, evidence=observed)


def evaluate_case(case, evidence):
    checks = tuple(evaluate_assertion(item, evidence.get((case.id, item.id)))
                   for item in case.assertions)
    states = {item.status for item in checks}
    if "failed" in states:
        result = "business_failure"
    elif states == {"passed"}:
        result = "passed"
    else:
        result = "unverified"
    return CaseResult(id=case.id, revision=case.revision, result=result, assertions=checks)


def evaluate_run(run):
    observed = {(item.case_id, item.assertion_id): item for item in run.evidence}
    cases = tuple(evaluate_case(case, observed) for case in run.cases)
    if run.outcome != "completed":
        result = run.outcome
    elif not cases:
        result = "zero_collection"
    elif not run.cleanup_ok:
        result = "cleanup_failed"
    elif "business_failure" in {case.result for case in cases}:
        result = "business_failure"
    elif any(case.result != "passed" for case in cases):
        result = "unverified"
    elif not run.reports_archived:
        result = "archive_pending"
    else:
        result = "passed"
    return RunResult(
        environment_id=run.environment_id, run_id=run.run_id,
        script_revision=run.script_revision, result=result, diagnostic=run.diagnostic,
        cleanup_ok=run.cleanup_ok, reports_archived=run.reports_archived, cases=cases,
    )


def evaluate_batch(runs: list[RunInput]) -> BatchResult:
    if len({run.run_id for run in runs}) != len(runs):
        raise ValueError("Run IDs must be unique within a batch")
    results = tuple(evaluate_run(run) for run in runs)
    return BatchResult(all_passed=bool(results) and all(run.result == "passed" for run in results),
                       runs=results)


def render_html(batch: BatchResult, *, pytest_tests=None) -> str:
    parts = [
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>业务测试报告</title>',
        "<h1>业务测试报告</h1>",
        "<p>全部通过</p>" if batch.all_passed else "<p>未全部通过</p>",
    ]
    for run in batch.runs:
        parts.append(f"<h2>{escape(run.environment_id)} / {escape(run.run_id)}</h2>")
        parts.append(f"<p>{escape(run.script_revision)} · {escape(run.result)} · {escape(run.diagnostic)}</p>")
        for case in run.cases:
            parts.append(f"<h3>{escape(case.id)} · r{case.revision} · {escape(case.result)}</h3>")
            parts.append("<table><thead><tr><th>断言</th><th>预期</th><th>实际</th><th>状态</th><th>证据</th></tr></thead><tbody>")
            for item in case.assertions:
                evidence = f"{item.evidence.source} / {item.evidence.reference}" if item.evidence else ""
                cells = (item.id, canonical(item.expected), canonical(item.actual) if item.evidence else "",
                         item.status, evidence)
                parts.append("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr>")
            parts.append("</tbody></table>")
    if pytest_tests is not None:
        parts.append("<h2>pytest</h2><table><thead><tr><th>测试项</th><th>状态</th><th>诊断</th></tr></thead><tbody>")
        for test in pytest_tests:
            cells = (test["name"], test["status"], test["diagnostic"])
            parts.append("<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in cells) + "</tr>")
        parts.append("</tbody></table>")
    return "\n".join([*parts, "</html>"])


def xml_text(value):
    return "".join(char for char in value if (
        char in "\t\n\r" or 0x20 <= ord(char) <= 0xD7FF
        or 0xE000 <= ord(char) <= 0xFFFD or ord(char) >= 0x10000
    ))


def render_junit(batch: BatchResult) -> str:
    root = ET.Element("testsuites")
    for run in batch.runs:
        suite = ET.SubElement(root, "testsuite", name=xml_text(f"{run.environment_id}:{run.run_id}"))
        for case in run.cases:
            testcase = ET.SubElement(suite, "testcase", name=xml_text(case.id), classname=xml_text(run.script_revision))
            if case.result == "business_failure":
                ET.SubElement(testcase, "failure", message="Expected and actual values differ")
            elif case.result == "unverified":
                ET.SubElement(testcase, "skipped", message="Missing verified evidence")
            ET.SubElement(testcase, "system-out").text = xml_text(case.model_dump_json())
        if run.result not in ("passed", "business_failure", "unverified"):
            testcase = ET.SubElement(suite, "testcase", name="environment-run")
            ET.SubElement(testcase, "error", message=run.result).text = xml_text(run.diagnostic)
        for attribute, query in (("tests", "./testcase"), ("failures", "./testcase/failure"),
                                 ("errors", "./testcase/error"), ("skipped", "./testcase/skipped")):
            suite.set(attribute, str(len(suite.findall(query))))
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
