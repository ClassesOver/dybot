import pytest

from dybot.approvals.graph import ApprovalGraph, simulate


@pytest.fixture
def graph():
    return ApprovalGraph.model_validate({
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "amount", "kind": "condition"},
            {"id": "finance", "kind": "approval", "assignee_ref": "finance-group"},
            {"id": "approved", "kind": "approved"},
            {"id": "rejected", "kind": "rejected"},
        ],
        "edges": [
            {"id": "start-amount", "source": "start", "target": "amount"},
            {"id": "finance-threshold", "source": "amount", "target": "finance",
             "priority": 1, "rule": {"field": "amount", "operator": "ge", "value": "10000"}},
            {"id": "default", "source": "amount", "target": "approved", "default": True},
            {"id": "yes", "source": "finance", "target": "approved", "decision": "approve"},
            {"id": "no", "source": "finance", "target": "rejected", "decision": "reject"},
        ],
    })


def test_dry_run_reports_stable_edges_and_approval_outcome(graph):
    groups = {"finance-group": ["user-7"]}
    below = simulate(graph, {"amount": "9999"}, groups)
    assert (below.status, below.edge_ids) == ("approved", ["start-amount", "default"])
    at = simulate(graph, {"amount": "10000"}, groups)
    assert (at.status, at.node_id, at.candidates) == ("pending_decision", "finance", ["user-7"])
    denied = simulate(graph, {"amount": "10000"}, groups, {"finance": "reject"})
    assert denied.status == "rejected"
    assert denied.edge_ids == ["start-amount", "finance-threshold", "no"]
    accepted = simulate(graph, {"amount": "10000"}, groups, {"finance": "approve"})
    assert accepted.status == "approved"


def test_dry_run_locates_missing_input_and_empty_group(graph):
    missing = simulate(graph, {}, {})
    assert (missing.status, missing.node_id, missing.missing_fields) == (
        "missing_fields", "amount", ["amount"],
    )
    empty = simulate(graph, {"amount": "10000"}, {})
    assert (empty.status, empty.node_id) == ("empty_approval_group", "finance")


def test_graph_rejects_cycle(graph):
    payload = graph.model_dump()
    payload["edges"][2]["target"] = "amount"
    with pytest.raises(ValueError, match="cycle"):
        ApprovalGraph.model_validate(payload)
