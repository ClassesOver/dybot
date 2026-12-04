import pytest
from xml.etree.ElementTree import fromstring

from dybot.wkf.graph import ApprovalGraph, DraftGraph, simulate
from dybot.wkf.canvas import edge_label, parse_condition_label, workflow_svg
from dybot.wkf.drafts import Drafts
from dybot.wkf.odoo import ApprovalReadError, INTERFACE_FIELDS, ReadSettings, _validate_target_fields
from dybot.wkf.publication import compile_definition


def test_snapshot_diff_and_svg_preview(graph, monkeypatch):
    service = Drafts(None)
    previous = graph.model_dump(mode="json")
    updated = {
        **previous,
        "nodes": [*previous["nodes"], {"id": "extra", "kind": "condition"}],
        "edges": [*previous["edges"], {"id": "extra-edge", "source": "start", "target": "extra"}],
    }
    snapshots = {1: previous, 2: updated}
    monkeypatch.setattr(service, "get", lambda _user, _workflow, revision, _environment:
                        {"graph": snapshots[revision]})

    diff = service.diff("reader", "workflow", 1, 2, "environment")
    assert [node["id"] for node in diff["nodes"]["added"]] == ["extra"]
    assert [edge["id"] for edge in diff["edges"]["added"]] == ["extra-edge"]
    assert diff["nodes"]["removed"] == []
    assert diff["edges"]["changed"] == []

    svg = fromstring(workflow_svg(updated, "Approval flow"))
    assert svg.tag.endswith("svg")
    assert svg.find("{http://www.w3.org/2000/svg}title").text == "Approval flow"
    assert len(svg.findall(".//{http://www.w3.org/2000/svg}rect")) == len(updated["nodes"])


def test_read_settings_register_field_types_for_mapped_fields():
    settings = ReadSettings.model_validate({
        "fields": {"effective_date": "date_order", "amount": "amount_total"},
        "field_types": {"effective_date": "date", "amount": "number"},
    })
    assert settings.field_types == {"effective_date": "date", "amount": "number"}
    with pytest.raises(ValueError, match="registered approval fields"):
        ReadSettings.model_validate({"field_types": {"unknown": "date"}})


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
    assert [branch.model_dump() for branch in below.branches] == [{
        "node_id": "amount", "edge_id": "default", "checks": [{
            "edge_id": "finance-threshold", "field": "amount", "operator": "ge",
            "expected": "10000", "actual": "9999", "matched": False,
        }],
    }]
    at = simulate(graph, {"amount": "10000"}, groups)
    assert (at.status, at.node_id, at.candidates) == ("pending_decision", "finance", ["user-7"])
    assert at.branches[0].edge_id == "finance-threshold"
    assert at.branches[0].checks[0].matched is True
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


def test_dry_run_explains_priority_and_invalid_values(graph):
    definition = graph.model_dump()
    secondary = {**definition["edges"][1], "id": "secondary", "priority": 2, "target": "approved"}
    definition["edges"] = (*definition["edges"], secondary)
    workflow = ApprovalGraph.model_validate(definition)
    matched = simulate(workflow, {"amount": 10000}, {})
    choice, = matched.branches
    assert choice.edge_id == "finance-threshold"
    assert [(item.edge_id, item.matched) for item in choice.checks] == [
        ("finance-threshold", True), ("secondary", True),
    ]

    invalid = simulate(workflow, {"amount": ["invalid"]}, {})
    assert (invalid.status, invalid.node_id, invalid.edge_ids) == ("invalid_fields", "amount", ["start-amount"])
    choice, = invalid.branches
    assert choice.edge_id is None
    assert all(item.actual is None and item.matched is None for item in choice.checks)


def test_date_conditions_compare_iso_values_and_compile_to_odoo_domains(graph):
    definition = graph.model_dump(mode="json")
    threshold = next(edge for edge in definition["edges"] if edge["id"] == "finance-threshold")
    threshold["rule"] = {
        "field": "effective_date", "operator": "ge", "value_type": "date", "value": "2025-01-01",
    }
    dated = ApprovalGraph.model_validate(definition)
    assert simulate(dated, {"effective_date": "2025-01-01"}, {"finance-group": ["user-7"]}).node_id == "finance"
    assert simulate(dated, {"effective_date": "2024-12-31"}, {}).node_id == "approved"
    compiled = compile_definition(dated, ReadSettings(
        fields={"effective_date": "date_order"}, roles={"finance-group": 1},
    ))
    assert next(route for route in compiled["transitions"] if route["edge_ids"][-1] == "finance-threshold")["domain"] == [
        ["date_order", ">=", "2025-01-01"],
    ]

    threshold["rule"] = {
        "field": "submitted_at", "operator": "lt", "value_type": "datetime", "value": "2025-01-01T12:30",
    }
    timed = ApprovalGraph.model_validate(definition)
    result = simulate(timed, {"submitted_at": "2025-01-01 12:29:59"}, {"finance-group": ["user-7"]})
    assert result.node_id == "finance"
    compiled = compile_definition(timed, ReadSettings(
        fields={"submitted_at": "create_date"}, roles={"finance-group": 1},
    ))
    assert next(route for route in compiled["transitions"] if route["edge_ids"][-1] == "finance-threshold")["domain"] == [
        ["create_date", "<", "2025-01-01 12:30:00"],
    ]
    assert parse_condition_label("effective_date >= 2025-01-01")["value_type"] == "date"
    assert parse_condition_label("submitted_at < 2025-01-01 12:30:00")["value_type"] == "datetime"
    assert edge_label(threshold) == "submitted_at < 2025-01-01T12:30"


def test_odoo_target_validation_accepts_date_and_datetime_fields():
    fields = {name: {"store": True, "type": "char"} for name in INTERFACE_FIELDS}
    fields.update({"date_order": {"store": True, "type": "date"},
                   "create_date": {"store": True, "type": "datetime"}})

    def execute(model, method, args, options):
        assert model == "purchase.order"
        return fields

    _validate_target_fields(execute, "purchase.order", [{"domain": [
        ["date_order", ">=", "2025-01-01"], ["create_date", "<", "2025-01-01 12:30:00"],
    ]}])


def test_graph_rejects_cycle(graph):
    payload = graph.model_dump()
    payload["edges"][2]["target"] = "amount"
    with pytest.raises(ValueError, match="cycle"):
        ApprovalGraph.model_validate(payload)


def test_shared_end_reports_the_approval_result_and_is_unique(graph):
    payload = graph.model_dump()
    payload["nodes"] = tuple(node for node in payload["nodes"] if node["kind"] != "rejected")
    payload["nodes"][-1]["kind"] = "end"
    payload["edges"][-1]["target"] = "approved"
    workflow = ApprovalGraph.model_validate(payload)
    values, groups = {"amount": "10000"}, {"finance-group": ["user-7"]}
    for decision, status in (("approve", "approved"), ("reject", "rejected")):
        result = simulate(workflow, values, groups, {"finance": decision})
        assert (result.status, result.node_id) == (status, "approved")

    compiled = compile_definition(workflow, ReadSettings(fields={"amount": "amount_total"}, roles={"finance-group": 7}))
    assert sum(item["type_code"] == "wkf_activity_done" for item in compiled["activities"]) == 1
    assert next(item for item in compiled["activities"] if item["id"] == "finance")["reject_edge_id"] == "no"
    for kind, label in (("start", "开始"), ("end", "结束")):
        with pytest.raises(ValueError, match=f"只能有一个{label}节点"):
            DraftGraph.model_validate({**payload, "nodes": (*payload["nodes"], {"id": "duplicate", "kind": kind})})


def test_transition_nodes_preserve_approval_and_rejection_routes(graph):
    payload = graph.model_dump()
    payload["nodes"] += ({"id": "forward", "kind": "transition"}, {"id": "return", "kind": "transition"})
    for edge in payload["edges"]:
        if edge["id"] == "finance-threshold":
            edge["target"] = "forward"
        elif edge["id"] == "no":
            edge["target"] = "return"
    payload["edges"] += (
        {"id": "forward-finance", "source": "forward", "target": "finance"},
        {"id": "return-rejected", "source": "return", "target": "rejected"},
    )
    workflow = ApprovalGraph.model_validate(payload)
    result = simulate(workflow, {"amount": "10000"}, {"finance-group": ["user-7"]}, {"finance": "reject"})
    assert result.status == "rejected"
    assert result.edge_ids == ["start-amount", "finance-threshold", "forward-finance", "no", "return-rejected"]
    definition = compile_definition(workflow, ReadSettings(fields={"amount": "amount_total"}, roles={"finance-group": 7}))
    assert {item["id"] for item in definition["activities"]} == {"start", "finance", "approved"}
    first = definition["transitions"][0]
    assert first["edge_ids"] == ["start-amount", "finance-threshold", "forward-finance"]
    assert first["domain"] == [["amount_total", ">=", 10000]]
    assert first["to_activity"] == "finance"

    payload["edges"][-2]["decision"] = "approve"
    with pytest.raises(ValueError, match="流转节点需要一条普通出口"):
        ApprovalGraph.model_validate(payload)


def test_target_routes_preserve_branch_order_and_terminal_refusal(graph):
    settings = ReadSettings(fields={"amount": "amount_total"}, roles={"finance-group": 7})
    definition = compile_definition(graph, settings)
    assert definition["activities"] == [
        {"id": "start", "type_code": "wkf_activity_start"},
        {"id": "finance", "type_code": "wkf_activity_approve", "wkf_role_id": 7, "reject_edge_id": "no"},
        {"id": "approved", "type_code": "wkf_activity_done"},
    ]
    first, default, approve = definition["transitions"]
    assert first["edge_ids"] == ["start-amount", "finance-threshold"]
    assert first["domain"] == [["amount_total", ">=", 10000]]
    assert first["to_activity"] == "finance"
    assert default["edge_ids"] == ["start-amount", "default"]
    assert default["domain"] == []
    assert approve["signal"] == "approve"
    assert first["sequence"] < default["sequence"] < approve["sequence"]

    incompatible = graph.model_dump(mode="json")
    incompatible["edges"][2]["target"] = "rejected"
    with pytest.raises(ApprovalReadError, match="approval decision: default"):
        compile_definition(ApprovalGraph.model_validate(incompatible), settings)
