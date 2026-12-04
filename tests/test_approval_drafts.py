import os
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from xml.etree.ElementTree import SubElement, fromstring, tostring
from json import dumps
import pytest

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.wkf.drafts import DraftConflict, Drafts, UpdateDraft
from dybot.wkf.canvas import apply_canvas_layout, canvas_xml, cell_id, edge_label, parse_condition_label
from dybot.wkf.odoo import ApprovalReadError, INTERFACE_FIELDS, PublishAccount, ReadSettings, _format_domain, _validate_target_fields, _validate_wire_definition, read_inputs
from dybot.wkf.graph import ApprovalGraph, simulate
from dybot.wkf.publication import compile_definition
from dybot.tools.catalog import Catalog
from dybot.runtime.store import Store


def test_condition_edges_support_combined_rules_for_simulation_and_publication():
    boolean_rule = {"field": "active", "operator": "eq", "value_type": "boolean", "value": False}
    assert edge_label({"id": "flag", "rule": boolean_rule}) == "active = false"
    assert parse_condition_label("active = false") == {
        "field": "active", "operator": "eq", "value": False, "value_type": "boolean", "unit": None,
    }
    for rule in (
        {"field": "active", "operator": "eq", "value_type": "boolean", "value": True, "unit": "flag"},
        {"field": "effective_date", "operator": "ge", "value_type": "date", "value": "2025-01-01", "unit": "day"},
        {"field": "submitted_at", "operator": "lt", "value_type": "datetime", "value": "2025-01-01 12:30:00", "unit": "minute"},
    ):
        assert parse_condition_label(edge_label({"id": "typed", "rule": rule})) == rule
    assert parse_condition_label("amount >= 1.25e3") == {
        "field": "amount", "operator": "ge", "value": "1.25e3", "value_type": "number", "unit": None,
    }
    assert parse_condition_label('amount >= 1000 or (active = true and state = "urgent")') == {
        "kind": "group", "logic": "or", "conditions": [
            {"field": "amount", "operator": "ge", "value": "1000", "value_type": "number", "unit": None},
            {"kind": "group", "logic": "and", "conditions": [
                {"field": "active", "operator": "eq", "value": True, "value_type": "boolean", "unit": None},
                {"field": "state", "operator": "eq", "value": "urgent", "value_type": "text", "unit": None},
            ]},
        ],
    }

    graph = ApprovalGraph.model_validate({
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "approved"},
        ],
        "edges": [
            {"id": "enter", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule_logic": "or", "rule": {"field": "amount", "operator": "ge", "value": "10000"},
             "additional_rules": [{"field": "state", "operator": "eq", "value_type": "text", "value": "urgent"}]},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
        ],
    })

    result = simulate(graph, {"amount": "500", "state": "urgent"}, {})
    assert result.status == "approved"
    assert [check.matched for check in result.branches[0].checks] == [False, True]

    definition = compile_definition(graph, ReadSettings(
        fields={"amount": "amount_total", "state": "state"}, roles={},
    ))
    match_route = next(route for route in definition["transitions"] if route["edge_ids"] == ["enter", "match"])
    assert match_route["domain"] == ["|", ["amount_total", ">=", 10000], ["state", "=", "urgent"]]
    canvas = fromstring(canvas_xml(graph.model_dump(mode="json")))
    assert canvas.find('diagram/mxGraphModel/root/mxCell[@edge="1"][@value=\'amount >= 10000 OR state = "urgent"\']') is not None
    editable_canvas = fromstring(canvas_xml(graph.model_dump(mode="json"), movable=True))
    editable_edge = editable_canvas.find(f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    editable_edge.set("value", "amount >= 10000 AND state = urgent")
    updated = apply_canvas_layout(graph.model_dump(mode="json"), tostring(editable_canvas, encoding="unicode"))
    assert updated["edges"][1]["rule_logic"] == "and"
    assert updated["edges"][1]["additional_rules"][0]["field"] == "state"

    and_graph_data = graph.model_dump(mode="json")
    next(edge for edge in and_graph_data["edges"] if edge["id"] == "match")["rule_logic"] = "and"
    and_graph = ApprovalGraph.model_validate(and_graph_data)
    assert simulate(and_graph, {"amount": "10000", "state": "urgent"}, {}).edge_ids[-1] == "match"
    assert simulate(and_graph, {"amount": "10000", "state": "draft"}, {}).edge_ids[-1] == "fallback"
    and_definition = compile_definition(and_graph, ReadSettings(
        fields={"amount": "amount_total", "state": "state"}, roles={},
    ))
    and_route = next(route for route in and_definition["transitions"] if route["edge_ids"] == ["enter", "match"])
    assert and_route["domain"] == ["&", ["amount_total", ">=", 10000], ["state", "=", "urgent"]]

    nested_data = graph.model_dump(mode="json")
    nested_edge = next(edge for edge in nested_data["edges"] if edge["id"] == "match")
    nested_edge.pop("rule")
    nested_edge.pop("additional_rules")
    nested_edge["rule_group"] = {
        "kind": "group", "logic": "or", "conditions": [
            {"field": "amount", "field_label": "Order AND Tax", "operator": "ge", "value": "10000"},
            {"kind": "group", "logic": "and", "conditions": [
                {"field": "state", "field_label": "Current State", "operator": "eq", "value_type": "text", "value": "urgent"},
                {"field": "status", "operator": "eq", "value_type": "text", "value": "open"},
            ]},
        ],
    }
    nested_graph = ApprovalGraph.model_validate(nested_data)
    nested_result = simulate(nested_graph, {"amount": "500", "state": "urgent", "status": "open"}, {})
    assert nested_result.edge_ids[-1] == "match"
    nested_canvas = fromstring(canvas_xml(nested_graph.model_dump(mode="json"), movable=True))
    nested_cell = nested_canvas.find(f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    assert nested_cell.get("value") == '"Order AND Tax" >= 10000 OR (Current State = "urgent" AND status = "open")'
    nested_cell.set("value", '"Order AND Tax" >= 500 OR (Current State = "urgent \\\"special\\\" AND (critical)" AND status = "open")')
    nested_updated = apply_canvas_layout(nested_graph.model_dump(mode="json"), tostring(nested_canvas, encoding="unicode"))
    updated_expression = nested_updated["edges"][1]["rule_group"]
    assert updated_expression["conditions"][0]["value"] == "500"
    assert updated_expression["conditions"][0]["field"] == "amount"
    assert updated_expression["conditions"][1]["logic"] == "and"
    assert updated_expression["conditions"][1]["conditions"][0]["value"] == 'urgent "special" AND (critical)'
    nested_definition = compile_definition(nested_graph, ReadSettings(
        fields={"amount": "amount_total", "state": "state", "status": "status"}, roles={},
    ))
    nested_route = next(route for route in nested_definition["transitions"] if route["edge_ids"] == ["enter", "match"])
    assert nested_route["domain"] == [
        "|", ["amount_total", ">=", 10000], "&", ["state", "=", "urgent"], ["status", "=", "open"],
    ]


def test_condition_groups_short_circuit_unknown_fields_and_priorities():
    def graph_for(expression):
        return ApprovalGraph.model_validate({
            "schema_version": 1,
            "nodes": [
                {"id": "start", "kind": "start"},
                {"id": "condition", "kind": "condition"},
                {"id": "yes", "kind": "approved"},
                {"id": "no", "kind": "rejected"},
            ],
            "edges": [
                {"id": "enter", "source": "start", "target": "condition"},
                {"id": "match", "source": "condition", "target": "yes", "priority": 1,
                 "rule_group": expression},
                {"id": "fallback", "source": "condition", "target": "no", "default": True},
            ],
        })

    or_graph = graph_for({
        "kind": "group", "logic": "or", "conditions": [
            {"field": "enabled", "operator": "eq", "value_type": "boolean", "value": True},
            {"field": "missing", "operator": "eq", "value_type": "text", "value": "yes"},
        ],
    })
    assert simulate(or_graph, {"enabled": True}, {}).edge_ids[-1] == "match"
    invalid_or_graph = graph_for({
        "kind": "group", "logic": "or", "conditions": [
            {"field": "enabled", "operator": "eq", "value_type": "boolean", "value": True},
            {"field": "amount", "operator": "ge", "value": "100"},
        ],
    })
    assert simulate(invalid_or_graph, {"enabled": True, "amount": "unknown"}, {}).edge_ids[-1] == "match"

    and_graph = graph_for({
        "kind": "group", "logic": "and", "conditions": [
            {"field": "amount", "operator": "lt", "value": "100"},
            {"field": "missing", "operator": "eq", "value_type": "text", "value": "yes"},
        ],
    })
    assert simulate(and_graph, {"amount": 100}, {}).edge_ids[-1] == "fallback"
    invalid_and_graph = graph_for({
        "kind": "group", "logic": "and", "conditions": [
            {"field": "amount", "operator": "lt", "value": "100"},
            {"field": "enabled", "operator": "eq", "value_type": "boolean", "value": True},
        ],
    })
    assert simulate(invalid_and_graph, {"amount": 100, "enabled": "yes"}, {}).edge_ids[-1] == "fallback"

    unresolved_graph = graph_for({
        "kind": "group", "logic": "or", "conditions": [
            {"field": "missing", "operator": "eq", "value_type": "text", "value": "yes"},
            {"field": "enabled", "operator": "eq", "value_type": "boolean", "value": True},
        ],
    })
    unresolved = simulate(unresolved_graph, {"enabled": False}, {})
    assert unresolved.status == "missing_fields"
    assert unresolved.missing_fields == ["missing"]

    priority_data = unresolved_graph.model_dump(mode="json")
    priority_data["edges"].insert(2, {
        "id": "lower-priority", "source": "condition", "target": "yes", "priority": 2,
        "rule": {"field": "enabled", "operator": "eq", "value_type": "boolean", "value": False},
    })
    priority_graph = ApprovalGraph.model_validate(priority_data)
    blocked = simulate(priority_graph, {"enabled": False}, {})
    assert blocked.status == "missing_fields"
    assert blocked.missing_fields == ["missing"]


def test_odoo_publication_validates_prefix_domains_and_all_leaf_fields():
    domain = ["|", ["amount_total", ">=", 10000], "&", ["state", "=", "urgent"], ["status", "=", "open"]]
    assert _format_domain(domain) == repr([
        "|", ("amount_total", ">=", 10000), "&", ("state", "=", "urgent"), ("status", "=", "open"),
    ])
    definition = {
        "activities": [
            {"id": "start", "type_code": "wkf_activity_start"},
            {"id": "done", "type_code": "wkf_activity_done"},
        ],
        "transitions": [{"from_activity": "start", "to_activity": "done", "signal": False,
                         "sequence": 10, "domain": domain}],
    }
    assert set(_validate_wire_definition(definition)) == {"start", "done"}
    fields = {name: {"store": True, "type": "char"} for name in INTERFACE_FIELDS}
    fields.update({
        "amount_total": {"store": True, "type": "float"},
        "state": {"store": True, "type": "selection"},
        "status": {"store": True, "type": "selection"},
    })

    def execute(model, method, args, options):
        assert (model, method, args, options) == (
            "purchase.order", "fields_get", [], {"attributes": ["type", "store"]},
        )
        return fields

    _validate_target_fields(execute, "purchase.order", [{"domain": domain}])
    fields["partner_id"] = {"store": True, "type": "many2one"}
    _validate_target_fields(execute, "purchase.order", [{"domain": [["partner_id", "=", 7]]}])
    _validate_target_fields(execute, "purchase.order", [{"domain": [["partner_id", "=", False]]}])
    with pytest.raises(ApprovalReadError, match="Unsupported approval field"):
        _validate_target_fields(execute, "purchase.order", [{"domain": [["partner_id", ">", 7]]}])
    with pytest.raises(ApprovalReadError, match="Invalid approval domain expression"):
        _format_domain(["|", ["amount_total", ">=", 10000]])


def test_odoo_dry_run_reads_every_nested_condition_field(monkeypatch):
    graph = ApprovalGraph.model_validate({
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "approved"},
        ],
        "edges": [
            {"id": "enter", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule_group": {"kind": "group", "logic": "or", "conditions": [
                 {"field": "amount", "operator": "ge", "value": "10000"},
                 {"kind": "group", "logic": "and", "conditions": [
                     {"field": "state", "value_type": "text", "operator": "eq", "value": "urgent"},
                     {"field": "status", "value_type": "text", "operator": "eq", "value": "open"},
                 ]},
             ]}},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
        ],
    })
    calls = []

    def read(model, ids, fields):
        calls.append((model, ids, fields))
        return [{"id": 42, "amount_total": 500, "state": "urgent", "status": "open"}]

    @contextmanager
    def connection(environment):
        yield 1, read

    monkeypatch.setattr("dybot.wkf.odoo.odoo_connection", connection)
    settings = ReadSettings(fields={
        "amount": "amount_total", "state": "state", "status": "status",
    })
    values, groups = read_inputs(object(), "purchase.order", 42, graph, settings)
    assert calls == [("purchase.order", [42], ["amount_total", "state", "status"])]
    assert groups == {}
    assert simulate(graph, values, {}).edge_ids[-1] == "match"


def test_odoo_dry_run_normalizes_many2one_values_to_record_ids(monkeypatch):
    graph = ApprovalGraph.model_validate({
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "approved"},
        ],
        "edges": [
            {"id": "enter", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule": {"field": "supplier", "operator": "eq", "value": "7"}},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
        ],
    })

    @contextmanager
    def connection(environment):
        yield 1, lambda model, ids, fields: [{"id": 42, "partner_id": [7, "Vendor"]}]

    monkeypatch.setattr("dybot.wkf.odoo.odoo_connection", connection)
    values, _ = read_inputs(
        object(), "purchase.order", 42, graph, ReadSettings(fields={"supplier": "partner_id"}),
    )
    assert values == {"supplier": 7}
    assert simulate(graph, values, {}).edge_ids[-1] == "match"


def test_many2one_condition_uses_record_ids_and_only_equality_operators():
    graph = ApprovalGraph.model_validate({
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "approved"},
        ],
        "edges": [
            {"id": "enter", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule": {"field": "supplier", "value_type": "many2one", "operator": "eq", "value": "7"}},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
        ],
    })
    settings = ReadSettings(
        fields={"supplier": "partner_id"}, field_types={"supplier": "many2one"},
    )

    assert simulate(graph, {"supplier": 7}, {}).edge_ids[-1] == "match"
    assert compile_definition(graph, settings)["transitions"][0]["domain"] == [
        ["partner_id", "=", 7],
    ]
    empty_relation_graph = graph.model_copy(update={"edges": (
        graph.edges[0], graph.edges[1].model_copy(update={"rule": graph.edges[1].rule.model_copy(
            update={"value": False})}), graph.edges[2],
    )})
    assert simulate(empty_relation_graph, {"supplier": False}, {}).edge_ids[-1] == "match"
    assert compile_definition(empty_relation_graph, settings)["transitions"][0]["domain"] == [
        ["partner_id", "=", False],
    ]
    invalid_graph = graph.model_copy(update={"edges": (
        graph.edges[0], graph.edges[1].model_copy(update={"rule": graph.edges[1].rule.model_copy(
            update={"operator": "gt"})}), graph.edges[2],
    )})
    with pytest.raises(ApprovalReadError, match="Unsupported many2one ordering"):
        compile_definition(invalid_graph, settings)


def test_incomplete_draft_is_recoverable_and_execution_checks_its_revision(tmp_path, monkeypatch):
    from dybot.wkf.drafts import CreateDraft, DryRun, PublishDraft
    from dybot.wkf.odoo import ApprovalReadError
    import pytest

    url = f"sqlite:///{tmp_path / 'incomplete.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    drafts = Drafts(store.engine)
    store.add_user("editor", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "a", "reader", "PASSWORD")
    store.grant_environment("editor", "a")
    drafts.grant("editor", "a", "edit")
    drafts.grant_publication("editor", "a", True)
    graph = {"schema_version": 1, "nodes": [
        {"id": "start", "kind": "start"}, {"id": "review", "label": "财务审批", "kind": "approval", "assignee_ref": "finance"},
        {"id": "end", "kind": "approved"}, {"id": "reject", "kind": "rejected"}],
        "edges": [{"id": "enter", "source": "start", "target": "review"},
                  {"id": "yes", "source": "review", "target": "end", "decision": "approve"},
                  {"id": "no", "source": "review", "target": "reject", "decision": "reject"}]}
    original = drafts.create("editor", "a", CreateDraft(name="采购", model_name="purchase.order", graph=graph, request_id="create"))
    identifier = original["id"]
    graph["edges"].pop()
    graph["nodes"][1]["label"] = "财务经理审批"
    edit = UpdateDraft(graph=graph, expected_revision=1, request_id="save")
    saved = drafts.save("editor", identifier, edit)
    assert drafts.save("editor", identifier, edit) == saved
    reread = Drafts(Store(url).engine).get("editor", identifier)
    assert reread["revision"] == 2 and reread["graph"]["nodes"][1]["label"] == "财务经理审批"
    assert any(item["node_id"] == "review" and "驳回" in item["message"] for item in reread["issues"])
    with pytest.raises(ApprovalReadError, match="review"):
        drafts.dry_run("editor", identifier, 2, DryRun())
    with pytest.raises(ApprovalReadError, match="review"):
        drafts.publish("editor", identifier, PublishDraft(revision=2, expected_active_revision=0, request_id="publish"))
    assert drafts.get("editor", identifier, 1)["graph"]["nodes"][1]["label"] == "财务审批"
    assert drafts.dry_run("editor", identifier, 1, DryRun())["status"] == "empty_approval_group"


def test_workbench_and_mcp_share_authorized_immutable_revisions(tmp_path, monkeypatch):
    monkeypatch.setenv("DYBOT_APPROVAL_CANVAS", str(tmp_path / "no-canvas"))
    url = os.getenv("DYBOT_APPROVAL_TEST_DATABASE_URL", f"sqlite:///{tmp_path / 'approval.db'}")
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    service = Drafts(store.engine)
    for env in ("a", "b"):
        store.add_environment(env, env, "https://odoo.example", env, "reader", "ODOO_PASSWORD")
    Catalog(store.engine).bind("check-b", "environment-check", "b")
    for user, level in (("editor", "edit"), ("second", "edit"), ("reader", "read")):
        store.add_user(user, "test-password")
        store.grant_environment(user, "a")
        service.grant(user, "a", level)
    store.grant_environment("editor", "b")

    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start", "position": {"x": 80, "y": 120}},
            {"id": "end", "kind": "approved"},
        ],
        "edges": [{"id": "finish", "source": "start", "target": "end"}],
    }
    create = {"name": "Purchase", "model_name": "purchase.order", "request_id": "create", "graph": graph}
    with TestClient(create_app(store), base_url="https://testserver") as web:
        def login(username):
            result = web.post("/api/session", json={"username": username, "password": "test-password"})
            return {"X-CSRF-Token": result.json()["csrf_token"]}

        token, _ = store.issue("editor", "mcp")

        def call(name, arguments, path="/mcp"):
            return web.post(path, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }).json()["result"]

        arguments = {"environment_id": "a", "data": create}
        created = call("workflow_create_draft", arguments)
        assert not created["isError"], created
        original = created["structuredContent"]
        identifier = original["id"]
        assert original["edit_path"] == f"/?workflow={identifier}"
        assert call("workflow_get", {"workflow_id": identifier}, "/mcp?binding_id=check-b")["isError"]
        assert call("workflow_create_draft", arguments, "/mcp?binding_id=check-b")["isError"]
        auth = login("editor")
        assert web.get("/api/environments/b/workflows").status_code == 404
        assert web.get("/api/environments/a/workflows").json()[0]["id"] == identifier
        assert web.post("/api/environments/a/workflows", json=create).status_code == 403
        path = f"/api/workflows/{identifier}"

        barrier = Barrier(2)

        def save(username):
            revised = {**graph, "nodes": [graph["nodes"][0], {"id": "end", "kind": "rejected"}]}
            data = UpdateDraft(request_id="concurrent", graph=revised, expected_revision=1)
            barrier.wait(timeout=5)
            try:
                return service.save(username, identifier, data)
            except DraftConflict as exc:
                return exc.current_revision

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(save, ("editor", "second")))
        assert 2 in results
        winner = next(result for result in results if isinstance(result, dict))
        assert winner["revision"] == 2
        retry = {"graph": winner["graph"], "request_id": "concurrent", "expected_revision": 1}
        assert web.post(path + "/draft", headers=login(winner["username"]), json=retry).json() == winner
        assert call("workflow_create_draft", arguments)["structuredContent"] == original
        auth = login("editor")
        assert web.post(path + "/draft", headers=auth,
                        json={**retry, "request_id": "stale"}).json()["current_revision"] == 2
        auth = login("reader")
        assert web.get(path).json()["revision"] == 2
        assert web.post(path + "/draft", headers=auth, json=retry).status_code == 403
        assert web.post(path + "/dry-run?revision=1", headers=auth, json={}).json()["status"] == "approved"
        assert call("workflow_dry_run", {
            "workflow_id": identifier, "revision": 2, "data": {},
        })["structuredContent"]["status"] == "rejected"
        selection = {"edge_ids": ["finish"], "expected_revision": 2}
        assert web.post(path + "/selections", headers=auth, json=selection).status_code == 403
        auth = login("second")
        other = web.post(path + "/selections", headers=auth, json=selection).json()
        assert call("workflow_get", {
            "workflow_id": identifier, "selection_id": other["selection_id"],
        })["isError"]
        auth = login("editor")
        created_selection = web.post(path + "/selections", headers=auth, json=selection)
        assert created_selection.status_code == 201
        selected = {"workflow_id": identifier, "selection_id": created_selection.json()["selection_id"]}
        context = call("workflow_get", selected)["structuredContent"]
        assert context["revision"] == 2
        assert context["nodes"] == []
        assert [edge["id"] for edge in context["edges"]] == ["finish"]
        assert call("workflow_get", selected, "/mcp?binding_id=check-b")["isError"]
        patch = {
            "expected_revision": 2, "request_id": "selection-edit", "selection_id": selected["selection_id"],
            "changes": [{"operation": "put_node", "node": {"id": "end", "kind": "approved"}}],
        }
        outside = call("workflow_update_draft", {"workflow_id": identifier, "data": patch})
        assert outside["isError"]
        assert "outside the selection: end" in outside["content"][0]["text"]
        assert web.get(path).json()["revision"] == 2
        patch["changes"] = [
            {"operation": "put_node", "node": {"id": "new-end", "kind": "approved"}},
            {"operation": "put_edge", "edge": {"id": "finish", "source": "start", "target": "new-end"}},
        ]
        invalid = call("workflow_update_draft", {"workflow_id": identifier, "data": patch})
        assert invalid["isError"]
        assert web.get(path).json()["revision"] == 2
        # Select both the edge and the old end before replacing that end.
        expanded = web.post(path + "/selections", headers=auth, json={
            **selection, "node_ids": ["end"],
        }).json()
        patch["selection_id"] = expanded["selection_id"]
        patch["changes"].append({"operation": "remove_node", "id": "end"})
        arguments = {"workflow_id": identifier, "data": patch}
        saved = call("workflow_update_draft", arguments)["structuredContent"]
        assert saved["revision"] == 3
        assert call("workflow_update_draft", arguments)["structuredContent"] == saved
        assert call("workflow_update_draft", {"workflow_id": identifier,
                    "data": {**patch, "request_id": "stale-selection"}})["isError"]
        assert web.get(path + "?revision=2").json()["graph"]["edges"][0]["target"] == "end"
        assert web.get(path).json()["graph"]["edges"][0]["target"] == "new-end"
        assert saved["graph"]["nodes"][0]["position"] == {"x": 80, "y": 120}
        restore = {"source_revision": 2, "expected_revision": 3, "request_id": "restore-two"}
        assert [row["revision"] for row in web.get(path + "/revisions").json()] == [3, 2, 1]
        assert web.post(path + "/restore", headers=auth,
                        json={**restore, "expected_revision": 2}).status_code == 409
        reader_auth = login("reader")
        assert web.get(path + "/revisions").status_code == 200
        assert web.post(path + "/restore", headers=reader_auth, json=restore).status_code == 403
        auth = login("editor")
        restored = web.post(path + "/restore", headers=auth, json=restore)
        assert restored.status_code == 200
        assert restored.json()["revision"] == 4
        assert web.post(path + "/restore", headers=auth, json=restore).json() == restored.json()
        assert web.get(path + "?revision=3").json()["graph"] == saved["graph"]
        assert web.get(path + "?revision=2").json()["graph"] == restored.json()["graph"]
        moved_graph = restored.json()["graph"]
        moved_graph["nodes"][0]["position"] = {"x": -15.5, "y": 42}
        moved = web.post(path + "/draft", headers=auth, json={
            "graph": moved_graph, "expected_revision": 4, "request_id": "move-node",
        })
        assert moved.status_code == 200
        assert web.get(path).json()["graph"] == moved_graph
        assert web.get(path + "?revision=4").json()["graph"]["nodes"][0]["position"] == {"x": 80, "y": 120}
        for revision, status in ((2, "rejected"), (3, "approved"), (4, "rejected"), (5, "rejected")):
            response = web.post(path + f"/dry-run?revision={revision}", headers=auth, json={})
            assert response.json()["status"] == status
        auth = login("reader")
        service.grant("reader", "a", "none")
        assert web.get(path).status_code == 404


def test_canvas_projects_saved_revision_and_checks_live_access(tmp_path, monkeypatch):
    assets = tmp_path / "canvas"
    shell = assets / "shell"
    shell.mkdir(parents=True)
    (shell / "index.html").write_text("<script>window.__MCP_CONFIG__={{CONFIG_JSON}};</script>")
    (shell / "shell.js").touch()
    (assets / "drawio").mkdir()
    (assets / "drawio" / "index.html").touch()
    monkeypatch.setenv("DYBOT_APPROVAL_CANVAS", str(assets))
    url = f"sqlite:///{tmp_path / 'canvas.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    store.add_environment("a", "a", "https://odoo.example", "a", "reader", "ODOO_PASSWORD")
    store.grant_environment("editor", "a")
    service = Drafts(store.engine)
    service.grant("editor", "a", "edit")

    with TestClient(create_app(store), base_url="https://testserver") as web:
        session = web.post("/api/session", json={"username": "editor", "password": "test-password"})
        headers = {"X-CSRF-Token": session.json()["csrf_token"]}
        created = web.post("/api/environments/a/workflows", headers=headers, json={
            "name": "Preview", "model_name": "purchase.order", "request_id": "preview",
            "graph": {
                "schema_version": 1,
                "nodes": [{"id": "0<&", "kind": "start", "position": {"x": 80, "y": 120}},
                          {"id": "1", "kind": "approved"}],
                "edges": [{"id": "edge", "source": "0<&", "target": "1"}],
            },
        }).json()
        canvas = created["canvas_path"]
        assert '"/drawio/index.html?offline=1"' in web.get(canvas).text
        assert web.get("/shell/shell.js").status_code == 200
        assert web.get("/drawio/index.html").status_code == 200
        state = web.get(canvas + "/state")
        assert state.headers["cache-control"] == "private, no-store"
        first, second, link = fromstring(state.json()["xml"]).findall(".//mxCell")[2:]
        assert first.get("value") == "0<& (start)"
        assert first.find("mxGeometry").get("x") == "80.0"
        assert link.get("source") == first.get("id") and link.get("target") == second.get("id")
        assert web.post(canvas + "/state", headers=headers, json={}).status_code == 405
        layout = "/approval-layout/" + created["id"] + "/state"
        edit_headers = {"X-Drawio-Token": session.json()["csrf_token"]}
        assert "movable=1" in web.get(layout).json()["xml"]
        xml = web.get(layout).json()["xml"].replace('x="80.0"', 'x="150"')
        payload = {"xml": xml, "baseVersion": 1, "stateId": created["id"]}
        assert web.post(layout, json=payload).status_code == 403
        changed_edge = xml.replace(f'target="{second.get("id")}"', 'target="node-missing"')
        assert web.post(layout, headers=edit_headers, json={**payload, "xml": changed_edge}).status_code == 422
        renamed_edge = xml.replace('value="edge"', 'value="改线"')
        assert web.post(layout, headers=edit_headers, json={**payload, "xml": renamed_edge}).status_code == 422
        xml = xml.replace('value="1 (approved)"', 'value="财务 &amp; 确认"')
        payload["xml"] = xml
        assert web.post(layout, headers=edit_headers, json=payload).json() == {"version": 2}
        assert web.post(layout, headers=edit_headers, json=payload).json() == {"version": 2}
        stale = {**payload, "xml": xml.replace('x="150"', 'x="160"')}
        assert web.post(layout, headers=edit_headers, json=stale).json()["current_revision"] == 2
        current = web.get("/api/workflows/" + created["id"]).json()
        assert current["graph"]["nodes"][0]["position"] == {"x": 150, "y": 120}
        assert current["graph"]["nodes"][1]["label"] == "财务 & 确认"
        assert current["graph"]["edges"] == created["graph"]["edges"]
        assert web.get(canvas + "/state").json()["xml"] == state.json()["xml"]
        service.grant("editor", "a", "read")
        assert web.post(layout, headers=edit_headers, json=payload).status_code == 403
        service.grant("editor", "a", "none")
        for endpoint in (canvas, canvas + "/state", canvas + "/history"):
            assert web.get(endpoint).status_code == 404
        web.cookies.clear()
        assert web.get(canvas + "/state").status_code == 401


def test_canvas_route_uses_registered_many2one_types_when_saving_conditions(tmp_path, monkeypatch):
    assets = tmp_path / "canvas"
    shell = assets / "shell"
    shell.mkdir(parents=True)
    (shell / "index.html").write_text("<script>window.__MCP_CONFIG__={{CONFIG_JSON}};</script>")
    (shell / "shell.js").touch()
    (assets / "drawio").mkdir()
    (assets / "drawio" / "index.html").touch()
    monkeypatch.setenv("DYBOT_APPROVAL_CANVAS", str(assets))
    url = f"sqlite:///{tmp_path / 'canvas-many2one.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    store.add_environment("a", "a", "https://odoo.example", "a", "reader", "ODOO_PASSWORD")
    store.grant_environment("editor", "a")
    service = Drafts(store.engine)
    service.grant("editor", "a", "edit")
    service.register_read_contract("a", "purchase.order", ReadSettings(
        fields={"supplier": "partner_id"}, field_types={"supplier": "many2one"},
    ))

    with TestClient(create_app(store), base_url="https://testserver") as web:
        session = web.post("/api/session", json={"username": "editor", "password": "test-password"}).json()
        created = web.post("/api/environments/a/workflows", headers={"X-CSRF-Token": session["csrf_token"]}, json={
            "name": "Related condition", "model_name": "purchase.order", "request_id": "related-condition",
            "graph": {"schema_version": 1, "nodes": [
                {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
                {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "rejected"},
            ], "edges": [
                {"id": "begin", "source": "start", "target": "condition"},
                {"id": "fallback", "source": "condition", "target": "no", "default": True},
            ]},
        }).json()
        layout = "/approval-layout/" + created["id"] + "/state"
        document = fromstring(web.get(layout).json()["xml"])
        root = document.find("diagram/mxGraphModel/root")
        SubElement(root, "mxCell", id="mx-related", parent="1", edge="1",
                   source=cell_id("node", "condition"), target=cell_id("node", "yes"),
                   value="supplier = false")
        response = web.post(layout, headers={"X-Drawio-Token": session["csrf_token"]}, json={
            "xml": tostring(document, encoding="unicode"), "baseVersion": 1, "stateId": created["id"],
        })

        assert response.json() == {"version": 2}
        saved = web.get("/api/workflows/" + created["id"]).json()
        condition = next(edge for edge in saved["graph"]["edges"] if edge["id"] == "drawio-mx-related")
        assert condition["rule"]["field"] == "supplier"
        assert condition["rule"]["value_type"] == "many2one"
        assert condition["rule"]["value"] is False


def test_canvas_layout_translates_native_deletions_to_wkf_graph():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "review", "kind": "approval", "assignee_ref": "approvers"},
            {"id": "done", "kind": "approved"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "review"},
            {"id": "finish", "source": "review", "target": "done", "decision": "approve"},
        ],
    }
    xml = canvas_xml(graph, movable=True)
    document = fromstring(xml)
    root = document.find("diagram/mxGraphModel/root")
    root.remove(next(cell for cell in root if cell.get("id") == "edge-" + "ZmluaXNo"))
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    assert [edge["id"] for edge in updated["edges"]] == ["begin"]


def test_canvas_layout_translates_simple_native_connection():
    graph = {
        "schema_version": 1,
        "nodes": [{"id": "start", "kind": "start"}, {"id": "done", "kind": "approved"}],
        "edges": [],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-new", parent="1", edge="1",
               source="node-c3RhcnQ", target="node-ZG9uZQ", value="")
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    assert updated["edges"][0]["source"] == "start"


def test_canvas_layout_assigns_missing_approval_decision_to_new_connection():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "approval", "kind": "approval", "assignee_ref": "approvers"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "rejected"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "approval"},
            {"id": "reject", "source": "approval", "target": "no", "decision": "reject"},
        ],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-approve", parent="1", edge="1",
               source=cell_id("node", "approval"), target=cell_id("node", "yes"), value="")
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    approval = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-approve")
    assert approval["decision"] == "approve"


def test_canvas_layout_recognizes_the_chinese_default_condition_label():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
            {"id": "done", "kind": "rejected"},
        ],
        "edges": [{"id": "begin", "source": "start", "target": "condition"}],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-default", parent="1", edge="1",
               source=cell_id("node", "condition"), target=cell_id("node", "done"),
               value=edge_label({"default": True}))

    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    default_edge = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-default")
    assert default_edge["default"] is True


def test_canvas_layout_parses_new_condition_connection_labels():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "rejected"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "condition"},
            {"id": "default", "source": "condition", "target": "no", "default": True},
        ],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-rule", parent="1", edge="1",
               source=cell_id("node", "condition"), target=cell_id("node", "yes"),
               value='amount >= 1000 AND state = "urgent"')
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    condition = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-rule")
    assert condition["priority"] == 1
    assert condition["rule"]["field"] == "amount"
    assert condition["rule_logic"] == "and"
    assert condition["additional_rules"][0]["field"] == "state"

    nested = fromstring(canvas_xml(graph, movable=True))
    nested_root = nested.find("diagram/mxGraphModel/root")
    SubElement(nested_root, "mxCell", id="mx-nested", parent="1", edge="1",
               source=cell_id("node", "condition"), target=cell_id("node", "yes"),
               value='amount >= 1000 OR (state = "urgent" AND active = true)')
    updated = apply_canvas_layout(graph, tostring(nested, encoding="unicode"))
    nested_edge = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-nested")
    assert nested_edge["rule_group"]["logic"] == "or"
    assert nested_edge["rule_group"]["conditions"][1]["logic"] == "and"


def test_canvas_layout_resolves_registered_model_field_aliases():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "rejected"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "condition"},
            {"id": "default", "source": "condition", "target": "no", "default": True},
        ],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-alias", parent="1", edge="1",
               source=cell_id("node", "condition"), target=cell_id("node", "yes"),
               value="total >= 1000")
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"), {"total": "amount_total"})
    condition = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-alias")
    assert condition["rule"]["field"] == "total"


def test_canvas_layout_preserves_registered_many2one_condition_types():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "rejected"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "condition"},
            {"id": "default", "source": "condition", "target": "no", "default": True},
        ],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    SubElement(root, "mxCell", id="mx-related", parent="1", edge="1",
               source=cell_id("node", "condition"), target=cell_id("node", "yes"),
               value="supplier = false")

    updated = apply_canvas_layout(
        graph, tostring(document, encoding="unicode"), {"supplier": "partner_id"},
        {"supplier": "many2one"},
    )
    condition = next(edge for edge in updated["edges"] if edge["id"] == "drawio-mx-related")
    assert condition["rule"]["field"] == "supplier"
    assert condition["rule"]["value_type"] == "many2one"
    assert condition["rule"]["value"] is False
    related_id = parse_condition_label("partner_id = 7", {"partner_id": "supplier"},
                                       {"supplier": "many2one"})
    assert related_id["value_type"] == "many2one"
    assert related_id["value"] == "7"
    with pytest.raises(ValueError, match="only equality operators"):
        parse_condition_label("partner_id > 7", {"partner_id": "supplier"},
                              {"supplier": "many2one"})


def test_canvas_layout_reconnects_existing_edges_and_preserves_condition_groups():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "condition", "kind": "condition"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "rejected"},
            {"id": "second-condition", "kind": "condition"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule_group": {"kind": "group", "logic": "or", "conditions": [
                 {"field": "amount", "operator": "ge", "value": "1000"},
                 {"kind": "group", "logic": "and", "conditions": [
                     {"field": "state", "operator": "eq", "value_type": "text", "value": "urgent"},
                     {"field": "active", "operator": "eq", "value_type": "boolean", "value": True},
                 ]},
             ]}},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
            {"id": "second-fallback", "source": "second-condition", "target": "no", "default": True},
        ],
    }
    document = fromstring(canvas_xml(graph, movable=True))
    root = document.find("diagram/mxGraphModel/root")
    match = root.find(f"mxCell[@id='{cell_id('edge', 'match')}']")
    match.set("target", cell_id("node", "no"))
    updated = apply_canvas_layout(graph, tostring(document, encoding="unicode"))
    updated_match = next(edge for edge in updated["edges"] if edge["id"] == "match")
    assert updated_match["target"] == "no"
    assert updated_match["rule_group"] == graph["edges"][1]["rule_group"]

    moved = fromstring(canvas_xml(graph, movable=True))
    moved_match = moved.find(f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    moved_match.set("source", cell_id("node", "second-condition"))
    updated = apply_canvas_layout(graph, tostring(moved, encoding="unicode"))
    updated_match = next(edge for edge in updated["edges"] if edge["id"] == "match")
    assert updated_match["source"] == "second-condition"
    assert updated_match["priority"] == 1
    assert updated_match["rule_group"] == graph["edges"][1]["rule_group"]

    invalid = fromstring(canvas_xml(graph, movable=True))
    invalid_match = invalid.find(f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    invalid_match.set("target", "node-missing")
    with pytest.raises(ValueError, match="unsupported source or target"):
        apply_canvas_layout(graph, tostring(invalid, encoding="unicode"))


def test_canvas_layout_rejects_reconnections_that_exceed_wkf_exits():
    graph = {
        "schema_version": 1,
        "nodes": [
            {"id": "start", "kind": "start"},
            {"id": "condition", "kind": "condition"},
            {"id": "review", "kind": "approval", "assignee_ref": "approvers"},
            {"id": "yes", "kind": "approved"},
            {"id": "no", "kind": "rejected"},
        ],
        "edges": [
            {"id": "begin", "source": "start", "target": "condition"},
            {"id": "match", "source": "condition", "target": "yes", "priority": 1,
             "rule": {"field": "amount", "operator": "ge", "value": "1000"}},
            {"id": "fallback", "source": "condition", "target": "no", "default": True},
            {"id": "approve", "source": "review", "target": "yes", "decision": "approve"},
            {"id": "reject", "source": "review", "target": "no", "decision": "reject"},
        ],
    }

    moved_to_start = fromstring(canvas_xml(graph, movable=True))
    start_edge = moved_to_start.find(
        f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    start_edge.set("source", cell_id("node", "start"))
    with pytest.raises(ValueError, match="Start and transition nodes can have only one exit"):
        apply_canvas_layout(graph, tostring(moved_to_start, encoding="unicode"))

    moved_to_full_approval = fromstring(canvas_xml(graph, movable=True))
    approval_edge = moved_to_full_approval.find(
        f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    approval_edge.set("source", cell_id("node", "review"))
    with pytest.raises(ValueError, match="Approval nodes can have only approve and reject exits"):
        apply_canvas_layout(graph, tostring(moved_to_full_approval, encoding="unicode"))

    moved_to_start_target = fromstring(canvas_xml(graph, movable=True))
    start_target_edge = moved_to_start_target.find(
        f"diagram/mxGraphModel/root/mxCell[@id='{cell_id('edge', 'match')}']")
    start_target_edge.set("target", cell_id("node", "start"))
    with pytest.raises(ValueError, match="unsupported source or target"):
        apply_canvas_layout(graph, tostring(moved_to_start_target, encoding="unicode"))


def test_record_dry_run_uses_registered_fields_and_static_odoo_roles(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'odoo-approval.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "head")
    store = Store(url)
    store.add_user("editor", "test-password")
    store.add_environment("a", "a", "https://odoo.example", "a", "reader", "ODOO_PASSWORD")
    store.grant_environment("editor", "a")
    drafts = Drafts(store.engine)
    drafts.grant("editor", "a", "edit")
    calls = []
    role_type = "static"

    @contextmanager
    def connect(environment):
        assert (environment.id, environment.database, environment.login) == ("a", "a", "reader")

        def read(model, ids, fields):
            calls.append((model, ids, fields))
            if model == "purchase.order":
                return [{"id": 42, "amount_total": 10000}]
            return [{"id": 7, "value_type": role_type, "employee_ids": [19]}]

        yield 5, read

    monkeypatch.setattr("dybot.wkf.odoo.odoo_connection", connect)
    with TestClient(create_app(store), base_url="https://testserver") as web:
        session = web.post("/api/session", json={"username": "editor", "password": "test-password"})
        headers = {"X-CSRF-Token": session.json()["csrf_token"]}
        created = web.post("/api/environments/a/workflows", headers=headers, json={
            "name": "Purchase", "model_name": "purchase.order", "request_id": "record-test",
            "graph": {
                "schema_version": 1,
                "nodes": [
                    {"id": "start", "kind": "start"}, {"id": "condition", "kind": "condition"},
                    {"id": "finance", "kind": "approval", "assignee_ref": "finance"},
                    {"id": "yes", "kind": "approved"}, {"id": "no", "kind": "rejected"},
                ],
                "edges": [
                    {"id": "begin", "source": "start", "target": "condition"},
                    {"id": "threshold", "source": "condition", "target": "finance", "priority": 1,
                     "rule": {"field": "amount", "operator": "ge", "value": "10000"}},
                    {"id": "fallback", "source": "condition", "target": "no", "default": True},
                    {"id": "accept", "source": "finance", "target": "yes", "decision": "approve"},
                    {"id": "refuse", "source": "finance", "target": "no", "decision": "reject"},
                ],
            },
        }).json()
        path = f'/api/workflows/{created["id"]}/dry-run?revision=1'
        check_path = f'/api/workflows/{created["id"]}/publication-check?revision=1'
        assert web.post(path, json={"record_id": 42}, headers=headers).status_code == 422
        assert web.get(check_path).status_code == 422
        assert calls == []
        drafts.register_read_contract("a", "purchase.order", ReadSettings(
            fields={"amount": "amount_total"}, roles={"finance": 7},
        ))
        catalog_path = "/api/environments/a/workflow-catalog"
        assert web.get(catalog_path).json() == {
            "environment_id": "a",
            "models": [{
                "model_name": "purchase.order",
                "fields": {"amount": "amount_total"},
                "field_types": {},
                "roles": {"finance": 7},
                "publication_configured": False,
            }],
        }
        assert web.get(catalog_path, params={"model_name": "sale.order"}).json()["models"] == []
        check = web.get(check_path)
        assert check.status_code == 422
        assert "approval decision: fallback" in check.json()["detail"]
        assert web.post(path, json={"record_id": 42, "values": {"amount": 1}}, headers=headers).status_code == 422
        assert calls == []
        result = web.post(path, json={"record_id": 42}, headers=headers).json()
        assert result["status"] == "pending_decision"
        assert result["edge_ids"] == ["begin", "threshold"]
        assert result["candidates"] == ["hr.employee:19"]
        assert result["source"] == {
            "type": "odoo", "environment_id": "a", "model_name": "purchase.order", "record_id": 42,
        }
        assert calls == [
            ("purchase.order", [42], ["amount_total"]),
            ("hrp.base.wkf.role", [7], ["value_type", "employee_ids"]),
        ]
        token, _ = store.issue("editor", "mcp")
        mcp_catalog = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 0, "method": "tools/call",
            "params": {"name": "workflow_catalog", "arguments": {"environment_id": "a"}},
        }).json()["result"]
        assert mcp_catalog["structuredContent"] == web.get(catalog_path).json()
        mcp_result = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "workflow_dry_run", "arguments": {
                "workflow_id": created["id"], "revision": 1, "data": {"record_id": 42},
            }},
        }).json()["result"]
        assert mcp_result["structuredContent"] == result
        compatible = created["graph"]
        next(edge for edge in compatible["edges"] if edge["id"] == "fallback")["target"] = "yes"
        saved = web.post(f'/api/workflows/{created["id"]}/draft', headers=headers, json={
            "expected_revision": 1, "request_id": "compatible-graph", "graph": compatible,
        })
        assert saved.status_code == 200
        compatible_check = check_path.replace("revision=1", "revision=2")
        target = web.get(compatible_check)
        assert target.status_code == 200
        assert target.json()["definition"]["transitions"][0]["domain"] == [["amount_total", ">=", 10000]]
        mcp_check = web.post("/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "workflow_validate", "arguments": {
                "workflow_id": created["id"], "revision": 2, "target": True,
            }},
        }).json()["result"]
        assert mcp_check["structuredContent"] == target.json()

        publish_path = f'/api/workflows/{created["id"]}/publish'
        status_path = f'/api/workflows/{created["id"]}/publication-status?revision=2'
        publication = {"revision": 2, "expected_active_revision": 0, "request_id": "publish-two"}
        assert web.post(publish_path, headers=headers, json=publication).status_code == 403
        assert web.get(status_path).status_code == 403
        drafts.grant_publication("editor", "a", True)
        assert web.post(publish_path, headers=headers, json=publication).status_code == 503
        drafts.register_read_contract("a", "purchase.order", ReadSettings(
            fields={"amount": "amount_total"}, roles={"finance": 7},
            publisher=PublishAccount(login="publisher", password_ref="ODOO_PUBLISH_PASSWORD"),
        ))
        catalog_with_publisher = web.get(catalog_path).json()
        assert catalog_with_publisher["models"][0]["publication_configured"] is True
        assert "publisher" not in str(catalog_with_publisher)
        assert "ODOO_PUBLISH_PASSWORD" not in str(catalog_with_publisher)
        odoo_state = {
            "next_id": 80,
            "drop_mode": "after_activate",
            "workflows": [],
            "roles": {7: {"id": 7, "name": "Finance", "value_type": "static", "employee_ids": [19]}},
            "activities": [],
            "signals": [],
            "conditions": [],
            "condition_lines": [],
            "transitions": [],
        }
        lookups = {
            ("wkf_activity_type", "wkf_activity_start"): 101,
            ("wkf_activity_type", "wkf_activity_approve"): 102,
            ("wkf_activity_type", "wkf_activity_done"): 103,
            ("wkf_signal_type", "wkf_signal_approve"): 201,
            ("wkf_signal_type", "wkf_signal_refuse"): 202,
        }

        def next_odoo_id():
            odoo_state["next_id"] += 1
            return odoo_state["next_id"]

        @contextmanager
        def publisher_rpc(environment, *, login, password, retry=True):
            assert (environment.id, login, password) == ("a", "publisher", "publisher-secret")

            def execute(model, method, args, kwargs):
                dumps([model, method, args, kwargs], allow_nan=False)
                if model == "ir.model" and method == "search_read":
                    domain, = args
                    if ["model", "=", "purchase.order"] in domain:
                        return [{"id": 501, "model": "purchase.order"}]
                    return []
                if model == "purchase.order" and method == "fields_get":
                    return {
                        "wkf_task": {"type": "one2many", "store": False},
                        "approve_task": {"type": "many2one", "store": False},
                        "wkf_state": {"type": "char", "store": False},
                        "submit_employee": {"type": "many2one", "store": True},
                        "amount_total": {"type": "monetary", "store": True},
                    }
                if model == "dy.base.lookup.value" and method == "search_read":
                    domain, = args
                    family = next(item[2] for item in domain if item[0] == "lookup_type_id.code")
                    code = next(item[2] for item in domain if item[0] == "code")
                    found = lookups.get((family, code))
                    return [{"id": found}] if found else []
                if model == "hrp.base.wkf":
                    if method == "search_read":
                        domain, = args
                        rows = list(odoo_state["workflows"])
                        for column, operator, value in domain:
                            if operator == "=":
                                rows = [row for row in rows if row.get(column) == value]
                            elif operator == "in":
                                rows = [row for row in rows if row.get(column) in value]
                        return [{field: row[field] for field in kwargs["fields"]} for row in rows]
                    if method == "create":
                        values, = args
                        record = {"id": next_odoo_id(), **values}
                        odoo_state["workflows"].append(record)
                        return record["id"]
                    if method == "write":
                        ids, values = args
                        for row in odoo_state["workflows"]:
                            if row["id"] in ids:
                                row.update(values)
                        if values.get("is_active") is True and odoo_state["drop_mode"] == "after_activate":
                            odoo_state["drop_mode"] = None
                            raise OSError("response lost after activate")
                        return True
                    if method == "unlink":
                        ids, = args
                        odoo_state["workflows"] = [w for w in odoo_state["workflows"] if w["id"] not in ids]
                        act_ids = {a["id"] for a in odoo_state["activities"] if a["wkf_id"] in ids}
                        odoo_state["activities"] = [a for a in odoo_state["activities"] if a["id"] not in act_ids]
                        odoo_state["signals"] = [
                            s for s in odoo_state["signals"] if s["wkf_activity_id"] not in act_ids
                        ]
                        odoo_state["transitions"] = [
                            t for t in odoo_state["transitions"] if t["from_activity_id"] not in act_ids
                        ]
                        return True
                if model == "hrp.base.wkf.role":
                    if method == "read":
                        ids, = args
                        return [dict(odoo_state["roles"][i]) for i in ids if i in odoo_state["roles"]]
                    if method == "create":
                        values, = args
                        new_id = next_odoo_id()
                        odoo_state["roles"][new_id] = {
                            "id": new_id,
                            "name": values["name"],
                            "value_type": values["value_type"],
                            "employee_ids": list(values["employee_ids"][0][2]),
                        }
                        return new_id
                    if method == "search_read":
                        ids = args[0][0][2]
                        return [{"id": i} for i in ids if i in odoo_state["roles"]]
                    if method == "unlink":
                        for i in args[0]:
                            odoo_state["roles"].pop(i, None)
                        return True
                if model == "hrp.base.wkf.activity" and method == "create":
                    values, = args
                    record = {"id": next_odoo_id(), **values}
                    odoo_state["activities"].append(record)
                    return record["id"]
                if model == "hrp.base.wkf.signal" and method == "create":
                    values, = args
                    record = {"id": next_odoo_id(), **values}
                    odoo_state["signals"].append(record)
                    return record["id"]
                if model == "hrp.base.wkf.condition":
                    if method == "create":
                        values, = args
                        record = {"id": next_odoo_id(), **values}
                        odoo_state["conditions"].append(record)
                        return record["id"]
                    if method == "search_read":
                        ids = args[0][0][2]
                        return [{"id": c["id"]} for c in odoo_state["conditions"] if c["id"] in ids]
                    if method == "unlink":
                        ids = set(args[0])
                        odoo_state["conditions"] = [c for c in odoo_state["conditions"] if c["id"] not in ids]
                        return True
                if model == "hrp.base.wkf.condition.line":
                    if method == "create":
                        values, = args
                        record = {"id": next_odoo_id(), **values}
                        odoo_state["condition_lines"].append(record)
                        return record["id"]
                    if method == "search_read":
                        ids = args[0][0][2]
                        return [{"id": l["id"]} for l in odoo_state["condition_lines"] if l["id"] in ids]
                    if method == "unlink":
                        ids = set(args[0])
                        odoo_state["condition_lines"] = [
                            l for l in odoo_state["condition_lines"] if l["id"] not in ids
                        ]
                        return True
                if model == "hrp.base.wkf.transition" and method == "create":
                    if odoo_state["drop_mode"] == "mid_build":
                        odoo_state["drop_mode"] = None
                        raise OSError("mid-build failure")
                    values, = args
                    record = {"id": next_odoo_id(), **values}
                    odoo_state["transitions"].append(record)
                    return record["id"]
                raise AssertionError(f"Unexpected RPC: {model}.{method}")

            yield 2, execute

        monkeypatch.setenv("ODOO_PUBLISH_PASSWORD", "publisher-secret")
        monkeypatch.setattr("dybot.wkf.odoo.odoo_rpc", publisher_rpc)
        assert web.get(status_path).json() == {"environment_id": "a", "active_revision": 0, "revision": 2}
        assert web.post(publish_path, json=publication).status_code == 403
        assert web.post(publish_path, headers=headers, json=publication).status_code == 503
        response = web.post(publish_path, headers=headers, json=publication)
        assert response.json() == {"workflow_id": created["id"], "revision": 2, "snapshot_id": 81}
        assert web.get(status_path).json()["active_revision"] == 2
        assert len(odoo_state["workflows"]) == 1
        assert odoo_state["workflows"][0]["is_active"] is True
        assert len(odoo_state["condition_lines"]) == 1
        assert odoo_state["condition_lines"][0]["detailed_condition"] == "[('amount_total', '>=', 10000.0)]"
        assert [t["condition"] is not False for t in odoo_state["transitions"]] == [True, False, False]
        duplicate = web.post(publish_path, headers=headers, json={**publication, "request_id": "publish-two-retry"})
        assert duplicate.json() == response.json()
        assert len(odoo_state["workflows"]) == 1

        revised = saved.json()["graph"]
        threshold = next(edge for edge in revised["edges"] if edge["id"] == "threshold")
        threshold["rule"]["value"] = "20000"
        next_draft = web.post(f'/api/workflows/{created["id"]}/draft', headers=headers, json={
            "expected_revision": 2, "request_id": "threshold-twenty-thousand", "graph": revised,
        })
        assert next_draft.status_code == 200
        conflict = web.post(publish_path, headers=headers, json={
            "revision": 3, "expected_active_revision": 0, "request_id": "stale-new-revision",
        })
        assert conflict.status_code == 409
        assert conflict.json()["current_revision"] == 2

        odoo_state["drop_mode"] = "mid_build"
        assert web.post(publish_path, headers=headers, json={
            "revision": 3, "expected_active_revision": 2, "request_id": "publish-three",
        }).status_code == 503
        assert len(odoo_state["workflows"]) == 1
        assert odoo_state["workflows"][0]["is_active"] is True

        upgraded = web.post(publish_path, headers=headers, json={
            "revision": 3, "expected_active_revision": 2, "request_id": "publish-three",
        })
        assert upgraded.status_code == 200
        second_snapshot = upgraded.json()["snapshot_id"]
        assert second_snapshot > 81
        assert {w["id"]: w["is_active"] for w in odoo_state["workflows"]} == {81: False, second_snapshot: True}
        assert web.get(status_path).json()["active_revision"] == 3

        deactivated = web.post("/wkf/mcp", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
        }, json={
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "workflow_deactivate", "arguments": {
                "workflow_id": created["id"], "expected_active_revision": 3,
            }},
        }).json()["result"]
        assert not deactivated["isError"]
        assert deactivated["structuredContent"]["active_revision"] == 0
        assert {w["id"]: w["is_active"] for w in odoo_state["workflows"]} == {81: False, second_snapshot: False}
        assert web.get(status_path).json()["active_revision"] == 0

        odoo_state["workflows"].append({"id": 999, "model": 501, "is_active": True, "sequence": 99})
        unmanaged = web.get(status_path)
        assert unmanaged.status_code == 422
        assert "outside this publication" in unmanaged.json()["detail"]
        drafts.grant_publication("editor", "a", False)
        assert web.post(publish_path, headers=headers, json=publication).status_code == 403
        assert web.get(status_path).status_code == 403
        role_type = "python"
        rejected = web.post(path, json={"record_id": 42}, headers=headers)
        assert rejected.status_code == 422
        assert "unsupported" in rejected.json()["detail"]
        drafts.grant("editor", "a", "none")
        calls.clear()
        assert web.post(path, json={"record_id": 42}, headers=headers).status_code == 404
        assert web.get(compatible_check).status_code == 404
        assert web.get(catalog_path).status_code == 404
        assert calls == []

