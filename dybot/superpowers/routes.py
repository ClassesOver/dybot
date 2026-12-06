"""Register the Superpowers MCP group on dybot's shared HTTP server."""

from inspect import getdoc
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, create_model
from typing import Any
from mcp.server.fastmcp.tools import Tool
from mcp.server.fastmcp.utilities.func_metadata import ArgModelBase, FuncMetadata
from sqlalchemy.orm import Session

from cryptography.fernet import InvalidToken
from dybot.runtime.store import Environment, decrypt_environment_password
from dybot.artifacts import MAX_ARTIFACT_BYTES
from dybot.net import parse_bearer_token
from dybot.superpowers.engine.trace import TRACE_ID_PATTERN
from dybot.project_data.research_answers import ResearchAnswers
from dybot.tools.mcp_gateway import bound_environment, mcp_data_scope, mcp_token_environment, mcp_user
from dybot.superpowers.workspace import workspace_access_for_scope, workspace_for_scope


class LocalTraceEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trace_id: str = Field(pattern=TRACE_ID_PATTERN.pattern)
    event: dict


class TraceDeletion(BaseModel):
    trace_id: str = Field(min_length=1, max_length=128)
    environment_id: str | None = None
    scope_id: str | None = None


class TraceDeletionBatch(BaseModel):
    traces: list[TraceDeletion] = Field(min_length=1, max_length=500)


def _store_upload(workspace, name, content):
    from dybot.superpowers.engine.qa_store import _path

    digest = sha256(content).hexdigest()
    directory = _path(workspace, ".dy_superpowers", "uploads", digest)
    directory.mkdir(parents=True, exist_ok=True)
    destination = _path(workspace, ".dy_superpowers", "uploads", digest, name)
    with TemporaryDirectory(dir=directory) as staging:
        temporary = Path(staging) / "upload.tmp"
        temporary.write_bytes(content)
        os.replace(temporary, destination)
    return {"path": destination.relative_to(workspace).as_posix(), "sha256": digest, "size": len(content)}


LOCAL_TOOLS = {"dy_memory_read", "dy_memory_search", "dy_memory_write"}
LOCAL_TRACE_EVENTS = {
    "tool.start", "tool.error", "tool.end",
    "memory.read", "memory.write", "memory.search",
}
WRITE_TOOLS = {
    "dy_odoo_record_create", "dy_odoo_record_update", "dy_odoo_module_install",
    "dy_odoo_module_uninstall", "dy_odoo_import_execute", "dy_research_recovery_prepare",
    "dy_research_recovery_save", "dy_research_unanswered_export",
    "dy_research_answers_save", "dy_research_draft", "dy_research_save_control",
    "dy_research_answers_import", "dy_inspection_report_save", "dy_inspection_report_export_pdf",
}


class _SuperpowersArguments(ArgModelBase):
    def model_dump_one_level(self):
        return self.model_dump(exclude_unset=True)


def _trace_store_factory(trace):
    class Store:
        def __init__(self, workspace, username=None, environment_id=None, scope_id=None):
            self.workspace = workspace
            self.workspace_id = trace.workspace_id(workspace)
            self.username = mcp_user.get() if username is None else username
            self.environment_id = bound_environment() if environment_id is None else environment_id
            self.scope_id = mcp_data_scope.get() if scope_id is None else scope_id

        def append(self, trace_id, event):
            trace.append(self.username, self.environment_id, self.scope_id, trace_id, event)

        def read(self, trace_id, *, after=0):
            return trace.read(self.username, self.environment_id, self.scope_id, trace_id, after=after)

    return Store


def register_superpowers_routes(app, mcp, *, engine, trace, web_user, web_write=None, identify):
    web_write = web_write or web_user
    from dybot.superpowers.engine.tools import TOOL_REGISTRY, tool_enabled
    from dybot.superpowers.engine.qa_migrations import migration_write_allowed
    from dybot.superpowers.engine.tools.runtime import clear_odoo_client
    from dybot.superpowers.runtime import execute_tool
    tool_specs = [(name, spec) for name, spec in TOOL_REGISTRY.items()
                  if name not in LOCAL_TOOLS and tool_enabled(name)]
    tool_specs.insert(0, ("dy_trace_start", (
        "为一轮业务操作创建服务端 Trace ID，并登记业务描述。后续工具调用必须使用返回的 Trace ID。",
        {"type": "object", "additionalProperties": False,
         "required": ["business_description"],
         "properties": {"business_description": {"type": "string", "minLength": 1, "maxLength": 200}}},
        None,
    )))
    Store = _trace_store_factory(trace)
    answers = ResearchAnswers(engine)

    @app.get("/api/superpowers/files/{scope_id}")
    def browse_files(scope_id: str, path: str = "", download: bool = False, credential=Depends(web_user)):
        from dybot.superpowers.engine.qa_store import _path

        headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
                   "Content-Security-Policy": "sandbox; default-src 'none'"}
        environment_id = answers.scope_environment(credential.username, scope_id)
        if environment_id is None:
            raise HTTPException(404, "项目不存在或无查看权限")
        try:
            workspace, _ = workspace_access_for_scope(engine, credential.username, environment_id, scope_id, create=False)
            if PureWindowsPath(path).anchor or "\\" in path or "\x00" in path:
                raise ValueError("路径无效")
            target = _path(workspace, path)
            if not path and not workspace.exists():
                return JSONResponse([], headers=headers)
            if target.is_dir():
                entries = []
                for item in target.iterdir():
                    if item.is_symlink():
                        continue
                    folder = item.is_dir()
                    if folder or item.is_file():
                        entries.append({"name": item.name, "directory": folder,
                                        "size": None if folder else item.stat().st_size})
                return JSONResponse(sorted(entries, key=lambda item: (not item["directory"], item["name"])),
                                    headers=headers)
            if target.is_file():
                inline = not download and target.suffix.lower() in (".json", ".txt", ".md", ".csv", ".jsonl")
                return FileResponse(target, media_type="text/plain" if inline else "application/octet-stream",
                                    filename=target.name, content_disposition_type="inline" if inline else "attachment",
                                    headers=headers)
        except (ValueError, OSError):
            pass
        raise HTTPException(404, "文件或目录不可用")

    @app.get("/api/mcp/superpowers/tools")
    def list_superpowers_tools(credential=Depends(web_user)):
        return sorted(
            [{"name": name, "description": getdoc(spec[2]) or spec[0]} for name, spec in tool_specs],
            key=lambda item: item["name"],
        )

    @app.get("/api/superpowers/traces")
    def list_superpowers_traces(
        response: Response,
        start_ms: int | None = Query(default=None, ge=0, le=2**63 - 1),
        end_ms: int | None = Query(default=None, ge=0, le=2**63 - 1),
        environment_id: str | None = None,
        credential=Depends(web_user),
    ):
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise HTTPException(422, "The end date must be after the start date")
        response.headers["Cache-Control"] = "private, no-store"
        return trace.list(
            credential.username,
            start_ms=start_ms,
            end_ms=end_ms,
            environment_id=environment_id,
        )

    @app.delete("/api/superpowers/traces/{trace_id}", status_code=204)
    def delete_superpowers_trace(
        trace_id: str,
        environment_id: str | None = None,
        scope_id: str | None = None,
        credential=Depends(web_write),
    ):
        if not trace.delete(credential.username, environment_id, scope_id, trace_id):
            raise HTTPException(404, "Trace not found")
        return None

    @app.delete("/api/superpowers/traces")
    def delete_superpowers_traces(data: TraceDeletionBatch, credential=Depends(web_write)):
        deleted_count = trace.delete_many(
            credential.username, [item.model_dump() for item in data.traces])
        return {"deleted_count": deleted_count}

    @app.get("/api/superpowers/traces/{trace_id}/events")
    def read_superpowers_trace(
        trace_id: str,
        response: Response,
        environment_id: str | None = None,
        scope_id: str | None = None,
        after: int = Query(default=0, ge=0, le=2**63 - 1),
        limit: int = Query(default=200, ge=1, le=1000),
        credential=Depends(web_user),
    ):
        if not trace.list(credential.username, environment_id=environment_id, scope_id=scope_id, trace_id=trace_id):
            raise HTTPException(404, "Trace not found")
        response.headers["Cache-Control"] = "private, no-store"
        return trace.read(
            credential.username, environment_id, scope_id, trace_id,
            after=after, limit=limit, exact_context=True,
        )

    def local_mcp_credential(request):
        token = parse_bearer_token(request.headers)
        credential = identify(token, "mcp") if token else None
        if credential is None:
            raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
        if credential.environment_id is None:
            raise HTTPException(403, "Environment MCP token required")
        if "data_scope_id" in request.query_params:
            raise HTTPException(400, "Project is determined by the environment MCP token")
        return credential

    @app.post("/api/superpowers/uploads", status_code=201)
    async def upload_research_file(name: str, request: Request):
        credential = await run_in_threadpool(local_mcp_credential, request)
        scope_id = await run_in_threadpool(answers.scope_for_environment, credential.username, credential.environment_id)
        try:
            workspace = await run_in_threadpool(
                workspace_for_scope, engine, credential.username, credential.environment_id, scope_id, write=True,
            )
        except ValueError as exc:
            raise HTTPException(404, "项目不存在或无写入权限") from exc
        filename = PureWindowsPath(name)
        if (filename.name != name or filename.is_reserved() or len(name.encode("utf-8")) > 240
                or any(not char.isprintable() or char in '<>:"|?*' for char in name)
                or filename.suffix.lower() not in (".xlsx", ".csv")):
            raise HTTPException(422, "请提供有效的 .xlsx 或 .csv 文件名")
        if request.headers.get("content-type", "").lower().startswith("multipart/"):
            raise HTTPException(415, "请直接发送文件字节，文件名通过 name 参数传入")
        content = bytearray()
        async for chunk in request.stream():
            if len(content) + len(chunk) > MAX_ARTIFACT_BYTES:
                raise HTTPException(413, "文件超过 8 MiB")
            content.extend(chunk)
        if not content:
            raise HTTPException(422, "文件为空")
        return await run_in_threadpool(_store_upload, workspace, name, content)

    @app.post("/api/mcp-traces/events")
    def ingest_local_memory_trace(data: LocalTraceEvent, request: Request):
        credential = local_mcp_credential(request)
        event_name = data.event.get("event")
        tool_name = data.event.get("tool")
        if (
            not isinstance(event_name, str)
            or event_name not in LOCAL_TRACE_EVENTS
            or not isinstance(tool_name, str)
            or tool_name not in LOCAL_TOOLS
            or "business_description" in data.event
            or "output" in data.event
        ):
            raise HTTPException(422, "Only local memory tool trace events are accepted")
        scope_id = answers.scope_for_environment(credential.username, credential.environment_id)
        if not trace.has_started(credential.username, credential.environment_id, scope_id, data.trace_id):
            raise HTTPException(422, "Create a Trace ID with dy_trace_start before sending trace events")
        try:
            workspace = workspace_for_scope(engine, credential.username, credential.environment_id, scope_id)
        except ValueError as exc:
            raise HTTPException(404, "Project data scope not found") from exc
        try:
            Store(workspace, credential.username, credential.environment_id, scope_id).append(data.trace_id, data.event)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"stored": True}

    @app.get("/api/mcp-traces/{trace_id}")
    def read_local_memory_trace(trace_id: str, request: Request, response: Response):
        credential = local_mcp_credential(request)
        scope_id = answers.scope_for_environment(credential.username, credential.environment_id)
        try:
            workspace = workspace_for_scope(engine, credential.username, credential.environment_id, scope_id)
        except ValueError as exc:
            raise HTTPException(404, "Project data scope not found") from exc
        try:
            after = int(request.query_params.get("after", "0"))
        except ValueError as exc:
            raise HTTPException(422, "Invalid trace cursor") from exc
        if after < 0:
            after = 0
        if after > 2**63 - 1:
            raise HTTPException(422, "Invalid trace cursor")
        response.headers["Cache-Control"] = "private, no-store"
        return Store(workspace, credential.username, credential.environment_id, scope_id).read(trace_id, after=after)

    def register_tool(name, spec):
        description, schema, _handler = spec

        def invoke(**arguments):
            if mcp_token_environment.get() != bound_environment():
                raise ValueError("Superpowers requires an MCP token bound to the selected environment")
            if not tool_enabled(name):
                raise ValueError("Superpowers tool is disabled by server configuration")
            if name == "dy_trace_start":
                workspace_access_for_scope(
                    engine, mcp_user.get(), bound_environment(), mcp_data_scope.get(), write=False,
                )
                raw_description = arguments.get("business_description")
                if not isinstance(raw_description, str):
                    raise ValueError("Business description must be a string")
                business_description = raw_description.strip()
                trace_id = trace.start(
                    mcp_user.get(), bound_environment(), mcp_data_scope.get(),
                    business_description,
                )
                return json.dumps({"trace_id": trace_id, "business_description": business_description},
                                  ensure_ascii=False)
            if not trace.has_started(
                mcp_user.get(), bound_environment(), mcp_data_scope.get(), arguments.get("trace_id"),
            ):
                raise ValueError("Create a Trace ID with dy_trace_start before calling this tool")
            if name == "dy_research_answers_import":
                path = arguments.get("path", "")
                win_path = PureWindowsPath(path) if isinstance(path, str) else None
                if (
                    not isinstance(path, str)
                    or not path
                    or "\x00" in path
                    or "\\" in path
                    or Path(path).is_absolute()
                    or win_path.is_absolute()
                    or bool(win_path.drive)
                    or bool(win_path.anchor)
                ):
                    raise ValueError("Import path must be relative to the project workspace")
            workspace, can_write = workspace_access_for_scope(
                engine, mcp_user.get(), bound_environment(), mcp_data_scope.get(), write=name in WRITE_TOOLS,
            )
            settings = None
            needs_odoo_settings = (
                name.startswith(("dy_odoo_", "dy_inspection_", "dy_configuration_"))
                or name == "dy_knowledge_community_gaps"
            )
            if needs_odoo_settings:
                with Session(engine) as db:
                    environment = db.get(Environment, bound_environment())
                    if environment is None or not environment.active:
                        raise ValueError("Environment not found or inactive")
                    try:
                        password = (decrypt_environment_password(environment.password_ciphertext)
                                    if environment.password_ciphertext else "")
                    except (RuntimeError, InvalidToken) as exc:
                        raise ValueError("Environment credentials could not be decrypted") from exc
                from dybot.superpowers.engine.odoo_jsonrpc import OdooSettings

                settings = OdooSettings(environment.url, environment.database, environment.login, password,
                                        trust_configured_endpoint=True)
            trace_id = arguments.get("trace_id")
            span_id = uuid4().hex
            store = Store(workspace)
            raw_trace_context = arguments.get("trace_context")
            if raw_trace_context is not None and not isinstance(raw_trace_context, dict):
                raise ValueError("Invalid trace_context")
            trace_context_dict = dict(raw_trace_context or {})
            supplied_env = trace_context_dict.get("environment")
            if supplied_env is not None and supplied_env != bound_environment():
                raise ValueError("trace_context.environment does not match the bound environment")
            qa_config_fields = {"module", "scope_id", "template_revision", "question_id", "answer_revision"}
            if not (
                name in ("dy_odoo_record_create", "dy_odoo_record_update")
                and (set(trace_context_dict) & qa_config_fields)
            ):
                trace_context_dict.setdefault("environment", bound_environment())
            arguments["trace_context"] = trace_context_dict
            from dybot.superpowers.engine.odoo_jsonrpc import settings_scope
            migration_token = migration_write_allowed.set(can_write)
            try:
                with settings_scope(settings, bound_environment()), trace.call_context(
                        mcp_user.get(), bound_environment(), mcp_data_scope.get()):
                    result, error = execute_tool(name, arguments, workspace, store)
                if error:
                    raise ValueError(error["message"])
                return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
            finally:
                migration_write_allowed.reset(migration_token)
                if needs_odoo_settings:
                    clear_odoo_client()

        invoke.__name__ = name
        invoke.__doc__ = description
        fields = {
            key: (Any, Field(...) if key in schema.get("required", []) else None)
            for key in schema.get("properties", {})
        }
        argument_model = create_model(f"{name.title().replace('_', '')}Arguments",
                                      __base__=_SuperpowersArguments, **fields)
        registered = Tool(
            fn=invoke,
            name=name,
            description=description,
            parameters=schema,
            fn_metadata=FuncMetadata(arg_model=argument_model),
            is_async=False,
        )
        mcp._tool_manager._tools[name] = registered

    for tool_name, tool_spec in tool_specs:
        register_tool(tool_name, tool_spec)
