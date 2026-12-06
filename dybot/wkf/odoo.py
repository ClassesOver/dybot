"""Read approval inputs and publish snapshots via standard Odoo JSON-RPC."""

import json
import math
import os
import re
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import ForeignKey, Integer, JSON, String, Text, UniqueConstraint, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.runtime.runner import CheckError, RPC_ERRORS, odoo_connection, odoo_rpc
from dybot.runtime.store import Base
from dybot.wkf.graph import edge_rules

ACTIVITY_TYPES = {"wkf_activity_start", "wkf_activity_approve", "wkf_activity_done"}
OPERATORS = {"=", "!=", "<", "<=", ">", ">="}
INTERFACE_FIELDS = {"wkf_task", "approve_task", "wkf_state", "submit_employee"}
FIELD_VALUE_TYPES = {
    str: {"char", "text", "selection", "date", "datetime"},
    bool: {"boolean"},
    int: {"integer", "float", "monetary"},
    float: {"float", "monetary", "integer"},
}

_GUARD = Lock()
_TARGET_LOCKS: dict[tuple[str, str], Lock] = {}


def _target_lock(environment_id: str, model_name: str) -> Lock:
    key = (environment_id, model_name)
    with _GUARD:
        lock = _TARGET_LOCKS.get(key)
        if lock is None:
            lock = Lock()
            _TARGET_LOCKS[key] = lock
        return lock


class ReadContract(Base):
    __tablename__ = "approval_read_contracts"

    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), primary_key=True)
    model_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    settings: Mapped[dict] = mapped_column(JSON)


class ApprovalPublication(Base):
    __tablename__ = "approval_publications"
    __table_args__ = (
        UniqueConstraint("environment_id", "snapshot_id", name="uq_approval_publication_snapshot"),
    )

    workflow_id: Mapped[str] = mapped_column(ForeignKey("approval_workflows.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), index=True)
    model_name: Mapped[str] = mapped_column(String(80), index=True)
    snapshot_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    definition: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    staging: Mapped[dict] = mapped_column(JSON, default=dict)


class ReadSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: dict[str, Annotated[str, Field(pattern=r"^[a-z_][a-z0-9_]*$")]] = Field(default_factory=dict)
    field_types: dict[str, Literal["number", "text", "boolean", "date", "datetime", "many2one"]] = Field(default_factory=dict)
    roles: dict[str, Annotated[int, Field(strict=True, gt=0, le=2147483647)]] = Field(default_factory=dict)
    publisher: "PublishAccount | None" = None

    @model_validator(mode="after")
    def validate_field_types(self):
        if set(self.field_types) - self.fields.keys():
            raise ValueError("Field types must refer to registered approval fields")
        return self


FORBIDDEN_PUBLISHER_PASSWORD_PREFIXES = (
    "DYBOT_", "DY_", "PYTHON", "PYTEST_", "LD_", "DYLD_",
    "NODE_", "PLAYWRIGHT_", "UV_", "PIP_", "SSL_", "REQUESTS_", "CURL_",
    "AWS_", "GITHUB_",
)
FORBIDDEN_PUBLISHER_PASSWORD_REFS = frozenset({
    "DATABASE_URL", "SECRET_KEY", "PATH", "HOME", "USERPROFILE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
})


def is_allowed_publisher_password_ref(password_ref: str | None) -> bool:
    if not isinstance(password_ref, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", password_ref):
        return False
    upper = password_ref.upper()
    if upper in FORBIDDEN_PUBLISHER_PASSWORD_REFS or upper.startswith(FORBIDDEN_PUBLISHER_PASSWORD_PREFIXES):
        return False
    return True


def _resolve_publisher_password(publisher: "PublishAccount") -> str | None:
    if not is_allowed_publisher_password_ref(publisher.password_ref):
        raise PublicationUnavailable("Invalid publisher password_ref")
    return os.environ.get(publisher.password_ref)


class PublishAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    login: str = Field(min_length=1, max_length=254)
    password_ref: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

    @field_validator("password_ref")
    @classmethod
    def check_password_ref(cls, value: str) -> str:
        if not is_allowed_publisher_password_ref(value):
            raise ValueError("password_ref cannot reference reserved or system environment variables")
        return value


class ApprovalReadError(ValueError):
    pass


class PublicationUnavailable(ValueError):
    pass


def _resolve_model_id(execute, model_name: str) -> int:
    if model_name == "hrp.base.wkf.interface":
        raise ApprovalReadError("Unknown approval model.")
    rows = execute(
        "ir.model", "search_read",
        [[["model", "=", model_name], ["transient", "=", False]]],
        {"fields": ["id", "model"], "limit": 2},
    )
    if not isinstance(rows, list):
        raise PublicationUnavailable("Invalid Odoo model lookup response.")
    if len(rows) != 1 or not isinstance(rows[0], dict) or type(rows[0].get("id")) is not int:
        raise ApprovalReadError("Unknown approval model.")
    return rows[0]["id"]


def _resolve_managed_active(managed_by_snapshot: dict[int, ApprovalPublication], active_ids: set[int]):
    if active_ids - set(managed_by_snapshot):
        raise ApprovalReadError("The target model has an active workflow outside this publication.")
    if len(active_ids) > 1:
        raise ApprovalReadError("The target model has multiple active published revisions.")
    return managed_by_snapshot[next(iter(active_ids))] if active_ids else None


def _lookup_id(execute, family: str, code: str) -> int:
    rows = execute(
        "dy.base.lookup.value", "search_read",
        [[["lookup_type_id.code", "=", family], ["code", "=", code]]],
        {"fields": ["id"], "limit": 2},
    )
    if not isinstance(rows, list):
        raise PublicationUnavailable("Invalid Odoo lookup response.")
    if len(rows) != 1 or not isinstance(rows[0], dict) or type(rows[0].get("id")) is not int:
        raise ApprovalReadError(f"Missing or ambiguous workflow lookup: {code}")
    return rows[0]["id"]


def _format_domain(domain: list) -> str:
    tokens = []
    has_operators = any(item in ("&", "|") for item in domain if isinstance(item, str))
    pending = 1 if has_operators else 0
    for item in domain:
        if isinstance(item, str) and item in ("&", "|"):
            if not has_operators or pending == 0:
                raise ApprovalReadError("Invalid approval domain expression.")
            pending += 1
            tokens.append(item)
            continue
        if not isinstance(item, (list, tuple)) or len(item) != 3:
            raise ApprovalReadError("Invalid approval domain clause.")
        if has_operators:
            if pending == 0:
                raise ApprovalReadError("Invalid approval domain expression.")
            pending -= 1
        column, operator, value = item
        if (not isinstance(column, str) or not re.fullmatch(r"[a-z_][a-z0-9_]*", column)
                or operator not in OPERATORS):
            raise ApprovalReadError(f"Unsupported approval field or operator: {column}")
        if type(value) not in FIELD_VALUE_TYPES or (type(value) is float and not math.isfinite(value)):
            raise ApprovalReadError(f"Unsupported approval field or operator: {column}")
        tokens.append((column, operator, value))
    if has_operators and pending != 0:
        raise ApprovalReadError("Invalid approval domain expression.")
    return repr(tokens)


def _validate_wire_definition(definition: dict) -> dict[str, str]:
    activities = definition.get("activities")
    transitions = definition.get("transitions")
    if not isinstance(activities, list) or not isinstance(transitions, list):
        raise ApprovalReadError("Invalid approval publication payload.")
    kinds = {item["id"]: item["type_code"] for item in activities}
    if (len(kinds) != len(activities) or set(kinds.values()) - ACTIVITY_TYPES
            or list(kinds.values()).count("wkf_activity_start") != 1
            or list(kinds.values()).count("wkf_activity_done") != 1
            or len(transitions) > 512):
        raise ApprovalReadError("Invalid activity types or route count.")
    sequences = set()
    for route in transitions:
        source, destination = route["from_activity"], route["to_activity"]
        sequence = route["sequence"]
        expected_signal = "approve" if kinds.get(source) == "wkf_activity_approve" else False
        if (source not in kinds or destination not in kinds
                or kinds[source] == "wkf_activity_done"
                or kinds[destination] == "wkf_activity_start"
                or route["signal"] != expected_signal
                or type(sequence) is not int or not 1 <= sequence <= 2147483647
                or sequence in sequences):
            raise ApprovalReadError("Invalid approval transition.")
        sequences.add(sequence)
        _format_domain(route["domain"])
    return kinds


def _validate_target_fields(execute, model_name: str, transitions: list):
    fields_meta = execute(model_name, "fields_get", [], {"attributes": ["type", "store"]})
    if not isinstance(fields_meta, dict):
        raise PublicationUnavailable("Invalid Odoo field metadata response.")
    if not INTERFACE_FIELDS.issubset(fields_meta.keys()):
        raise ApprovalReadError("Target model lacks the approval interface.")
    for route in transitions:
        for item in route["domain"]:
            if isinstance(item, str) and item in ("&", "|"):
                continue
            column, operator, value = item
            field = fields_meta.get(column)
            field_type = field.get("type") if isinstance(field, dict) else None
            value_type_supported = field_type in FIELD_VALUE_TYPES.get(type(value), set())
            relation_supported = (
                field_type == "many2one" and operator in ("=", "!=")
                and (type(value) is int or value is False)
            )
            if (not isinstance(field, dict) or not field.get("store") or operator not in OPERATORS
                    or not (value_type_supported or relation_supported)
                    or (type(value) is float and not math.isfinite(value))
                    or (field.get("type") == "integer" and value != int(value))):
                raise ApprovalReadError(f"Unsupported approval field or operator: {column}")


def _cleanup_staging(execute, staging: dict):
    snapshot_id = staging.get("snapshot_id")
    if type(snapshot_id) is int:
        found = execute(
            "hrp.base.wkf", "search_read",
            [[["id", "=", snapshot_id], ["is_active", "=", False]]],
            {"fields": ["id"]},
        )
        if isinstance(found, list) and found:
            execute("hrp.base.wkf", "unlink", [[snapshot_id]], {})
    for model, key in (
        ("hrp.base.wkf.condition.line", "condition_line_ids"),
        ("hrp.base.wkf.condition", "condition_ids"),
        ("hrp.base.wkf.role", "role_ids"),
    ):
        ids = [item for item in staging.get(key, []) if type(item) is int]
        if ids:
            existing = execute(model, "search_read", [[["id", "in", ids]]], {"fields": ["id"]})
            present = [row["id"] for row in existing] if isinstance(existing, list) else []
            if present:
                execute(model, "unlink", [present], {})


def _set_publication_status(engine, workflow_id: str, revision: int, status: str, staging: dict | None = None):
    with Session(engine) as db, db.begin():
        row = db.get(ApprovalPublication, (workflow_id, revision))
        if row is not None:
            row.status = status
            if staging is not None:
                row.staging = dict(staging)


def _delete_publication_row(engine, workflow_id: str, revision: int):
    with Session(engine) as db, db.begin():
        row = db.get(ApprovalPublication, (workflow_id, revision))
        if row is not None:
            db.delete(row)


def read_publication_status(engine, environment, publisher, workflow_id, model_name):
    with Session(engine) as db:
        rows = list(db.scalars(
            select(ApprovalPublication).where(ApprovalPublication.workflow_id == workflow_id)
        ))
    for row in rows:
        if row.environment_id != environment.id or row.model_name != model_name:
            raise ApprovalReadError("Published workflow model cannot change.")
    managed_by_snapshot = {
        row.snapshot_id: row for row in rows if row.status in ("built", "published")
    }
    try:
        with odoo_rpc(
            environment, login=publisher.login, password=_resolve_publisher_password(publisher),
        ) as (_, execute):
            model_id = _resolve_model_id(execute, model_name)
            active_rows = execute(
                "hrp.base.wkf", "search_read",
                [[["model", "=", model_id], ["is_active", "=", True]]],
                {"fields": ["id"]},
            )
    except CheckError as exc:
        raise PublicationUnavailable(str(exc)) from exc
    except ApprovalReadError:
        raise
    except RPC_ERRORS as exc:
        raise PublicationUnavailable("Odoo publication status unavailable.") from exc
    if not isinstance(active_rows, list) or any(
        not isinstance(item, dict) or type(item.get("id")) is not int for item in active_rows
    ):
        raise PublicationUnavailable("Invalid Odoo publication status.")
    active_ids = {item["id"] for item in active_rows}
    active_row = _resolve_managed_active(managed_by_snapshot, active_ids)
    if active_row is not None and active_row.status == "built":
        _set_publication_status(engine, workflow_id, active_row.revision, "published", {})
    return active_row.revision if active_row is not None else 0


def deactivate_definition(engine, environment, publisher, workflow_id, model_name, expected_revision):
    with _target_lock(environment.id, model_name):
        with Session(engine) as db:
            rows = list(db.scalars(select(ApprovalPublication).where(
                ApprovalPublication.workflow_id == workflow_id,
                ApprovalPublication.environment_id == environment.id,
                ApprovalPublication.model_name == model_name,
                ApprovalPublication.status.in_(("built", "published")),
            )))
        by_snapshot = {row.snapshot_id: row for row in rows}
        try:
            with odoo_rpc(
                environment, login=publisher.login, password=_resolve_publisher_password(publisher), retry=False,
            ) as (_, execute):
                model_id = _resolve_model_id(execute, model_name)
                active_rows = execute(
                    "hrp.base.wkf", "search_read",
                    [[["model", "=", model_id], ["is_active", "=", True]]],
                    {"fields": ["id"]},
                )
                if not isinstance(active_rows, list) or any(
                    not isinstance(item, dict) or type(item.get("id")) is not int for item in active_rows
                ):
                    raise PublicationUnavailable("Invalid Odoo publication status.")
                active = _resolve_managed_active(by_snapshot, {item["id"] for item in active_rows})
                if active is None:
                    prior = next((row for row in rows
                                  if row.revision == expected_revision and row.status == "published"), None)
                    return 0, prior.snapshot_id if prior is not None else None
                if active.revision != expected_revision:
                    return active.revision, None
                if active.status == "built":
                    _set_publication_status(engine, workflow_id, active.revision, "published", {})
                if execute("hrp.base.wkf", "write", [[active.snapshot_id], {"is_active": False}], {}) is not True:
                    raise PublicationUnavailable("Invalid Odoo workflow deactivation response.")
                return 0, active.snapshot_id
        except CheckError as exc:
            raise PublicationUnavailable(str(exc)) from exc
        except ApprovalReadError:
            raise
        except RPC_ERRORS as exc:
            raise PublicationUnavailable("Odoo deactivation response unavailable. Retry the same revision.") from exc


def publish_definition(engine, environment, publisher, payload):
    workflow_id = payload["workflow_id"]
    model_name = payload["model_name"]
    revision = payload["revision"]
    expected = payload["expected_active_revision"]
    if (not re.fullmatch(r"[0-9a-f]{32}", workflow_id)
            or type(revision) is not int or not 1 <= revision <= 2147483647
            or type(expected) is not int or not 0 <= expected <= 2147483647):
        raise ApprovalReadError("Invalid workflow revision.")
    definition = payload["definition"]
    wire_definition = {
        **definition,
        "transitions": [{**route, "signal": route["signal"] or False} for route in definition["transitions"]],
    }
    kinds = _validate_wire_definition(wire_definition)
    encoded = json.dumps(wire_definition, sort_keys=True, allow_nan=False)

    with _target_lock(environment.id, model_name):
        with Session(engine) as db:
            rows = list(db.scalars(
                select(ApprovalPublication).where(ApprovalPublication.workflow_id == workflow_id)
            ))
        for row in rows:
            if row.environment_id != environment.id or row.model_name != model_name:
                raise ApprovalReadError("Published workflow model cannot change.")
        by_revision = {row.revision: row for row in rows}
        existing = by_revision.get(revision)
        if existing is not None and existing.definition != encoded:
            raise ApprovalReadError("Published revision has a different definition.")

        try:
            with odoo_rpc(
                environment, login=publisher.login, password=_resolve_publisher_password(publisher), retry=False,
            ) as (_, execute):
                model_id = _resolve_model_id(execute, model_name)
                if existing is not None and existing.status == "published":
                    found = execute(
                        "hrp.base.wkf", "search_read",
                        [[["id", "=", existing.snapshot_id], ["model", "=", model_id]]],
                        {"fields": ["id"]},
                    )
                    if not isinstance(found, list) or len(found) != 1:
                        raise ApprovalReadError("Published workflow snapshot is missing in Odoo.")
                    return {
                        "status": "published", "workflow_id": workflow_id,
                        "revision": revision, "snapshot_id": existing.snapshot_id,
                    }

                _validate_target_fields(execute, model_name, wire_definition["transitions"])

                for stale in [row for row in rows if row.status == "building"]:
                    _cleanup_staging(execute, stale.staging or {})
                    _delete_publication_row(engine, workflow_id, stale.revision)
                    if stale.revision == revision:
                        existing = None
                rows = [row for row in rows if row.status != "building"]

                workflows = execute(
                    "hrp.base.wkf", "search_read",
                    [[["model", "=", model_id]]],
                    {"fields": ["id", "is_active", "sequence"]},
                )
                if not isinstance(workflows, list) or any(
                    not isinstance(item, dict) or type(item.get("id")) is not int for item in workflows
                ):
                    raise PublicationUnavailable("Invalid Odoo workflow list response.")
                active_ids = {item["id"] for item in workflows if item.get("is_active")}
                managed_by_snapshot = {
                    row.snapshot_id: row for row in rows if row.status in ("built", "published")
                }

                if existing is not None and existing.status == "built":
                    if active_ids - set(managed_by_snapshot):
                        raise ApprovalReadError("The target model has an active workflow outside this publication.")
                    if existing.snapshot_id in active_ids:
                        others = sorted(active_ids - {existing.snapshot_id})
                        if others:
                            execute("hrp.base.wkf", "write", [others, {"is_active": False}], {})
                        _set_publication_status(engine, workflow_id, revision, "published", {})
                        return {
                            "status": "published", "workflow_id": workflow_id,
                            "revision": revision, "snapshot_id": existing.snapshot_id,
                        }
                    active_row = _resolve_managed_active(managed_by_snapshot, active_ids)
                    current = active_row.revision if active_row is not None else 0
                    if expected != current or revision <= current:
                        return {"status": "conflict", "active_revision": current}
                    if active_ids:
                        execute("hrp.base.wkf", "write", [sorted(active_ids), {"is_active": False}], {})
                    execute("hrp.base.wkf", "write", [[existing.snapshot_id], {"is_active": True}], {})
                    _set_publication_status(engine, workflow_id, revision, "published", {})
                    return {
                        "status": "published", "workflow_id": workflow_id,
                        "revision": revision, "snapshot_id": existing.snapshot_id,
                    }

                active_row = _resolve_managed_active(managed_by_snapshot, active_ids)
                current = active_row.revision if active_row is not None else 0
                if expected != current or revision <= current:
                    return {"status": "conflict", "active_revision": current}

                activities = wire_definition["activities"]
                transitions = wire_definition["transitions"]
                has_approval = "wkf_activity_approve" in kinds.values()
                activity_types = {
                    "wkf_activity_start": _lookup_id(execute, "wkf_activity_type", "wkf_activity_start"),
                    "wkf_activity_done": _lookup_id(execute, "wkf_activity_type", "wkf_activity_done"),
                }
                signal_types = {}
                if has_approval:
                    activity_types["wkf_activity_approve"] = _lookup_id(
                        execute, "wkf_activity_type", "wkf_activity_approve",
                    )
                    signal_types["wkf_signal_approve"] = _lookup_id(
                        execute, "wkf_signal_type", "wkf_signal_approve",
                    )
                    signal_types["wkf_signal_refuse"] = _lookup_id(
                        execute, "wkf_signal_type", "wkf_signal_refuse",
                    )

                role_sources = {}
                role_ids = sorted({
                    item["wkf_role_id"] for item in activities if item["type_code"] == "wkf_activity_approve"
                })
                if role_ids:
                    fetched_roles = execute(
                        "hrp.base.wkf.role", "read", [role_ids],
                        {"fields": ["id", "name", "value_type", "employee_ids"]},
                    )
                    if not isinstance(fetched_roles, list):
                        raise PublicationUnavailable("Invalid Odoo role response.")
                    role_sources = {row["id"]: row for row in fetched_roles if isinstance(row, dict) and "id" in row}
                    for item in activities:
                        if item["type_code"] != "wkf_activity_approve":
                            continue
                        source_role = role_sources.get(item["wkf_role_id"])
                        if (source_role is None or source_role.get("value_type") != "static"
                                or not source_role.get("employee_ids")):
                            raise ApprovalReadError(
                                f"An approval node requires a nonempty static role: {item['id']}"
                            )

                sequence = max(
                    [0] + [item["sequence"] for item in workflows if type(item.get("sequence")) is int]
                ) + 1
                snapshot_id = execute("hrp.base.wkf", "create", [{
                    "name": payload["name"], "model": model_id, "is_active": False, "sequence": sequence,
                }], {})
                if type(snapshot_id) is not int or snapshot_id < 1:
                    raise PublicationUnavailable("Invalid Odoo workflow create response.")

                staging = {
                    "snapshot_id": snapshot_id,
                    "condition_line_ids": [],
                    "condition_ids": [],
                    "role_ids": [],
                }
                with Session(engine) as db, db.begin():
                    db.add(ApprovalPublication(
                        workflow_id=workflow_id,
                        revision=revision,
                        environment_id=environment.id,
                        model_name=model_name,
                        snapshot_id=snapshot_id,
                        status="building",
                        definition=encoded,
                        actor=payload["actor"],
                        request_id=payload["request_id"],
                        staging=dict(staging),
                    ))

                try:
                    copied_roles: dict[int, int] = {}
                    activity_ids: dict[str, int] = {}
                    approve_signals: dict[str, int] = {}
                    for item in activities:
                        key = item["id"]
                        kind = kinds[key]
                        values: dict[str, object] = {
                            "wkf_id": snapshot_id,
                            "name": item.get("name") or key,
                            "type": activity_types[kind],
                        }
                        if kind == "wkf_activity_approve":
                            role_id = item["wkf_role_id"]
                            copied_id = copied_roles.get(role_id)
                            if copied_id is None:
                                source_role = role_sources[role_id]
                                copied_id = execute("hrp.base.wkf.role", "create", [{
                                    "name": f"{source_role['name']} [dybot {workflow_id} r{revision}]",
                                    "value_type": "static",
                                    "employee_ids": [[6, 0, list(source_role["employee_ids"])]],
                                }], {})
                                if type(copied_id) is not int or copied_id < 1:
                                    raise PublicationUnavailable("Invalid Odoo role create response.")
                                copied_roles[role_id] = copied_id
                                staging["role_ids"].append(copied_id)
                            values.update(approver_type="role", wkf_role_id=copied_id)
                        created_activity = execute("hrp.base.wkf.activity", "create", [values], {})
                        if type(created_activity) is not int or created_activity < 1:
                            raise PublicationUnavailable("Invalid Odoo activity create response.")
                        activity_ids[key] = created_activity
                        if kind == "wkf_activity_approve":
                            for label, code in (
                                ("Approve", "wkf_signal_approve"),
                                ("Refuse", "wkf_signal_refuse"),
                            ):
                                created_signal = execute("hrp.base.wkf.signal", "create", [{
                                    "name": label,
                                    "type": signal_types[code],
                                    "wkf_activity_id": created_activity,
                                }], {})
                                if type(created_signal) is not int or created_signal < 1:
                                    raise PublicationUnavailable("Invalid Odoo signal create response.")
                                if label == "Approve":
                                    approve_signals[key] = created_signal

                    for route in transitions:
                        source = route["from_activity"]
                        destination = route["to_activity"]
                        condition_id: int | bool = False
                        if route["domain"]:
                            detailed_condition = _format_domain(route["domain"])
                            label = " / ".join(route["edge_ids"])
                            created_condition = execute("hrp.base.wkf.condition", "create", [{
                                "name": f"{label} [dybot {workflow_id} r{revision}]",
                                "model_id": model_id,
                                "condition_logic": False,
                            }], {})
                            if type(created_condition) is not int or created_condition < 1:
                                raise PublicationUnavailable("Invalid Odoo condition create response.")
                            staging["condition_ids"].append(created_condition)
                            created_line = execute("hrp.base.wkf.condition.line", "create", [{
                                "condition_head_id": created_condition,
                                "numero": 1,
                                "condition_type": "custom",
                                "condition_classification": "common",
                                "detailed_condition": detailed_condition,
                            }], {})
                            if type(created_line) is not int or created_line < 1:
                                raise PublicationUnavailable("Invalid Odoo condition line create response.")
                            staging["condition_line_ids"].append(created_line)
                            condition_id = created_condition

                        created_transition = execute("hrp.base.wkf.transition", "create", [{
                            "name": " / ".join(route["edge_ids"]),
                            "from_activity_id": activity_ids[source],
                            "to_activity_id": activity_ids[destination],
                            "sequence": route["sequence"],
                            "signal": approve_signals.get(source, False),
                            "condition": condition_id,
                        }], {})
                        if type(created_transition) is not int or created_transition < 1:
                            raise PublicationUnavailable("Invalid Odoo transition create response.")
                except Exception:
                    _set_publication_status(engine, workflow_id, revision, "building", staging)
                    try:
                        _cleanup_staging(execute, staging)
                    except RPC_ERRORS:
                        pass
                    else:
                        _delete_publication_row(engine, workflow_id, revision)
                    raise

                _set_publication_status(engine, workflow_id, revision, "built", {})
                if active_ids:
                    execute("hrp.base.wkf", "write", [sorted(active_ids), {"is_active": False}], {})
                execute("hrp.base.wkf", "write", [[snapshot_id], {"is_active": True}], {})
                _set_publication_status(engine, workflow_id, revision, "published", {})
                return {
                    "status": "published", "workflow_id": workflow_id,
                    "revision": revision, "snapshot_id": snapshot_id,
                }
        except CheckError as exc:
            raise PublicationUnavailable(str(exc)) from exc
        except ApprovalReadError:
            raise
        except RPC_ERRORS as exc:
            raise PublicationUnavailable(
                "Odoo publication response unavailable. Retry the same request."
            ) from exc


def read_inputs(environment, model_name, record_id, graph, settings):
    fields = {rule.field for edge in graph.edges for rule in edge_rules(edge)}
    missing = fields - settings.fields.keys()
    if missing:
        raise ApprovalReadError("Unregistered approval fields: " + ", ".join(sorted(missing)))
    roles = {node.assignee_ref for node in graph.nodes if node.kind == "approval"}
    missing = roles - settings.roles.keys()
    if missing:
        raise ApprovalReadError("Unregistered approval roles: " + ", ".join(sorted(missing)))

    try:
        with odoo_connection(environment) as (_, read):
            columns = sorted({settings.fields[field] for field in fields})
            records = read(model_name, [record_id], columns or ["id"])
            if len(records) != 1 or records[0].get("id") != record_id:
                raise ApprovalReadError("Odoo record unavailable")
            record = records[0]
            values = {}
            for field, column in settings.fields.items():
                if field not in fields or column not in record:
                    continue
                value = record[column]
                if (isinstance(value, (list, tuple)) and len(value) == 2
                        and type(value[0]) is int and isinstance(value[1], str)):
                    value = value[0]
                values[field] = value
            groups = {}
            if roles:
                ids = sorted({settings.roles[role] for role in roles})
                rows = read("hrp.base.wkf.role", ids, ["value_type", "employee_ids"])
                by_id = {row["id"]: row for row in rows}
                for role in sorted(roles):
                    row = by_id.get(settings.roles[role])
                    if row is None or row.get("value_type") != "static":
                        raise ApprovalReadError(f"Odoo role unavailable or unsupported: {role}")
                    groups[role] = [f"hr.employee:{employee}" for employee in row["employee_ids"]]
    except CheckError as exc:
        raise ApprovalReadError(str(exc)) from exc
    except ApprovalReadError:
        raise
    except RPC_ERRORS as exc:
        raise ApprovalReadError("odoo_rpc_failed") from exc
    return values, groups
