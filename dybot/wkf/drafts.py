"""Environment-authorized approval drafts shared by the workbench and MCP."""

from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import JSON, ForeignKey, ForeignKeyConstraint, String, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from dybot.wkf.graph import ApprovalGraph, Decision, DraftGraph, Edge, Node, simulate
from dybot.wkf.odoo import (
    ApprovalReadError, PublicationUnavailable, ReadContract, ReadSettings, deactivate_definition, publish_definition, read_inputs,
    read_publication_status,
)
from dybot.wkf.publication import compile_definition
from dybot.runtime.store import Base, Environment, EnvironmentGrant, User


def executable_graph(value):
    try:
        return ApprovalGraph.model_validate(value)
    except ValidationError as exc:
        raise ApprovalReadError(exc.errors()[0]["msg"]) from exc


class Workflow(Base):
    __tablename__ = "approval_workflows"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    environment_id: Mapped[str] = mapped_column(ForeignKey("environments.id"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    model_name: Mapped[str] = mapped_column(String(80))
    current_revision: Mapped[int]

    def public(self):
        return {
            "id": self.id, "environment_id": self.environment_id, "name": self.name,
            "model_name": self.model_name, "current_revision": self.current_revision,
            "edit_path": f"/?workflow={self.id}",
        }


class Revision(Base):
    __tablename__ = "approval_revisions"
    __table_args__ = (UniqueConstraint("username", "request_id", name="uq_approval_revision_request"),)

    workflow_id: Mapped[str] = mapped_column(ForeignKey("approval_workflows.id"), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    request_id: Mapped[str] = mapped_column(String(120))
    graph: Mapped[dict] = mapped_column(JSON)

    def public(self, workflow):
        return {
            **workflow.public(), "revision": self.revision,
            "username": self.username, "graph": self.graph, "issues": DraftGraph.model_validate(self.graph).issues(),
        }


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Value must not contain NUL characters")
    return value


class SaveDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=120)
    graph: DraftGraph

    @field_validator("request_id")
    @classmethod
    def check_request_id(cls, value: str) -> str:
        return _no_nul(value)


class CreateDraft(SaveDraft):
    name: str = Field(min_length=1, max_length=120)
    model_name: str = Field(min_length=1, max_length=80, pattern=r"^[a-z_][a-z0-9_.]*$")

    @field_validator("name")
    @classmethod
    def check_name(cls, value: str) -> str:
        return _no_nul(value)


class UpdateDraft(SaveDraft):
    expected_revision: int = Field(ge=1, lt=2147483647)


class RestoreDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=120)
    expected_revision: int = Field(ge=1, lt=2147483647)
    source_revision: int = Field(ge=1, le=2147483647)

    @field_validator("request_id")
    @classmethod
    def check_request_id(cls, value: str) -> str:
        return _no_nul(value)


class Selection(Base):
    __tablename__ = "approval_selections"
    __table_args__ = (ForeignKeyConstraint(
        ["workflow_id", "revision"], ["approval_revisions.workflow_id", "approval_revisions.revision"],
    ),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(ForeignKey("users.username"))
    workflow_id: Mapped[str] = mapped_column(String(32))
    revision: Mapped[int]
    node_ids: Mapped[list[str]] = mapped_column(JSON)
    edge_ids: Mapped[list[str]] = mapped_column(JSON)


class SelectDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, le=2147483647)
    node_ids: list[str] = Field(default_factory=list)
    edge_ids: list[str] = Field(default_factory=list)


class PutNode(BaseModel):
    operation: Literal["put_node"]
    node: Node


class PutEdge(BaseModel):
    operation: Literal["put_edge"]
    edge: Edge


class RemovePart(BaseModel):
    operation: Literal["remove_node", "remove_edge"]
    id: str


Change = Annotated[PutNode | PutEdge | RemovePart, Field(discriminator="operation")]


class PatchDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(min_length=1, max_length=120)
    expected_revision: int = Field(ge=1, lt=2147483647)
    selection_id: str = Field(min_length=32, max_length=32)
    changes: list[Change] = Field(min_length=1)

    @field_validator("request_id", "selection_id")
    @classmethod
    def check_no_nul(cls, value: str) -> str:
        return _no_nul(value)


class DryRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int | None = Field(default=None, strict=True, gt=0, le=2147483647)
    values: dict[str, object] = Field(default_factory=dict)
    groups: dict[str, list[str]] = Field(default_factory=dict)
    decisions: dict[str, Decision] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_source(self):
        if self.record_id is not None and (self.values or self.groups):
            raise ValueError("Odoo records cannot be combined with sample values or groups")
        return self


class PublishDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(strict=True, ge=1, le=2147483647)
    expected_active_revision: int = Field(strict=True, ge=0, le=2147483647)
    request_id: str = Field(min_length=1, max_length=120)

    @field_validator("request_id")
    @classmethod
    def check_request_id(cls, value: str) -> str:
        return _no_nul(value)


class WorkflowNotFound(ValueError):
    pass


class WorkflowForbidden(ValueError):
    pass


class DraftConflict(ValueError):
    def __init__(self, message, current_revision=None):
        self.current_revision = current_revision
        super().__init__(message)


def access(db, username, environment_id, *, edit=False):
    if "\x00" in environment_id:
        raise WorkflowNotFound("Approval environment not found")
    level = db.scalar(
        select(EnvironmentGrant.approval_access).join(User).where(
            EnvironmentGrant.username == username,
            EnvironmentGrant.environment_id == environment_id,
            User.active.is_(True),
        )
    )
    if level not in ("read", "edit"):
        raise WorkflowNotFound("Approval environment not found")
    if edit and level != "edit":
        raise WorkflowForbidden("Approval editing permission required")
    if edit and not db.get(Environment, environment_id).active:
        raise WorkflowNotFound("Approval environment not found")


class Drafts:
    def __init__(self, engine):
        self.engine = engine

    def grant(self, username, environment_id, level: Literal["read", "edit", "none"]):
        with Session(self.engine) as db, db.begin():
            grant = db.get(EnvironmentGrant, (username, environment_id))
            if grant is None:
                raise WorkflowNotFound("Environment grant required")
            grant.approval_access = None if level == "none" else level
            if level == "none":
                grant.approval_publish = False

    def grant_publication(self, username, environment_id, enabled):
        with Session(self.engine) as db, db.begin():
            access(db, username, environment_id)
            db.get(EnvironmentGrant, (username, environment_id)).approval_publish = enabled

    def list(self, username, environment_id):
        with Session(self.engine) as db:
            access(db, username, environment_id)
            return [flow.public() for flow in db.scalars(
                select(Workflow).where(Workflow.environment_id == environment_id)
                .order_by(Workflow.name, Workflow.id)
            )]

    def catalog(self, username, environment_id, model_name=None):
        with Session(self.engine) as db:
            access(db, username, environment_id)
            if model_name is not None and "\x00" in model_name:
                return {"environment_id": environment_id, "models": []}
            statement = select(ReadContract).where(
                ReadContract.environment_id == environment_id,
            ).order_by(ReadContract.model_name)
            if model_name is not None:
                statement = statement.where(ReadContract.model_name == model_name)
            models = []
            for contract in db.scalars(statement):
                settings = ReadSettings.model_validate(contract.settings)
                models.append({
                    "model_name": contract.model_name,
                    "fields": dict(sorted(settings.fields.items())),
                    "field_types": dict(sorted(settings.field_types.items())),
                    "roles": dict(sorted(settings.roles.items())),
                    "publication_configured": settings.publisher is not None,
                })
            return {"environment_id": environment_id, "models": models}

    def register_read_contract(self, environment_id, model_name, settings: ReadSettings):
        with Session(self.engine) as db, db.begin():
            if db.get(Environment, environment_id) is None:
                raise WorkflowNotFound("Approval environment not found")
            db.merge(ReadContract(environment_id=environment_id, model_name=model_name,
                                  settings=settings.model_dump()))

    def _workflow(self, db, username, workflow_id, environment_id=None, *, edit=False):
        if "\x00" in workflow_id or (environment_id is not None and "\x00" in environment_id):
            raise WorkflowNotFound("Workflow not found")
        flow = db.get(Workflow, workflow_id)
        if flow is None or (environment_id is not None and flow.environment_id != environment_id):
            raise WorkflowNotFound("Workflow not found")
        access(db, username, flow.environment_id, edit=edit)
        return flow

    def get(self, username, workflow_id, revision=None, environment_id=None, *, edit=False):
        if revision is not None and not 1 <= revision <= 2147483647:
            raise WorkflowNotFound("Approval revision not found")
        with Session(self.engine) as db:
            flow = self._workflow(db, username, workflow_id, environment_id, edit=edit)
            item = db.get(Revision, (flow.id, flow.current_revision if revision is None else revision))
            if item is None:
                raise WorkflowNotFound("Approval revision not found")
            return item.public(flow)

    def dry_run(self, username, workflow_id, revision, data: DryRun, environment_id=None):
        item = self.get(username, workflow_id, revision, environment_id)
        graph = executable_graph(item["graph"])
        values, groups = data.values, data.groups
        source = {"type": "sample"}
        if data.record_id is not None:
            with Session(self.engine) as db:
                access(db, username, item["environment_id"])
                environment = db.get(Environment, item["environment_id"])
                if environment is None or not environment.active:
                    raise WorkflowNotFound("Approval environment not found")
                contract = db.get(ReadContract, (item["environment_id"], item["model_name"]))
                if contract is None:
                    raise ApprovalReadError("Odoo approval model is not registered for reads")
                settings = ReadSettings.model_validate(contract.settings)
            values, groups = read_inputs(environment, item["model_name"], data.record_id, graph, settings)
            source = {"type": "odoo", "environment_id": item["environment_id"],
                      "model_name": item["model_name"], "record_id": data.record_id}
        result = simulate(graph, values, groups, data.decisions)
        return {"workflow_id": workflow_id, "revision": revision, "source": source, **result.model_dump()}

    def validate(self, username, workflow_id, revision, environment_id=None, *, target=False):
        item = self.get(username, workflow_id, revision, environment_id)
        graph = executable_graph(item["graph"])
        result = {"workflow_id": workflow_id, "revision": revision, "valid": True}
        if target:
            with Session(self.engine) as db:
                access(db, username, item["environment_id"])
                contract = db.get(ReadContract, (item["environment_id"], item["model_name"]))
                if contract is None:
                    raise ApprovalReadError("Odoo approval model is not registered")
                settings = ReadSettings.model_validate(contract.settings)
            result["definition"] = compile_definition(graph, settings)
        return result

    def _publication_target(self, username, workflow_id, environment_id, revision=None):
        with Session(self.engine) as db:
            flow = self._workflow(db, username, workflow_id, environment_id)
            if not db.get(EnvironmentGrant, (username, flow.environment_id)).approval_publish:
                raise WorkflowForbidden("Approval publication permission required")
            contract = db.get(ReadContract, (flow.environment_id, flow.model_name))
            settings = ReadSettings.model_validate(contract.settings) if contract else ReadSettings()
            payload = {"workflow_id": flow.id, "model_name": flow.model_name, "name": flow.name, "actor": username}
            if revision is not None:
                if type(revision) is not int or not 1 <= revision <= 2147483647:
                    raise WorkflowNotFound("Approval revision not found")
                item = db.get(Revision, (flow.id, revision))
                if item is None:
                    raise WorkflowNotFound("Approval revision not found")
                payload["definition"] = compile_definition(executable_graph(item.graph), settings)
            environment = db.get(Environment, flow.environment_id)
            if not environment.active:
                raise WorkflowNotFound("Approval environment not found")
            publisher = settings.publisher
            if publisher is None:
                raise PublicationUnavailable("Odoo publisher is not registered")
            if publisher.login == environment.login or publisher.password_ref == environment.password_ref:
                raise PublicationUnavailable("Odoo publication requires a separate account and credential")
            return environment, publisher, payload

    def publication_status(self, username, workflow_id, revision, environment_id=None):
        environment, publisher, payload = self._publication_target(
            username, workflow_id, environment_id, revision,
        )
        current = read_publication_status(self.engine, environment, publisher, workflow_id, payload["model_name"])
        return {"environment_id": environment.id, "active_revision": current, "revision": revision}

    def publish(self, username, workflow_id, data: PublishDraft, environment_id=None):
        environment, publisher, payload = self._publication_target(
            username, workflow_id, environment_id, data.revision,
        )
        payload.update(data.model_dump())
        receipt = publish_definition(self.engine, environment, publisher, payload)
        if isinstance(receipt, dict) and receipt.get("status") == "invalid":
            raise ApprovalReadError(receipt.get("detail") or "Odoo rejected the publication")
        if isinstance(receipt, dict) and receipt.get("status") == "conflict":
            current = receipt.get("active_revision")
            if type(current) is int and 0 <= current <= 2147483647:
                raise DraftConflict("Odoo active revision changed", current)
        if (not isinstance(receipt, dict) or receipt.get("status") != "published"
                or receipt.get("workflow_id") != workflow_id
                or type(receipt.get("revision")) is not int or receipt["revision"] != data.revision
                or type(receipt.get("snapshot_id")) is not int or receipt["snapshot_id"] < 1):
            raise PublicationUnavailable("Invalid Odoo publication receipt. Retry the same request.")
        return {"workflow_id": workflow_id, "revision": data.revision, "snapshot_id": receipt["snapshot_id"]}

    def deactivate(self, username, workflow_id, expected_active_revision, environment_id=None):
        environment, publisher, payload = self._publication_target(username, workflow_id, environment_id)
        current, snapshot_id = deactivate_definition(
            self.engine, environment, publisher, workflow_id, payload["model_name"], expected_active_revision,
        )
        if snapshot_id is None:
            raise DraftConflict(f"Odoo active revision changed: {current}", current)
        return {"workflow_id": workflow_id, "revision": expected_active_revision,
                "snapshot_id": snapshot_id, "active_revision": 0}

    def diff(self, username, workflow_id, from_revision, to_revision, environment_id=None):
        before = DraftGraph.model_validate(
            self.get(username, workflow_id, from_revision, environment_id)["graph"],
        ).model_dump(mode="json")
        after = DraftGraph.model_validate(
            self.get(username, workflow_id, to_revision, environment_id)["graph"],
        ).model_dump(mode="json")
        result = {"workflow_id": workflow_id, "from_revision": from_revision, "to_revision": to_revision}
        for kind in ("nodes", "edges"):
            old = {item["id"]: item for item in before[kind]}
            new = {item["id"]: item for item in after[kind]}
            common = old.keys() & new.keys()
            result[kind] = {
                "added": [new[key] for key in new if key not in old],
                "removed": [old[key] for key in old if key not in new],
                "changed": [{"id": key, "before": old[key], "after": new[key]}
                            for key in new if key in common and old[key] != new[key]],
                "order_changed": [key for key in old if key in common] != [key for key in new if key in common],
            }
        return result

    def history(self, username, workflow_id, environment_id=None):
        with Session(self.engine) as db:
            flow = self._workflow(db, username, workflow_id, environment_id)
            rows = db.execute(select(Revision.revision, Revision.username)
                              .where(Revision.workflow_id == flow.id)
                              .order_by(Revision.revision.desc()))
            return [{"revision": revision, "username": author} for revision, author in rows]

    def restore(self, username, workflow_id, data: RestoreDraft):
        source = self.get(username, workflow_id, data.source_revision)
        return self.save(username, workflow_id, UpdateDraft(
            request_id=data.request_id, expected_revision=data.expected_revision, graph=source["graph"],
        ))

    def create_selection(self, username, workflow_id, data: SelectDraft):
        with Session(self.engine) as db, db.begin():
            flow = self._workflow(db, username, workflow_id, edit=True)
            if flow.current_revision != data.expected_revision:
                raise DraftConflict(f"Current approval revision: {flow.current_revision}", flow.current_revision)
            graph = db.get(Revision, (flow.id, data.expected_revision)).graph
            nodes, edges = set(data.node_ids), set(data.edge_ids)
            unknown = (nodes - {node["id"] for node in graph["nodes"]}) | (
                edges - {edge["id"] for edge in graph["edges"]}
            )
            if unknown or not (nodes or edges):
                raise DraftConflict("Select existing nodes or edges" + (f": {', '.join(sorted(unknown))}" if unknown else ""))
            selection = Selection(
                id=uuid4().hex, username=username, workflow_id=flow.id, revision=data.expected_revision,
                node_ids=sorted(nodes), edge_ids=sorted(edges),
            )
            db.add(selection)
            return {"selection_id": selection.id, "revision": selection.revision}

    def _selection(self, db, username, workflow_id, selection_id, environment_id, *, edit=False):
        if "\x00" in selection_id:
            raise WorkflowNotFound("Approval selection not found")
        flow = self._workflow(db, username, workflow_id, environment_id, edit=edit)
        selection = db.get(Selection, selection_id)
        if selection is None or selection.username != username or selection.workflow_id != flow.id:
            raise WorkflowNotFound("Approval selection not found")
        graph = db.get(Revision, (flow.id, selection.revision)).graph
        return flow, selection, graph

    def get_selection(self, username, workflow_id, selection_id, environment_id=None):
        with Session(self.engine) as db:
            flow, selection, graph = self._selection(db, username, workflow_id, selection_id, environment_id)
            return {
                **flow.public(), "selection_id": selection.id, "revision": selection.revision,
                "nodes": [node for node in graph["nodes"] if node["id"] in selection.node_ids],
                "edges": [edge for edge in graph["edges"] if edge["id"] in selection.edge_ids],
            }

    def patch_selection(self, username, workflow_id, data: PatchDraft, environment_id=None):
        with Session(self.engine) as db:
            flow, selection, graph = self._selection(
                db, username, workflow_id, data.selection_id, environment_id, edit=True,
            )
            if data.expected_revision != selection.revision:
                raise DraftConflict("Expected revision does not match the selection", flow.current_revision)
            nodes = {item["id"]: item for item in graph["nodes"]}
            edges = {item["id"]: item for item in graph["edges"]}
            collections = {
                "node": (nodes, set(selection.node_ids)),
                "edge": (edges, set(selection.edge_ids)),
            }
            outside = set()
            seen = set()
            for change in data.changes:
                action, kind = change.operation.split("_")
                parts, selected = collections[kind]
                item = getattr(change, kind).model_dump(mode="json") if action == "put" else None
                identifier = item["id"] if item is not None else change.id
                if (kind, identifier) in seen:
                    raise DraftConflict(f"Multiple operations for {kind} {identifier}")
                seen.add((kind, identifier))
                if identifier in parts and identifier not in selected:
                    outside.add(identifier)
                if action == "put":
                    if (kind == "node" and identifier in parts
                            and "position" not in change.node.model_fields_set):
                        item["position"] = parts[identifier].get("position")
                    if kind == "node" and identifier in parts and "label" not in change.node.model_fields_set:
                        item["label"] = parts[identifier].get("label")
                    parts[identifier] = item
                elif identifier not in parts:
                    raise DraftConflict(f"Unknown {kind} {identifier}")
                else:
                    del parts[identifier]
            if outside:
                raise DraftConflict(f"Objects outside the selection: {', '.join(sorted(outside))}")
            validated = DraftGraph.model_validate({
                **graph, "nodes": list(nodes.values()), "edges": list(edges.values()),
            })
            previous = DraftGraph.model_validate(graph).issues()
            protected = {item["id"] for item in graph["nodes"]} - set(selection.node_ids)
            if any(issue["node_id"] in protected and issue not in previous
                   and issue.get("edge_id") not in selection.edge_ids for issue in validated.issues()):
                raise DraftConflict("A selected change invalidates a node outside the selection")
        return self.save(username, workflow_id, UpdateDraft(
            request_id=data.request_id, expected_revision=data.expected_revision, graph=validated,
        ), environment_id)

    def _replay(self, db, username, data, graph, *, environment_id=None, flow=None):
        saved = db.scalar(select(Revision).where(
            Revision.username == username, Revision.request_id == data.request_id,
        ))
        if saved is None:
            return None
        if flow is None:
            flow = db.get(Workflow, saved.workflow_id)
            matches = (flow.environment_id == environment_id and saved.revision == 1
                       and flow.name == data.name and flow.model_name == data.model_name)
        else:
            matches = (saved.workflow_id == flow.id
                       and saved.revision == data.expected_revision + 1)
        if not matches or DraftGraph.model_validate(saved.graph).model_dump(mode="json") != graph:
            raise DraftConflict("Request ID already used for a different approval edit")
        # A retry returns the original response even after later revisions exist.
        return {**saved.public(flow), "current_revision": saved.revision}

    def create(self, username, environment_id, data: CreateDraft):
        graph = data.graph.model_dump(mode="json")
        try:
            with Session(self.engine) as db, db.begin():
                access(db, username, environment_id, edit=True)
                replay = self._replay(db, username, data, graph, environment_id=environment_id)
                if replay is not None:
                    return replay
                flow = Workflow(id=uuid4().hex, environment_id=environment_id,
                                name=data.name, model_name=data.model_name, current_revision=1)
                db.add(flow)
                db.flush()
                item = Revision(workflow_id=flow.id, revision=1, username=username,
                                request_id=data.request_id, graph=graph)
                db.add(item)
                return item.public(flow)
        except IntegrityError:
            with Session(self.engine) as db:
                access(db, username, environment_id, edit=True)
                replay = self._replay(db, username, data, graph, environment_id=environment_id)
                if replay is None:
                    raise
                return replay

    def save(self, username, workflow_id, data: UpdateDraft, environment_id=None):
        graph = data.graph.model_dump(mode="json")
        expected = data.expected_revision
        try:
            with Session(self.engine) as db, db.begin():
                flow = self._workflow(db, username, workflow_id, environment_id, edit=True)
                replay = self._replay(db, username, data, graph, flow=flow)
                if replay is not None:
                    return replay
                updated = db.execute(
                    update(Workflow).where(Workflow.id == workflow_id, Workflow.current_revision == expected)
                    .values(current_revision=expected + 1)
                )
                if not updated.rowcount:
                    db.refresh(flow)
                    replay = self._replay(db, username, data, graph, flow=flow)
                    if replay is not None:
                        return replay
                    raise DraftConflict(f"Current approval revision: {flow.current_revision}", flow.current_revision)
                item = Revision(workflow_id=workflow_id, revision=expected + 1, username=username,
                                request_id=data.request_id, graph=graph)
                db.add(item)
                return item.public(flow)
        except IntegrityError:
            with Session(self.engine) as db:
                flow = self._workflow(db, username, workflow_id, environment_id, edit=True)
                replay = self._replay(db, username, data, graph, flow=flow)
                if replay is None:
                    raise
                return replay
