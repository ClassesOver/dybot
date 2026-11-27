"""Validate and simulate a revision using caller-provided values only."""

import operator
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Decision = Literal["approve", "reject"]
NodeKind = Literal["start", "condition", "approval", "approved", "rejected"]
OPERATORS = {
    "eq": operator.eq, "ne": operator.ne, "lt": operator.lt,
    "le": operator.le, "gt": operator.gt, "ge": operator.ge,
}


class GraphPart(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Rule(GraphPart):
    field: str = Field(min_length=1)
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    value: str | bool
    value_type: Literal["number", "text", "boolean"] = "number"

    def coerce(self, value):
        if self.value_type == "text" and isinstance(value, str):
            return value
        if self.value_type == "boolean" and isinstance(value, bool):
            return value
        if self.value_type == "number" and type(value) in (str, int, float, Decimal):
            try:
                number = Decimal(str(value))
            except InvalidOperation as exc:
                raise ValueError("Invalid decimal") from exc
            if number.is_finite():
                return number
        raise ValueError("Value does not match rule type")

    @model_validator(mode="after")
    def validate_comparison(self):
        self.coerce(self.value)
        if self.value_type == "boolean" and self.operator not in ("eq", "ne"):
            raise ValueError("Boolean rules require eq or ne")
        return self

    def matches(self, value):
        return OPERATORS[self.operator](self.coerce(value), self.coerce(self.value))


class Node(GraphPart):
    id: str = Field(min_length=1)
    kind: NodeKind
    assignee_ref: str | None = None


class Edge(GraphPart):
    id: str = Field(min_length=1)
    source: str
    target: str
    priority: int | None = Field(default=None, ge=0)
    rule: Rule | None = None
    default: bool = False
    decision: Decision | None = None


class ApprovalGraph(GraphPart):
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
        starts = [node.id for node in self.nodes if node.kind == "start"]
        if len(nodes) != len(self.nodes) or len({edge.id for edge in self.edges}) != len(self.edges):
            raise ValueError("Node and edge IDs must be unique")
        if len(starts) != 1:
            raise ValueError("Exactly one start node is required")

        dependencies = TopologicalSorter({node: [] for node in nodes})
        for edge in self.edges:
            if edge.source not in nodes or edge.target not in nodes:
                raise ValueError(f"Unknown node on edge {edge.id}")
            dependencies.add(edge.target, edge.source)
        try:
            ordered = list(dependencies.static_order())
        except CycleError as exc:
            raise ValueError("Approval graph contains a cycle") from exc

        links = self.outgoing()
        reachable = set(starts)
        for identifier in ordered:
            if identifier not in reachable:
                raise ValueError(f"Unreachable node {identifier}")
            edges = links[identifier]
            reachable.update(edge.target for edge in edges)
            validate_exits(nodes[identifier], edges)
        return self


def validate_exits(node, edges):
    if node.kind == "start":
        valid = len(edges) == 1 and all(
            not edge.default and edge.rule is None and edge.decision is None and edge.priority is None
            for edge in edges
        )
    elif node.kind == "condition":
        defaults = [edge for edge in edges if edge.default]
        rules = [edge for edge in edges if not edge.default]
        valid = (
            len(defaults) == 1 and bool(rules)
            and defaults[0].rule is None and defaults[0].priority is None
            and all(edge.decision is None for edge in edges)
            and all(edge.rule is not None and edge.priority is not None for edge in rules)
            and len({edge.priority for edge in rules}) == len(rules)
        )
    elif node.kind == "approval":
        valid = (
            bool(node.assignee_ref) and len(edges) == 2
            and {edge.decision for edge in edges} == {"approve", "reject"}
            and all(not edge.default and edge.rule is None and edge.priority is None for edge in edges)
        )
    else:
        valid = not edges
    if not valid:
        raise ValueError(f"Invalid outgoing edges or assignee for node {node.id}")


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
    decisions = decisions or {}
    while True:
        if node.kind in ("approved", "rejected"):
            return Simulation(status=node.kind, node_id=node.id, edge_ids=path)
        edges = outgoing[node.id]
        if node.kind == "condition":
            rules = sorted(
                (edge for edge in edges if edge.rule is not None), key=lambda edge: edge.priority,
            )
            missing = sorted({edge.rule.field for edge in rules} - values.keys())
            if missing:
                return Simulation(status="missing_fields", node_id=node.id, edge_ids=path,
                                  missing_fields=missing)
            matched = []
            invalid = set()
            for branch in rules:
                field = branch.rule.field
                try:
                    if branch.rule.matches(values[field]):
                        matched.append(branch)
                except ValueError:
                    invalid.add(field)
            if invalid:
                return Simulation(status="invalid_fields", node_id=node.id, edge_ids=path,
                                  invalid_fields=sorted(invalid))
            edge = matched[0] if matched else next(edge for edge in edges if edge.default)
        elif node.kind == "approval":
            candidates = groups.get(node.assignee_ref, [])
            if not candidates:
                return Simulation(status="empty_approval_group", node_id=node.id, edge_ids=path)
            decision = decisions.get(node.id)
            if decision is None:
                return Simulation(status="pending_decision", node_id=node.id, edge_ids=path,
                                  candidates=candidates)
            edge = next(edge for edge in edges if edge.decision == decision)
        else:
            edge = edges[0]
        path.append(edge.id)
        node = nodes[edge.target]
