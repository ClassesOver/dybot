"""Validate and simulate a revision using caller-provided values only."""

from __future__ import annotations

import operator
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Decision = Literal["approve", "reject"]
NodeKind = Literal["start", "condition", "approval", "transition", "end", "approved", "rejected"]
OPERATORS = {
    "eq": operator.eq, "ne": operator.ne, "lt": operator.lt,
    "le": operator.le, "gt": operator.gt, "ge": operator.ge,
}


class GraphPart(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Rule(GraphPart):
    field: str
    field_label: str | None = Field(default=None, max_length=120)
    unit: str | None = Field(default=None, max_length=20)
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    value: str | bool
    value_type: Literal["number", "text", "boolean", "date", "datetime", "many2one"] = "number"

    def coerce(self, value):
        if self.value_type == "text" and isinstance(value, str):
            return value
        if self.value_type == "boolean" and isinstance(value, bool):
            return value
        if self.value_type == "many2one" and value is False:
            return False
        if self.value_type == "many2one" and type(value) in (str, int):
            try:
                record_id = int(value)
            except ValueError as exc:
                raise ValueError("Invalid related record ID") from exc
            if record_id > 0 and str(record_id) == str(value):
                return record_id
        if self.value_type == "date" and isinstance(value, str):
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError as exc:
                raise ValueError("Invalid date") from exc
        if self.value_type == "datetime" and isinstance(value, str):
            try:
                result = datetime.fromisoformat(value.replace("T", " "))
            except ValueError as exc:
                raise ValueError("Invalid datetime") from exc
            if result.utcoffset() is not None:
                raise ValueError("Datetime rules use timezone-naive Odoo values")
            return result.isoformat(sep=" ")
        if self.value_type == "number" and type(value) in (str, int, float, Decimal):
            try:
                number = Decimal(str(value))
            except InvalidOperation as exc:
                raise ValueError("Invalid decimal") from exc
            if number.is_finite():
                return number
        raise ValueError("Value does not match rule type")

    def validate_comparison(self):
        if not self.field.strip():
            raise ValueError("请填写条件字段")
        self.coerce(self.value)
        if self.value_type in ("boolean", "many2one") and self.operator not in ("eq", "ne"):
            raise ValueError("Boolean and related-record rules require eq or ne")
        return self

    def matches(self, value):
        return OPERATORS[self.operator](self.coerce(value), self.coerce(self.value))


class RuleGroup(GraphPart):
    kind: Literal["group"] = "group"
    logic: Literal["and", "or"]
    conditions: tuple[Rule | RuleGroup, ...] = Field(min_length=1)


RuleGroup.model_rebuild()


class NodePosition(GraphPart):
    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)


class Node(GraphPart):
    id: str = Field(min_length=1)
    label: str | None = Field(default=None, max_length=120)
    kind: NodeKind
    assignee_ref: str | None = None
    position: NodePosition | None = None


class Edge(GraphPart):
    id: str = Field(min_length=1)
    source: str
    target: str
    priority: int | None = Field(default=None, ge=0)
    rule: Rule | None = None
    additional_rules: tuple[Rule, ...] = ()
    rule_logic: Literal["and", "or"] = "and"
    rule_group: RuleGroup | None = None
    default: bool = False
    decision: Decision | None = None

    @model_validator(mode="after")
    def validate_rule_shape(self):
        if self.rule_group is not None and (self.rule is not None or self.additional_rules):
            raise ValueError("Use either a nested rule group or flat rules")
        return self


class DraftGraph(GraphPart):
    schema_version: Literal[1]
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]

    def outgoing(self):
        links = defaultdict(list)
        for edge in self.edges:
            links[edge.source].append(edge)
        return links

    @model_validator(mode="after")
    def validate_structure(self):
        nodes = {node.id: node for node in self.nodes}
        if len(nodes) != len(self.nodes) or len({edge.id for edge in self.edges}) != len(self.edges):
            raise ValueError("Node and edge IDs must be unique")
        if sum(node.kind == "start" for node in self.nodes) > 1:
            raise ValueError("流程只能有一个开始节点")
        ends = sum(node.kind == "end" for node in self.nodes)
        if ends > 1 or (ends and any(node.kind in ("approved", "rejected") for node in self.nodes)):
            raise ValueError("流程只能有一个结束节点")
        for edge in self.edges:
            if edge.source not in nodes or edge.target not in nodes:
                raise ValueError(f"Unknown node on edge {edge.id}")
        return self

    def issues(self):
        issues = []
        starts = [node.id for node in self.nodes if node.kind == "start"]
        if len(starts) != 1:
            issues.append({"node_id": next(iter(starts), None), "message": "流程需要一个开始节点"})
        if not any(node.kind in ("end", "approved", "rejected") for node in self.nodes):
            issues.append({"node_id": None, "message": "流程需要一个结束节点"})
        dependencies = TopologicalSorter({node.id: [] for node in self.nodes})
        for edge in self.edges:
            dependencies.add(edge.target, edge.source)
            for rule in edge_rules(edge):
                try:
                    rule.validate_comparison()
                except ValueError:
                    issues.append({"node_id": edge.source, "edge_id": edge.id, "message": "请检查条件字段、运算符和比较值"})
        try:
            dependencies.prepare()
        except CycleError as exc:
            issues.append({"node_id": exc.args[1][0], "message": "流程存在循环（cycle）"})
        links = self.outgoing()
        reachable = set()
        pending = starts.copy()
        while pending:
            identifier = pending.pop()
            if identifier not in reachable:
                reachable.add(identifier)
                pending.extend(edge.target for edge in links[identifier])
        for node in self.nodes:
            if node.id not in reachable:
                issues.append({"node_id": node.id, "message": "从开始节点无法到达"})
            edges = links[node.id]
            try:
                validate_exits(node, edges)
            except ValueError:
                message = {"start": "开始节点需要一条普通出口", "transition": "流转节点需要一条普通出口",
                           "condition": "请配置默认分支和具有不同优先级的条件分支",
                           "end": "结束节点不能有出口", "approved": "结束节点不能有出口", "rejected": "结束节点不能有出口",
                           "approval": "请配置审批角色，以及同意和驳回各一条出口"}[node.kind]
                issues.append({"node_id": node.id, "message": message})
        return issues


class ApprovalGraph(DraftGraph):
    @model_validator(mode="after")
    def validate_execution(self):
        issues = self.issues()
        if issues:
            raise ValueError("；".join(f"{item.get('edge_id') or item['node_id'] or '流程'} · {item['message']}" for item in issues))
        return self


def validate_exits(node, edges):
    if node.kind in ("start", "transition"):
        valid = len(edges) == 1 and all(
            not edge.default and not edge_rules(edge) and edge.decision is None and edge.priority is None
            for edge in edges
        )
    elif node.kind == "condition":
        defaults = [edge for edge in edges if edge.default]
        rules = [edge for edge in edges if not edge.default]
        valid = (
            len(defaults) == 1 and bool(rules)
            and not edge_rules(defaults[0]) and defaults[0].priority is None
            and all(edge.decision is None for edge in edges)
            and all(edge_expression(edge) is not None and edge.priority is not None for edge in rules)
            and len({edge.priority for edge in rules}) == len(rules)
        )
    elif node.kind == "approval":
        valid = (
            bool(node.assignee_ref) and len(edges) == 2
            and {edge.decision for edge in edges} == {"approve", "reject"}
            and all(not edge.default and not edge_rules(edge) and edge.priority is None for edge in edges)
        )
    else:
        valid = not edges
    if not valid:
        raise ValueError(f"Invalid outgoing edges or assignee for node {node.id}")


def edge_rules(edge):
    expression = edge_expression(edge)
    if isinstance(expression, Rule):
        return (expression,)
    if expression is None:
        return ()
    return tuple(rule for condition in expression.conditions for rule in _expression_rules(condition))


def edge_expression(edge):
    if edge.rule_group is not None:
        return edge.rule_group
    rules = ((edge.rule,) if edge.rule is not None else ()) + edge.additional_rules
    if not rules:
        return None
    if len(rules) == 1:
        return rules[0]
    return RuleGroup(logic=edge.rule_logic, conditions=rules)


def _expression_rules(expression):
    if isinstance(expression, Rule):
        return (expression,)
    return tuple(rule for condition in expression.conditions for rule in _expression_rules(condition))


def evaluate_expression(expression, values, checks, edge_id, missing, invalid):
    if isinstance(expression, Rule):
        actual = None
        passed = None
        if expression.field not in values:
            missing.add(expression.field)
        else:
            try:
                actual = expression.coerce(values[expression.field])
                passed = expression.matches(actual)
            except ValueError:
                invalid.add(expression.field)
        checks.append(RuleCheck(edge_id=edge_id, field=expression.field, operator=expression.operator,
                                expected=expression.value,
                                actual=str(actual) if isinstance(actual, Decimal) or type(actual) is int else actual,
                                matched=passed))
        return passed
    results = []
    for condition in expression.conditions:
        child_missing = set()
        child_invalid = set()
        result = evaluate_expression(condition, values, checks, edge_id, child_missing, child_invalid)
        results.append((result, child_missing, child_invalid))
    values = [result for result, _, _ in results]
    if expression.logic == "and" and False in values:
        return False
    if expression.logic == "or" and True in values:
        return True
    unknown = [(missing_fields, invalid_fields) for result, missing_fields, invalid_fields in results
               if result is None]
    if unknown:
        for missing_fields, invalid_fields in unknown:
            missing.update(missing_fields)
            invalid.update(invalid_fields)
        return None
    return expression.logic == "and"


class RuleCheck(BaseModel):
    edge_id: str
    field: str
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    expected: str | bool
    actual: str | bool | None
    matched: bool | None


class BranchChoice(BaseModel):
    node_id: str
    edge_id: str | None
    checks: list[RuleCheck]


class Simulation(BaseModel):
    status: Literal[
        "approved", "rejected", "missing_fields", "invalid_fields",
        "empty_approval_group", "pending_decision",
    ]
    node_id: str
    edge_ids: list[str]
    candidates: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    invalid_fields: list[str] = Field(default_factory=list)
    branches: list[BranchChoice] = Field(default_factory=list)


def simulate(
    graph: ApprovalGraph,
    values: dict[str, object],
    groups: dict[str, list[str]],
    decisions: dict[str, Decision] | None = None,
) -> Simulation:
    nodes = {node.id: node for node in graph.nodes}
    outgoing = graph.outgoing()
    node = next(node for node in graph.nodes if node.kind == "start")
    path: list[str] = []
    branches: list[BranchChoice] = []
    decisions = decisions or {}
    completion: Literal["approved", "rejected"] = "approved"
    while True:
        location = {"node_id": node.id, "edge_ids": path, "branches": branches}
        if node.kind in ("end", "approved", "rejected"):
            return Simulation(status=completion if node.kind == "end" else node.kind, **location)
        edges = outgoing[node.id]
        if node.kind == "condition":
            rules = sorted(
                (edge for edge in edges if edge_expression(edge) is not None), key=lambda edge: edge.priority,
            )
            checks = []
            missing = set()
            invalid = set()
            selected = None
            for branch in rules:
                branch_missing = set()
                branch_invalid = set()
                edge_matched = evaluate_expression(
                    edge_expression(branch), values, checks, branch.id, branch_missing, branch_invalid,
                )
                if selected is None and edge_matched is True:
                    selected = branch
                if selected is None and edge_matched is None:
                    missing.update(branch_missing)
                    invalid.update(branch_invalid)
                    break
            if missing:
                branches.append(BranchChoice(node_id=node.id, edge_id=None, checks=checks))
                return Simulation(status="missing_fields", missing_fields=sorted(missing), **location)
            if invalid:
                branches.append(BranchChoice(node_id=node.id, edge_id=None, checks=checks))
                return Simulation(status="invalid_fields", invalid_fields=sorted(invalid), **location)
            edge = selected or next(edge for edge in edges if edge.default)
            branches.append(BranchChoice(node_id=node.id, edge_id=edge.id, checks=checks))
        elif node.kind == "approval":
            candidates = groups.get(node.assignee_ref, [])
            if not candidates:
                return Simulation(status="empty_approval_group", **location)
            decision = decisions.get(node.id)
            if decision is None:
                return Simulation(status="pending_decision", candidates=candidates, **location)
            edge = next(edge for edge in edges if edge.decision == decision)
            if decision == "reject":
                completion = "rejected"
        else:
            edge = edges[0]
        path.append(edge.id)
        node = nodes[edge.target]
