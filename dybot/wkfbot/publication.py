"""Compile the compatible subset of a draft to dy_base workflow routes."""

from decimal import Decimal

from dybot.wkfbot.graph import Rule, edge_expression
from dybot.wkfbot.odoo import ApprovalReadError

ACTIVITY_TYPES = {
    "start": "wkf_activity_start",
    "approval": "wkf_activity_approve",
    "approved": "wkf_activity_done",
    "end": "wkf_activity_done",
}
DOMAIN_OPERATORS = {"eq": "=", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}
MAX_ROUTES = 512


def compile_definition(graph, settings):
    nodes = {node.id: node for node in graph.nodes}
    links = graph.outgoing()
    clauses = {}
    for edge in graph.edges:
        expression = edge_expression(edge)
        if expression is None:
            continue
        clauses[edge.id] = _compile_expression(expression, settings, edge.id)

    activities, routes = [], []
    for node in graph.nodes:
        if node.kind not in ACTIVITY_TYPES:
            continue
        activity = {"id": node.id, "type_code": ACTIVITY_TYPES[node.kind]}
        if node.label:
            activity["name"] = node.label
        if node.kind == "approval":
            role = settings.roles.get(node.assignee_ref)
            if role is None:
                raise ApprovalReadError(f"Unregistered approval role at node {node.id}: {node.assignee_ref}")
            activity["wkf_role_id"] = role
            reject = next(edge for edge in links[node.id] if edge.decision == "reject")
            destination = nodes[reject.target]
            while destination.kind == "transition":
                destination = nodes[links[destination.id][0].target]
            if destination.kind not in ("rejected", "end"):
                raise ApprovalReadError(f"Odoo rejection must end at a rejected node: {reject.id}")
            activity["reject_edge_id"] = reject.id
        activities.append(activity)

        signal = "approve" if node.kind == "approval" else None
        stack = [(edge, [], []) for edge in links[node.id] if edge.decision == signal]
        while stack:
            edge, domain, path = stack.pop()
            target = nodes[edge.target]
            path = [*path, edge.id]
            if edge.id in clauses:
                domain = [*domain, clauses[edge.id]]
            if target.kind in ("condition", "transition"):
                ordered = sorted(links[target.id], key=lambda link: (link.default, link.priority or 0))
                stack.extend((link, domain, path) for link in reversed(ordered))
                continue
            if target.kind == "rejected":
                raise ApprovalReadError(f"Odoo rejection requires an approval decision: {edge.id}")
            if len(routes) >= MAX_ROUTES:
                raise ApprovalReadError("Too many compiled Odoo routes")
            route_domain = _compile_domain(domain)
            routes.append({
                "from_activity": node.id, "to_activity": target.id,
                "signal": signal, "edge_ids": path, "domain": route_domain,
                "sequence": (len(routes) + 1) * 10,
            })
    return {"activities": activities, "transitions": routes}


def _compile_expression(expression, settings, edge_id):
    if isinstance(expression, Rule):
        column = settings.fields.get(expression.field)
        if column is None:
            raise ApprovalReadError(f"Unregistered field at edge {edge_id}: {expression.field}")
        value = expression.coerce(expression.value)
        if isinstance(value, Decimal):
            if abs(value) >= 2 ** 53 or Decimal(str(float(value))) != value:
                raise ApprovalReadError(f"Unsupported numeric precision at edge {edge_id}")
            value = float(value)
        if expression.value_type in ("text", "many2one") and expression.operator not in ("eq", "ne"):
            raise ApprovalReadError(f"Unsupported {expression.value_type} ordering at edge {edge_id}")
        return [column, DOMAIN_OPERATORS[expression.operator], value]
    return [expression.logic, *(_compile_expression(condition, settings, edge_id)
                                for condition in expression.conditions)]


def _compile_domain(expressions):
    if not expressions:
        return []
    if len(expressions) == 1:
        return _prefix_domain(expressions[0])
    return _prefix_domain(["and", *expressions])


def _prefix_domain(expression):
    if isinstance(expression, list) and expression and expression[0] in ("and", "or"):
        operator = "&" if expression[0] == "and" else "|"
        children = expression[1:]
        return [operator] * (len(children) - 1) + [token for child in children for token in _prefix_domain(child)]
    return [expression]
