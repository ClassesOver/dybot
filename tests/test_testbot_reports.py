from xml.etree import ElementTree

from dybot.testbot.reports import (
    AssertionPlan, CasePlan, Evidence, RunInput, evaluate_batch, render_html, render_junit,
)


def test_report_preserves_distinct_environment_results_and_missing_evidence():
    purchase = CasePlan(id="PO-1", revision=2, assertions=(
        AssertionPlan(id="total", expected="201.00"),
        AssertionPlan(id="state", expected="sale"),
    ))
    batch = evaluate_batch([
        RunInput(environment_id="a", run_id="A1", script_revision="r4",
                 cases=(purchase,), outcome="completed", cleanup_ok=True,
                 reports_archived=True, evidence=(
                     Evidence(case_id="PO-1", assertion_id="total", actual="200.00",
                              source="verified_rpc", reference="SO-01"),
                 )),
        RunInput(environment_id="b", run_id="B1", script_revision="r4",
                 cases=(purchase,), outcome="execution_error", diagnostic="登录失败 <internal>"),
    ])
    assert not batch.all_passed
    assert [run.result for run in batch.runs] == ["business_failure", "execution_error"]
    a_case = batch.runs[0].cases[0]
    assert [item.status for item in a_case.assertions] == ["failed", "unverified"]
    assert a_case.assertions[0].actual == "200.00"
    html = render_html(batch)
    assert "登录失败 &lt;internal&gt;" in html
    xml = ElementTree.fromstring(render_junit(batch))
    assert xml.find("./testsuite[@name='a:A1']/testcase/failure") is not None
    assert xml.find("./testsuite[@name='b:B1']/testcase/error") is not None


def test_batch_requires_verified_nonempty_plan_cleanup_and_archive():
    plan = CasePlan(id="one", revision=1, assertions=(AssertionPlan(id="ok", expected=True),))
    observed = Evidence(case_id="one", assertion_id="ok", actual=True,
                        source="verified_browser", reference="artifact-1")
    successful = RunInput(environment_id="a", run_id="A1", script_revision="r4",
                          cases=(plan,), evidence=(observed,), outcome="completed",
                          cleanup_ok=True, reports_archived=True)
    assert evaluate_batch([successful]).all_passed
    assert not evaluate_batch([]).all_passed
    for change in ({"cases": (), "evidence": ()}, {"cleanup_ok": False},
                   {"reports_archived": False}, {"evidence": ()}):
        assert not evaluate_batch([successful.model_copy(update=change)]).all_passed


def test_zero_collection_and_missing_archive_are_reported_as_environment_errors():
    empty = RunInput(environment_id="a", run_id="empty", script_revision="r1", cases=(),
                     outcome="completed", cleanup_ok=True, reports_archived=True)
    unarchived = RunInput(environment_id="a", run_id="unarchived", script_revision="r1",
                          cases=empty.cases, outcome="completed", cleanup_ok=True,
                          reports_archived=False)
    batch = evaluate_batch([empty, unarchived])
    assert not batch.all_passed
    assert [run.result for run in batch.runs] == ["zero_collection", "zero_collection"]
    empty_html = render_html(batch)
    assert "未全部通过" in empty_html and "zero_collection" in empty_html
    empty_junit = ElementTree.fromstring(render_junit(batch))
    assert len(empty_junit.findall("./testsuite/testcase/error[@message='zero_collection']")) == 2

    plan = CasePlan(id="one", revision=1, assertions=(AssertionPlan(id="ok", expected=True),))
    observed = Evidence(case_id="one", assertion_id="ok", actual=True,
                        source="verified_browser", reference="artifact-1")
    unarchived = unarchived.model_copy(update={"cases": (plan,), "evidence": (observed,)})
    batch = evaluate_batch([unarchived])
    assert not batch.all_passed and batch.runs[0].result == "archive_pending"
    html = render_html(batch)
    assert "未全部通过" in html and "archive_pending" in html
    junit = ElementTree.fromstring(render_junit(batch))
    assert junit.find("./testsuite[@name='a:unarchived']/testcase/error[@message='archive_pending']") is not None
