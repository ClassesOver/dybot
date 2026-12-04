"""Project a saved approval graph into the upstream canvas format."""

from base64 import urlsafe_b64encode
from collections import Counter
import json
import re
from xml.etree.ElementTree import Element, ParseError, SubElement, fromstring, tostring

from dybot.wkf.graph import NodePosition

NODE_STYLES = {
    "start": ("ellipse;", "#edf5fa", "#497789", "#203846"),
    "end": ("ellipse;strokeWidth=3;", "#eef6f0", "#346747", "#203f2b"),
    "condition": ("rhombus;", "#fff5df", "#b66a11", "#563106"),
    "approval": ("rounded=1;", "#eef3fc", "#4c6caa", "#233d64"),
    "transition": ("shape=process;", "#ebf6f8", "#347685", "#15444d"),
    "approved": ("rounded=1;", "#eaf7ef", "#27845b", "#164b34"),
    "rejected": ("rounded=1;", "#fceff0", "#bc4f55", "#6b2831"),
}


def cell_id(kind, key):
    return kind + "-" + urlsafe_b64encode(key.encode()).decode().rstrip("=")


def node_position(node, index):
    return node.get("position") or {"x": 40 + index % 4 * 180, "y": 40 + index // 4 * 120}


def workflow_svg(graph, name):
    width, height, padding = 140, 52, 32
    positions = {
        node["id"]: node_position(node, index) for index, node in enumerate(graph["nodes"])
    }
    xs = [position["x"] for position in positions.values()] or [0]
    ys = [position["y"] for position in positions.values()] or [0]
    view_box = (min(xs) - padding, min(ys) - padding,
                max(xs) - min(xs) + width + 2 * padding,
                max(ys) - min(ys) + height + 2 * padding)
    svg = Element("svg", xmlns="http://www.w3.org/2000/svg", role="img",
                  viewBox=" ".join(map(str, view_box)))

    def label(parent, tag, value, **attrs):
        SubElement(parent, tag, attrs).text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", value)

    label(svg, "title", name)
    marker = SubElement(SubElement(svg, "defs"), "marker", id="arrow", viewBox="0 0 10 10",
                        refX="10", refY="5", markerWidth="7", markerHeight="7", orient="auto")
    SubElement(marker, "path", d="M 0 0 L 10 5 L 0 10 Z", fill="#526273")
    for edge in graph["edges"]:
        source, target = positions[edge["source"]], positions[edge["target"]]
        x, y = source["x"] + width / 2, source["y"] + height / 2
        dx, dy = target["x"] - source["x"], target["y"] - source["y"]
        scale = max(abs(dx) / (width / 2), abs(dy) / (height / 2))
        if scale > 2:
            ox, oy = dx / scale, dy / scale
            path = f"M {x + ox} {y + oy} L {x + dx - ox} {y + dy - oy}"
            label_x, label_y = x + dx / 2, y + dy / 2 - 5
        else:
            left, right = x + width / 2, x + dx - width / 2
            outer = max(left, right) + 26
            path = f"M {left} {y - 8} C {outer} {y - 8}, {outer} {y + dy + 8}, {right} {y + dy + 8}"
            label_x, label_y = outer, (y + y + dy) / 2 - 5
        SubElement(svg, "path", {"d": path, "fill": "none", "stroke": "#526273", "marker-end": "url(#arrow)"})
        label(svg, "text", edge_label(edge), x=str(label_x), y=str(label_y),
              **{"text-anchor": "middle", "font-size": "11"})
    for node in graph["nodes"]:
        position = positions[node["id"]]
        x, y = position["x"], position["y"]
        _, fill, stroke, color = NODE_STYLES[node["kind"]]
        group = SubElement(svg, "g")
        name = node.get("label") or node["id"]
        label(group, "title", name)
        SubElement(group, "rect", x=str(x), y=str(y), width=str(width), height=str(height),
                   rx="8", fill=fill, stroke=stroke)
        label(group, "text", name if len(name) <= 16 else name[:15] + "...",
              x=str(x + width / 2), y=str(y + height / 2), fill=color,
              **{"text-anchor": "middle", "dominant-baseline": "central", "font-size": "13"})
    return tostring(svg, encoding="unicode")


def edge_label(edge):
    if edge.get("decision") == "approve":
        return "\u540c\u610f"
    if edge.get("decision") == "reject":
        return "\u9a73\u56de"
    if edge.get("default"):
        return "\u5176\u4ed6\u60c5\u51b5"
    if edge.get("rule_group"):
        return _format_condition_expression(edge["rule_group"])
    rules = ([edge["rule"]] if edge.get("rule") else []) + edge.get("additional_rules", [])
    if not rules:
        return edge["id"]
    logic = " OR " if edge.get("rule_logic") == "or" else " AND "
    return logic.join(_format_condition_expression(rule) for rule in rules)


def _format_condition_expression(expression):
    if expression.get("kind") == "group":
        logic = " OR " if expression["logic"] == "or" else " AND "
        parts = []
        for condition in expression["conditions"]:
            part = _format_condition_expression(condition)
            parts.append(f"({part})" if condition.get("kind") == "group" else part)
        return logic.join(parts)
    field = expression.get("field_label") or expression["field"]
    if re.search(r"\b(?:AND|OR)\b|[()]", field, re.IGNORECASE):
        field = json.dumps(field, ensure_ascii=False)
    symbol = {"eq": "=", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}[expression["operator"]]
    value = expression["value"]
    if expression.get("value_type") == "text":
        value = json.dumps(value, ensure_ascii=False)
    elif expression.get("value_type") == "boolean":
        value = str(value).lower()
    return f'{field} {symbol} {value} {expression.get("unit") or ""}'.rstrip()


def _split_condition_logic(text, logic):
    token = f" {logic} "
    pieces = []
    depth = 0
    quote = False
    escaped = False
    start = 0
    index = 0
    while index < len(text):
        character = text[index]
        if quote:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                quote = False
            index += 1
            continue
        if character == '"':
            quote = True
            index += 1
            continue
        if character == "(":
            depth += 1
            index += 1
            continue
        if character == ")":
            depth -= 1
            index += 1
            continue
        if depth == 0 and text[index:index + len(token)].upper() == token:
            pieces.append(text[start:index].strip())
            index += len(token)
            start = index
            continue
        index += 1
    if pieces:
        pieces.append(text[start:].strip())
    return pieces


def parse_condition_label(label, field_labels=None, field_types=None):
    field_labels = field_labels or {}
    field_types = field_types or {}
    text = label.strip()
    if text.startswith("(") and text.endswith(")"):
        depth = 0
        quote = False
        escaped = False
        wraps_all = True
        for index, character in enumerate(text):
            if quote:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    quote = False
                continue
            if character == '"':
                quote = True
            elif character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0 and index < len(text) - 1:
                    wraps_all = False
                    break
        if wraps_all:
            return parse_condition_label(text[1:-1], field_labels, field_types)
    for logic in ("OR", "AND"):
        pieces = _split_condition_logic(text, logic)
        if len(pieces) > 1:
            return {"kind": "group", "logic": logic.lower(),
                    "conditions": [parse_condition_label(piece, field_labels, field_types) for piece in pieces]}
    field_names = set(field_labels) | set(field_labels.values())
    field_pattern = "|".join(re.escape(name) for name in sorted(field_names, key=len, reverse=True))
    field_pattern = r'"(?:\\.|[^"\\])*"' + (f"|(?:{field_pattern})" if field_pattern else "|[A-Za-z_][A-Za-z0-9_.]*")
    match = re.fullmatch(rf"\s*({field_pattern})\s*(<=|>=|!=|=|<|>)\s*(.+?)\s*", text)
    if not match:
        raise ValueError("Condition label must look like field >= value")
    field_label, operator, raw_value = match.groups()
    if field_label.startswith('"'):
        field_label = json.loads(field_label)
    field = field_labels.get(field_label, field_label)
    raw_value = raw_value.strip()
    unit = None
    value = raw_value
    boolean = re.fullmatch(r"(true|false)(?:\s+(.+))?", value, re.IGNORECASE)
    datetime_value = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)(?:\s+(.+))?", value,
    )
    date_value = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\s+(.+))?", value)
    if boolean:
        value, unit = boolean.groups()
        value = value.lower() == "true"
        value_type = "boolean"
    elif datetime_value:
        value, unit = datetime_value.groups()
        value_type = "datetime"
    elif date_value:
        value, unit = date_value.groups()
        value_type = "date"
    elif value.startswith('"'):
        quoted = re.fullmatch(r'("(?:\\.|[^"\\])*")(?:\s+(.+))?', value)
        if not quoted:
            raise ValueError("Quoted condition values must end before their optional unit")
        value, unit = quoted.groups()
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("Quoted condition values must be valid JSON strings") from exc
        if not isinstance(value, str):
            raise ValueError("Quoted condition values must be strings")
        value_type = "text"
    else:
        number = re.fullmatch(r"(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\s+(.+))?", value)
        if number:
            value, unit = number.groups()
            value_type = "number"
        else:
            value_type = "text"
    if field_types.get(field) == "many2one":
        if unit is not None:
            raise ValueError("Related-record conditions do not support units")
        if value is False:
            value_type = "many2one"
        elif value_type == "number" and re.fullmatch(r"[1-9]\d*", value):
            value_type = "many2one"
        else:
            raise ValueError("Related-record conditions require a positive ID or false")
        if operator not in ("=", "!="):
            raise ValueError("Related-record conditions support only equality operators")
    return {
        "field": field,
        "operator": {"=": "eq", "!=": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}[operator],
        "value": value,
        "value_type": value_type,
        "unit": unit,
    }


def _condition_field_labels(graph):
    labels = {}

    def collect(expression):
        if not expression:
            return
        if expression.get("kind") == "group":
            for condition in expression["conditions"]:
                collect(condition)
            return
        field = expression.get("field")
        label = expression.get("field_label")
        if field:
            labels[field] = field
            if label:
                labels[label] = field

    for edge in graph["edges"]:
        collect(edge.get("rule_group"))
        collect(edge.get("rule"))
        for rule in edge.get("additional_rules", []):
            collect(rule)
    return labels


def _validate_reconnected_edge(source, target, siblings):
    if source["id"] == target["id"] or target["kind"] == "start":
        raise ValueError("Canvas connection has an unsupported source or target")
    if source["kind"] in ("start", "transition") and siblings:
        raise ValueError("Start and transition nodes can have only one exit")
    if source["kind"] == "approval":
        decisions = {edge.get("decision") for edge in siblings}
        if len(siblings) >= 2 or decisions == {"approve", "reject"}:
            raise ValueError("Approval nodes can have only approve and reject exits")


def _rule_fields(expression):
    if expression.get("kind") != "group":
        return {"rule": expression, "additional_rules": [], "rule_logic": "and", "rule_group": None}
    if all(condition.get("kind") != "group" for condition in expression["conditions"]):
        return {"rule": expression["conditions"][0], "additional_rules": expression["conditions"][1:],
                "rule_logic": expression["logic"], "rule_group": None}
    return {"rule": None, "additional_rules": [], "rule_logic": "and", "rule_group": expression}


def canvas_xml(graph, *, movable=False, visited=(), stop=None):
    document = Element("mxfile")
    page = SubElement(document, "diagram", id="approval", name="Approval")
    model = SubElement(page, "mxGraphModel")
    root = SubElement(model, "root")
    SubElement(root, "mxCell", id="0")
    SubElement(root, "mxCell", id="1", parent="0")
    # Layout mode permits draw.io's native delete gesture.  New cells remain
    # disabled because they do not carry a WKF stable id or node kind.  The
    # layout endpoint translates deletions by stable cell id below.
    lock = "html=0;resizable=0;deletable=0;connectable=0;"
    visited = set(visited)
    visited_nodes = {end for edge in graph["edges"] if edge["id"] in visited
                     for end in (edge["source"], edge["target"])}
    for index, node in enumerate(graph["nodes"]):
        position = node_position(node, index)
        shape, fill, stroke, font = NODE_STYLES[node["kind"]]
        if node["id"] in visited_nodes or node["id"] == stop:
            fill, stroke, font = "#e7f6eb", "#08744c", "#134733"
        style = f"{shape}fillColor={fill};strokeColor={stroke};fontColor={font};whiteSpace=wrap;"
        if node["id"] == stop:
            style += "strokeWidth=4;"
        cell = SubElement(root, "mxCell", id=cell_id("node", node["id"]), parent="1", vertex="1",
                          value=node.get("label") or f'{node["id"]} ({node["kind"]})',
                          style=style + lock + f"movable={int(movable)};editable={int(movable)};"
                          f"deletable={int(movable)};connectable={int(movable)};")
        SubElement(cell, "mxGeometry", {
            "x": str(position["x"]), "y": str(position["y"]),
            "width": "140", "height": "58", "as": "geometry",
        })
    outgoing = Counter(edge["source"] for edge in graph["edges"])
    exits = Counter()
    for edge in graph["edges"]:
        source = edge["source"]
        style = f"edgeStyle=orthogonalEdgeStyle;bendable=0;movable=0;editable={int(movable)};" + lock
        if movable:
            style += "deletable=1;"
        if edge["id"] in visited:
            style += "strokeColor=#08744c;strokeWidth=3;fontColor=#134733;"
        if outgoing[source] > 1:
            exits[source] += 1
            fraction = exits[source] / (outgoing[source] + 1)
            style += f"exitX=1;exitY={fraction};"
        cell = SubElement(
            root, "mxCell", id=cell_id("edge", edge["id"]), parent="1", edge="1",
            source=cell_id("node", edge["source"]), target=cell_id("node", edge["target"]),
            value=edge_label(edge), style=style,
        )
        SubElement(cell, "mxGeometry", {"relative": "1", "as": "geometry"})
    return tostring(document, encoding="unicode")


def apply_canvas_layout(graph, xml, field_labels=None, field_types=None):
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("Document declarations are not supported")
    try:
        document = fromstring(xml)
    except ParseError as exc:
        raise ValueError("Invalid canvas XML") from exc
    if document.tag == "mxGraphModel":
        root = document.find("root")
    elif document.tag == "mxfile" and len(document) == 1:
        root = document.find("diagram/mxGraphModel/root")
    else:
        root = None
    expected = fromstring(canvas_xml(graph)).find("diagram/mxGraphModel/root")
    if root is None:
        raise ValueError("Canvas objects do not match the saved approval graph")
    cells = {cell.get("id"): cell for cell in root if cell.tag == "mxCell"}
    expected_ids = {cell.get("id") for cell in expected if cell.get("id") not in {"0", "1"}}
    actual_ids = set(cells) - {"0", "1"}
    unknown_ids = actual_ids - expected_ids
    unknown_cells = [cells[identifier] for identifier in unknown_ids]
    unknown_nodes = []
    unknown_node_cells = {}
    unknown_edges = []
    for cell in unknown_cells:
        if cell.get("vertex") == "1":
            style = cell.get("style") or ""
            if "shape=process;" in style:
                kind = "transition"
                fallback = "流转"
            elif "rounded=1;" in style:
                kind = "approval"
                fallback = "审批"
            elif "rhombus;" in style:
                kind = "condition"
                fallback = "条件"
            else:
                raise ValueError("New canvas nodes must use a supported WKF shape")
            geometry = cell.find("mxGeometry")
            if geometry is None:
                raise ValueError("Invalid new canvas node geometry")
            identifier = cell.get("id") or "new"
            label = (cell.get("value") or fallback).strip() or fallback
            if len(label) > 120:
                raise ValueError("Canvas node label is too long")
            existing_node_ids = {node["id"] for node in graph["nodes"]} | {node["id"] for node in unknown_nodes}
            candidate_id = "drawio-" + identifier
            suffix = 2
            while candidate_id in existing_node_ids:
                candidate_id = f"drawio-{identifier}-{suffix}"
                suffix += 1
            unknown_nodes.append({
                "id": candidate_id,
                "kind": kind,
                "label": label,
                "position": NodePosition(x=geometry.get("x", "0"), y=geometry.get("y", "0")).model_dump(),
            })
            if kind == "approval":
                unknown_nodes[-1]["assignee_ref"] = "approvers"
            unknown_node_cells[identifier] = unknown_nodes[-1]
        elif cell.get("edge") == "1":
            unknown_edges.append(cell)
        else:
            raise ValueError("Canvas contains unsupported new objects")
    labels = {}
    decisions = {}
    rules = {}
    endpoints = {}
    node_kinds = {node["id"]: node["kind"] for node in graph["nodes"]}
    original_edges = {edge["id"]: edge for edge in graph["edges"]}
    original_sources = {edge_id: edge["source"] for edge_id, edge in original_edges.items()}
    node_by_cell = {cell_id("node", node["id"]): node for node in graph["nodes"]}
    node_by_cell.update(unknown_node_cells)
    registered_labels = {}
    for field, odoo_field in (field_labels or {}).items():
        registered_labels[field] = field
        registered_labels[odoo_field] = field
    field_labels = {**registered_labels, **_condition_field_labels(graph)}
    for original in expected:
        identifier = original.get("id")
        cell = cells.get(identifier)
        is_edge = original.get("edge") == "1"
        attributes = ("parent", "vertex", "edge")
        if is_edge:
            attributes += ("source", "target")
        elif original.get("vertex") != "1":
            attributes += ("value",)
        # Missing stable cells represent native draw.io deletions.  Their
        # associated WKF objects are removed after the remaining cells pass
        # structural validation.
        if cell is None:
            continue
        changed = [key for key in attributes if (cell.get(key) or "") != (original.get(key) or "")]
        if changed:
            if not is_edge or any(key not in {"source", "target"} for key in changed):
                raise ValueError("Canvas objects do not match the saved approval graph")
            edge = next(edge for edge in graph["edges"] if cell_id("edge", edge["id"]) == identifier)
            endpoints[edge["id"]] = {"source": cell.get("source"), "target": cell.get("target")}
        if original.get("vertex") != "1" and (cell.get("value") or "") != (original.get("value") or ""):
            edge_id = next((edge["id"] for edge in graph["edges"] if cell_id("edge", edge["id"]) == identifier), None)
            edge = original_edges.get(edge_id)
            label = (cell.get("value") or "").strip().lower()
            edge_source = endpoints.get(edge_id, {}).get("source") if edge else None
            source_kind = node_by_cell.get(edge_source, {}).get("kind") if edge_source else None
            source_kind = source_kind or node_kinds.get(edge["source"] if edge else None)
            if source_kind != "approval":
                if not edge or source_kind != "condition" or edge.get("default"):
                    raise ValueError("Only approval or condition connection labels can be edited directly")
                expression = parse_condition_label(cell.get("value") or "", field_labels, field_types)
                rules[edge_id] = _rule_fields(expression)
                continue
            if label in {"approve", "同意"}:
                decisions[edge_id] = "approve"
            elif label in {"reject", "驳回"}:
                decisions[edge_id] = "reject"
            else:
                raise ValueError("Approval connection label must be approve or reject")
        if original.get("vertex") == "1" and (cell.get("value") or "") != original.get("value"):
            label = (cell.get("value") or "").strip()
            if len(label) > 120:
                raise ValueError("节点名称最多 120 个字符")
            labels[identifier] = label or None

    nodes = []
    for index, node in enumerate(graph["nodes"]):
        identifier = cell_id("node", node["id"])
        cell = cells.get(identifier)
        if cell is None:
            continue
        geometry = cell.find("mxGeometry")
        if geometry is None or geometry.get("relative") not in (None, "0"):
            raise ValueError("Invalid node geometry")
        position = NodePosition(x=geometry.get("x", "0"), y=geometry.get("y", "0")).model_dump()
        if position != node_position(node, index):
            node = {**node, "position": position}
        if identifier in labels:
            node = {**node, "label": labels[identifier]}
        nodes.append(node)
    nodes.extend(unknown_nodes)
    node_ids = {node["id"] for node in nodes}
    node_by_cell = {cell_id("node", node["id"]): node for node in nodes}
    node_by_cell.update(unknown_node_cells)
    edges = [{**edge,
              "source": node_by_cell.get(endpoints[edge["id"]]["source"], {}).get("id", edge["source"]),
              "target": node_by_cell.get(endpoints[edge["id"]]["target"], {}).get("id", edge["target"])}
             if edge["id"] in endpoints else edge
             for edge in graph["edges"] if cell_id("edge", edge["id"]) in cells]
    edges = [edge for edge in edges
             if edge["source"] in node_ids and edge["target"] in node_ids]
    rewired_edges = {edge["id"]: edge for edge in edges}
    for edge_id, endpoint in endpoints.items():
        edge = rewired_edges.get(edge_id)
        source = node_by_cell.get(endpoint["source"])
        target = node_by_cell.get(endpoint["target"])
        if edge is None or source is None or target is None:
            raise ValueError("Canvas connection has an unsupported source or target")
        siblings = [item for item in edges if item["id"] != edge_id and item["source"] == source["id"]]
        _validate_reconnected_edge(source, target, siblings)
        if edge["source"] == original_sources[edge_id]:
            continue
        if node_kinds[original_sources[edge_id]] == source["kind"]:
            if source["kind"] == "condition":
                if edge.get("default") and any(item.get("default") for item in siblings):
                    edge.pop("default", None)
                    edge.update({"priority": max((item.get("priority") or 0 for item in siblings), default=0) + 1,
                                 "rule": {"field": "", "operator": "ge", "value": "", "value_type": "number"}})
                elif not edge.get("default") and any(item.get("priority") == edge.get("priority") for item in siblings):
                    edge["priority"] = max((item.get("priority") or 0 for item in siblings), default=0) + 1
            elif source["kind"] == "approval" and any(
                    item.get("decision") == edge.get("decision") for item in siblings):
                decisions_in_use = {item.get("decision") for item in siblings}
                edge["decision"] = "reject" if "approve" in decisions_in_use else "approve"
            continue
        for key in ("decision", "default", "priority", "rule", "additional_rules", "rule_logic", "rule_group"):
            edge.pop(key, None)
        if source["kind"] == "approval":
            decisions_in_use = {item.get("decision") for item in siblings}
            if "approve" not in decisions_in_use:
                edge["decision"] = "approve"
            elif "reject" not in decisions_in_use:
                edge["decision"] = "reject"
        elif source["kind"] == "condition":
            if edge_id not in rules and not any(item.get("default") for item in siblings):
                edge["default"] = True
            else:
                edge.update({"priority": max((item.get("priority") or 0 for item in siblings), default=0) + 1,
                             "rule": {"field": "", "operator": "ge", "value": "", "value_type": "number"}})
    edges = list(rewired_edges.values())
    edges = [{**edge, "decision": decisions[edge["id"]]} if edge["id"] in decisions else edge
             for edge in edges]
    edges = [{**edge, **rules[edge["id"]]} if edge["id"] in rules else edge
             for edge in edges]
    existing_sources = {edge["source"] for edge in edges}
    existing_edge_ids = {edge["id"] for edge in edges}
    for cell in unknown_edges:
        source = node_by_cell.get(cell.get("source"))
        target = node_by_cell.get(cell.get("target"))
        if source is None or target is None or source["kind"] not in ("start", "transition", "approval", "condition"):
            raise ValueError("New canvas connection has an unsupported source or target")
        siblings = [item for item in edges if item["source"] == source["id"]]
        _validate_reconnected_edge(source, target, siblings)
        base_edge_id = "drawio-" + (cell.get("id") or "new")
        new_edge_id = base_edge_id
        suffix = 2
        while new_edge_id in existing_edge_ids:
            new_edge_id = f"{base_edge_id}-{suffix}"
            suffix += 1
        existing_edge_ids.add(new_edge_id)
        edge = {"id": new_edge_id,
                "source": source["id"], "target": target["id"]}
        if source["kind"] == "approval":
            decisions_in_use = {item.get("decision") for item in edges if item["source"] == source["id"]}
            if "approve" not in decisions_in_use:
                edge["decision"] = "approve"
            elif "reject" not in decisions_in_use:
                edge["decision"] = "reject"
            else:
                raise ValueError("Approval nodes can have only approve and reject exits")
        elif source["kind"] == "condition":
            label = (cell.get("value") or "").strip()
            siblings = [item for item in edges if item["source"] == source["id"]]
            has_default = any(item.get("default") for item in siblings)
            if label.lower() in {"default", "other", "\u5176\u4ed6\u60c5\u51b5"}:
                if has_default:
                    raise ValueError("Condition nodes can have only one default exit")
                edge["default"] = True
            elif not label and not has_default:
                edge["default"] = True
            else:
                existing_rules = [item for item in siblings if not item.get("default")]
                edge["priority"] = max((item.get("priority") or 0 for item in existing_rules), default=0) + 1
                edge.update(_rule_fields(parse_condition_label(label, field_labels, field_types)
                                         if label else {"field": "", "operator": "ge", "value": "",
                                                        "value_type": "number"}))
        elif source["id"] in existing_sources:
            raise ValueError("Canvas connection violates WKF node exits")
        edges.append(edge)
        existing_sources.add(source["id"])
    return {**graph, "nodes": nodes, "edges": edges}
