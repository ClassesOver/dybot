"""Collect approved structured tool output into a private run artifact."""

import asyncio
import json
import math
from datetime import UTC, datetime
from time import time
from uuid import uuid4

from pydantic import AnyUrl, BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactService
from dybot.runtime.store import RequestConflict, Run, digest, run_visible_to
from dybot.tools.catalog import Binding, Catalog
from dybot.tools.mcp_contract import (
    canonical_json as canonical, discover_resources, discover_tools, resource_schema_digest, tool_schema_digest,
    upstream_session,
)

class CollectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    binding_id: str = Field(min_length=1, max_length=80)
    expected_revision: int = Field(ge=1, le=2147483647)
    tool: str | None = Field(default=None, min_length=1, max_length=128)
    resource_uri: str | None = Field(default=None, min_length=1, max_length=500)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    request_id: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_source(self):
        if (self.tool is None) == (self.resource_uri is None):
            raise ValueError("Specify exactly one tool or resource URI")
        return self

    @field_validator("binding_id", "request_id", "tool", "resource_uri")
    @classmethod
    def validate_no_nul(cls, value):
        if isinstance(value, str) and "\x00" in value:
            raise ValueError("Collection request fields must not contain NUL characters")
        return value

    @field_validator("arguments")
    @classmethod
    def validate_size(cls, arguments):
        if len(canonical(arguments)) > 64 * 1024:
            raise ValueError("Tool arguments exceed 64 KiB")
        return arguments


class MCPCollections:
    def __init__(self, engine):
        self.engine = engine
        self.artifacts = ArtifactService(engine)

    def start(self, username, request: CollectionRequest, *, environment_id=None):
        arguments = request.model_dump(mode="json", exclude_none=True)
        fingerprint = digest(canonical(arguments))
        with Session(self.engine) as db, db.begin():
            query = select(Run).where(Run.username == username, Run.request_id == request.request_id)
            run = db.scalar(query)
            if run is not None:
                if not run.tool_collection or run.tool_collection["fingerprint"] != fingerprint:
                    raise RequestConflict("Request ID already used for a different run")
                if environment_id is not None and environment_id != run.environment_id:
                    return None
                if not db.scalar(select(Run.id).where(Run.id == run.id, run_visible_to(username))):
                    return None
                return run.public()
            binding = db.get(Binding, request.binding_id)
            if binding is None or (environment_id is not None and environment_id != binding.environment_id):
                return None
            if run is None:
                try:
                    upstream = Catalog.collection_endpoint(db, binding, username)
                except ValueError as exc:
                    raise RequestConflict(str(exc)) from exc
                if upstream is None:
                    return None
                if not binding.enabled or binding.revision != request.expected_revision:
                    raise RequestConflict("Binding revision conflict")
                if request.tool:
                    fields = (upstream.collection_fields or {}).get(request.tool)
                    if not fields or not upstream.tool_schema_digest:
                        raise ValueError("Tool is not approved for collection on this private binding")
                    snapshot = {"kind": "tool", "tool": request.tool, "arguments": request.arguments,
                                "fields": fields, "schema_digest": upstream.tool_schema_digest,
                                "fingerprint": fingerprint}
                else:
                    fields = (upstream.collection_resources or {}).get(request.resource_uri)
                    if not fields or not upstream.resource_schema_digest:
                        raise ValueError("Resource is not approved for collection on this private binding")
                    snapshot = {"kind": "resource", "resource_uri": request.resource_uri, "fields": fields,
                                "resource_metadata": upstream.resource_catalog[request.resource_uri],
                                "schema_digest": upstream.resource_schema_digest, "fingerprint": fingerprint}
                run = Run(
                    id=uuid4().hex, environment_id=binding.environment_id, username=username,
                    request_id=request.request_id, status="queued", created_at=int(time()),
                    binding_id=binding.id, binding_revision=binding.revision,
                    tool_collection=snapshot,
                )
                try:
                    with db.begin_nested():
                        db.add(run)
                        db.flush()
                except IntegrityError:
                    run = db.scalars(query).one()
            if not run.tool_collection or run.tool_collection["fingerprint"] != fingerprint:
                raise RequestConflict("Request ID already used for a different run")
            if not db.scalar(select(Run.id).where(Run.id == run.id, run_visible_to(username))):
                return None
            return run.public()

    def run_once(self):
        now = int(time())
        lease = uuid4().hex
        with Session(self.engine) as db, db.begin():
            expired = Run.tool_collection.is_not(None) & (
                (Run.status == "running") & (Run.lease_until <= now)
            )
            stale = db.scalar(self._select_work(expired).values(
                status="failed", lease_token=None, lease_until=None, result={"code": "tool_execution_unknown"},
            ).returning(Run.id))
            if stale:
                return True
            queued = Run.tool_collection.is_not(None) & (Run.status == "queued")
            run = db.scalar(self._select_work(queued).values(
                status="running", lease_token=lease, lease_until=now + 90,
            ).returning(Run))
            if run is None:
                return False
            db.expunge(run)
        issue, route = self._execution_route(run, lease)
        if issue:
            self._finish(run.id, lease, "not_executed", issue)
            return True
        try:
            status, issue, content = asyncio.run(asyncio.wait_for(self._collect(run, route, lease), timeout=75))
        except TimeoutError:
            status, issue, content = "failed", "tool_execution_unknown", None
        except Exception:
            status, issue, content = "failed", "tool_collection_interrupted", None
        self._finish(run.id, lease, status, issue, content)
        return True

    @staticmethod
    def _select_work(eligible):
        candidate = (select(Run.id).where(eligible).order_by(Run.created_at, Run.id)
                     .limit(1).with_for_update(skip_locked=True).scalar_subquery())
        return update(Run).where(Run.id == candidate, eligible)

    def _execution_route(self, run, lease):
        with Session(self.engine) as db:
            if db.scalar(select(Run.id).where(
                Run.id == run.id, Run.status == "running", Run.lease_token == lease, Run.lease_until > int(time()),
            )) is None:
                return "tool_execution_unknown", None
            binding = db.get(Binding, run.binding_id)
            if (binding is None or not binding.enabled or binding.environment_id != run.environment_id
                    or binding.revision != run.binding_revision):
                return "binding_revision_conflict", None
            snapshot = run.tool_collection
            try:
                upstream = Catalog.collection_endpoint(db, binding, run.username)
            except ValueError:
                return "binding_revision_conflict", None
            if upstream is None:
                return "authorization_revoked", None
            contract_digest = (upstream.tool_schema_digest if snapshot["kind"] == "tool"
                               else upstream.resource_schema_digest)
            if contract_digest != snapshot["schema_digest"]:
                return "binding_revision_conflict", None
            return None, (upstream.endpoint, upstream.token_ref)

    async def _collect(self, run, route, lease):
        snapshot = run.tool_collection
        executed = False
        try:
            async with upstream_session(*route) as (session, capabilities):
                if snapshot["kind"] == "tool":
                    tools = await discover_tools(session, capabilities)
                    if snapshot["tool"] not in tools or tool_schema_digest(tools) != snapshot["schema_digest"]:
                        return "not_executed", "binding_revision_conflict", None
                    resource = None
                else:
                    resources = await discover_resources(session, capabilities)
                    uri = snapshot["resource_uri"]
                    if uri not in resources or resource_schema_digest(resources) != snapshot["schema_digest"]:
                        return "not_executed", "binding_revision_conflict", None
                    resource = TypeAdapter(AnyUrl).validate_python(uri)
                issue, _ = self._execution_route(run, lease)
                if issue:
                    return "not_executed", issue, None
                executed = True
                try:
                    if snapshot["kind"] == "tool":
                        result = await session.call_tool(snapshot["tool"], snapshot["arguments"])
                        if result.isError or not isinstance(result.structuredContent, dict):
                            return "failed", "tool_call_failed" if result.isError else "tool_output_fields_unavailable", None
                        data = result.structuredContent
                    else:
                        try:
                            result = await session.read_resource(resource)
                        except Exception:
                            return "failed", "resource_read_failed", None
                        if len(result.contents) != 1 or str(result.contents[0].uri) != str(resource):
                            return "failed", "resource_content_invalid", None
                        item = result.contents[0]
                        if not isinstance(getattr(item, "text", None), str) or len(item.text.encode()) > MAX_ARTIFACT_BYTES:
                            return "failed", "resource_content_invalid", None
                        try:
                            def _reject_constant(token):
                                raise ValueError(f"Non-standard JSON constant: {token}")
                            data = json.loads(item.text, parse_constant=_reject_constant)
                        except (UnicodeError, ValueError):
                            return "failed", "resource_content_invalid", None
                        if not isinstance(data, dict):
                            return "failed", "resource_content_invalid", None
                except Exception:
                    return "failed", "tool_execution_unknown", None
        except Exception:
            if executed:
                return "failed", "tool_execution_unknown", None
            return "not_executed", "tool_contract_unavailable", None
        issue, _ = self._execution_route(run, lease)
        if issue:
            return "failed", issue, None
        if any(name not in data or not _is_json_scalar(data[name]) for name in snapshot["fields"]):
            return "failed", "tool_output_fields_unavailable", None
        artifact = {
            "binding_id": run.binding_id, "binding_revision": run.binding_revision,
            "tool": snapshot.get("tool"), "resource_uri": snapshot.get("resource_uri"),
            "tool_schema_digest": snapshot["schema_digest"] if snapshot["kind"] == "tool" else None,
            "resource_schema_digest": snapshot["schema_digest"] if snapshot["kind"] == "resource" else None,
            "read_at": datetime.now(UTC).isoformat(),
            "data": {name: data[name] for name in snapshot["fields"]},
        }
        if snapshot["kind"] == "resource":
            artifact["mime_type"] = snapshot["resource_metadata"].get("mimeType")
        content = canonical(artifact).encode()
        if len(content) > MAX_ARTIFACT_BYTES:
            return "failed", "tool_output_too_large", None
        return "succeeded", None, content
    def _finish(self, run_id, lease, status, issue, content=None):
        with Session(self.engine) as db, db.begin():
            run = db.scalar(update(Run).where(
                Run.id == run_id, Run.status == "running", Run.lease_token == lease,
                Run.lease_until > int(time()),
            ).values(status=status, lease_token=None, lease_until=None).returning(Run))
            if run is not None:
                run.result = ({"code": issue} if issue else
                              {"artifact": self.artifacts.publish_in_session(db, run_id, "mcp-tool.json", content)})


def _is_json_scalar(value):
    return (type(value) in (str, int, bool, type(None))
            or (type(value) is float and math.isfinite(value)))
