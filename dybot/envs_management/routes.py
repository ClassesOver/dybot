"""Environment registry, member access, and integration routes."""

from __future__ import annotations

import io
import json
import os
import re
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from dybot.envs_management.service import (
    EnvironmentConflict,
    EnvironmentManagement,
    EnvironmentNotFound,
    EnvironmentValidationError,
)
from dybot.project_data.research_answers import DataScope, ResearchAnswers, ScopeRegistrationConflict
from dybot.runtime.store import Environment
from dybot.wkf.odoo import ReadSettings

MODEL_NAME_RE = re.compile(r"^[a-z_][a-z0-9_.]*$")


def _validate_public_host(value: str) -> str:
    candidate = value.strip().rstrip("/")
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise ValueError("Invalid public host")
    parsed = urlsplit(candidate)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid public host") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Invalid public host")
    return candidate


class EnvironmentData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    name: str = Field(min_length=1, max_length=160)
    url: str = Field(min_length=1, max_length=500)
    database: str = Field(min_length=1, max_length=128)
    login: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)
    grant_self: bool = False
    bind_mcp_check: bool = False
    physical_database: str | None = Field(default=None, max_length=120)


class EnvironmentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    url: str = Field(min_length=1, max_length=500)
    database: str = Field(min_length=1, max_length=128)
    login: str = Field(min_length=1, max_length=254)
    password: str | None = Field(default=None, min_length=1, max_length=1024)
    active: bool


class EnvironmentProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=500)
    database: str = Field(min_length=1, max_length=128)
    login: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


class UserCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._@-]*$")
    password: str = Field(min_length=12, max_length=1024)
    environment_admin: bool = False


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool | None = None
    environment_admin: bool | None = None
    password: str | None = Field(default=None, min_length=12, max_length=1024)


class EnvironmentGrantUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_access: Literal["none", "read", "edit"] = "none"
    approval_publish: bool = False
    test_case_edit: bool = False
    research_template_activate: bool = False


class EnvironmentGrantBatchRequest(EnvironmentGrantUpsertRequest):
    usernames: list[str] = Field(min_length=1, max_length=100)


class McpCheckBindingUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    binding_id: str | None = Field(default=None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def register_environment_routes(app: FastAPI, *, store, environment_admin, web_write, web_user=None):
    management = EnvironmentManagement(store.engine)

    if web_user is not None:
        @app.get("/api/environments/overview")
        def list_user_environments_overview(response: Response, credential=Depends(web_user)):
            response.headers["Cache-Control"] = "private, no-store"
            return management.user_overview(credential.username)

        @app.get("/api/environments/{environment_id}/checks")
        def list_recent_environment_checks(
            environment_id: str,
            response: Response,
            limit: int = Query(default=5, ge=1, le=20),
            credential=Depends(web_user),
        ):
            rows = management.recent_checks(credential.username, environment_id, limit=limit)
            if rows is None:
                raise HTTPException(404, "Environment not found")
            response.headers["Cache-Control"] = "private, no-store"
            return rows

    @app.get("/api/admin/environments/overview")
    def list_environments_overview(response: Response, credential=Depends(environment_admin)):
        response.headers["Cache-Control"] = "private, no-store"
        return management.overview(credential.username)

    @app.get("/api/admin/environments")
    def list_environments(response: Response, credential=Depends(environment_admin)):
        response.headers["Cache-Control"] = "private, no-store"
        return management.list()

    @app.get("/api/admin/environments/{environment_id}/project")
    def get_environment_project(
        environment_id: str,
        response: Response,
        credential=Depends(environment_admin),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        with Session(store.engine) as db:
            if db.get(Environment, environment_id) is None:
                raise HTTPException(404, "Environment not found")
            scope = db.scalar(select(DataScope).where(DataScope.environment_id == environment_id))
            return {"project": scope.project} if scope else None

    @app.post("/api/admin/environments/{environment_id}/project", status_code=201)
    def create_environment_project(
        environment_id: str,
        response: Response,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        with Session(store.engine) as db:
            if db.get(Environment, environment_id) is None:
                raise HTTPException(404, "该环境不存在")
            project = db.scalar(select(DataScope.project).where(DataScope.environment_id == environment_id))
            if project is not None:
                response.status_code = 200
                return {"project": project}

        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", environment_id):
            raise HTTPException(422, "环境 ID 格式不支持初始化项目")
        try:
            ResearchAnswers(store.engine).register_scope(
                uuid4().hex, environment_id, environment_id, owner=credential.username,
            )
        except ScopeRegistrationConflict as exc:
            with Session(store.engine) as db:
                if db.get(Environment, environment_id) is None:
                    raise HTTPException(404, "该环境不存在") from exc
                project = db.scalar(select(DataScope.project).where(DataScope.environment_id == environment_id))
                if project is not None:
                    response.status_code = 200
                    return {"project": project}
            raise HTTPException(409, "项目初始化冲突，请重试") from exc
        except ValueError as exc:
            raise HTTPException(404, "该环境不存在") from exc
        return {"project": environment_id}

    @app.get("/api/admin/dybot-plugin")
    def download_dybot_plugin(
        request: Request,
        credential=Depends(environment_admin),
    ):
        plugin_root = Path(__file__).resolve().parents[2] / "plugins" / "dybot"
        if not plugin_root.is_dir():
            raise HTTPException(500, "dybot plugin package is unavailable")

        generated_at = datetime.now(ZoneInfo("Asia/Shanghai"))
        raw_public_host = os.getenv("DYBOT_PUBLIC_HOST", "").strip()
        try:
            public_host = _validate_public_host(raw_public_host or str(request.base_url))
        except ValueError as exc:
            raise HTTPException(500, "DYBOT_PUBLIC_HOST is invalid") from exc
        mcp_config = json.loads((plugin_root / ".mcp.json").read_text(encoding="utf-8"))
        servers = mcp_config["mcpServers"]
        mcp_url = f"{public_host}/dybot/mcp"
        http_server = servers["dybot-http"]
        http_server.update(url=mcp_url, env_vars=["DYBOT_MCP_TOKEN"])
        servers["wkf"] = {**http_server, "url": f"{public_host}/wkf/mcp"}
        servers["testbot"] = {**http_server, "url": f"{public_host}/testbot/mcp"}
        memory = servers["dybot-memory"]
        memory["args"].extend(["--mcp-url", mcp_url])
        memory["env_vars"] = [key for key in memory["env_vars"] if key != "DYBOT_MCP_URL"]
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(".mcp.json", json.dumps(mcp_config, ensure_ascii=False, indent=2))
            bundle.writestr(".env", f"DYBOT_MCP_URL={mcp_url}\n")
            for path in sorted(plugin_root.rglob("*")):
                if not path.is_file() or path.is_symlink():
                    continue
                relative = path.relative_to(plugin_root)
                if relative == Path(".mcp.json"):
                    continue
                if any(part in {".git", ".venv", "__pycache__", ".pytest_cache", "tests"} for part in relative.parts):
                    continue
                if path.name.lower().startswith(".env"):
                    continue
                archive_path = relative
                if relative == Path("mcp-server/start.sh"):
                    # Windows 检出也要生成 Unix 宿主可直接执行的启动脚本。
                    launcher = zipfile.ZipInfo.from_file(path, archive_path)
                    launcher.create_system = 3
                    launcher.external_attr = 0o100755 << 16
                    bundle.writestr(launcher, path.read_bytes().replace(b"\r\n", b"\n"),
                                    compress_type=zipfile.ZIP_DEFLATED)
                else:
                    bundle.write(path, archive_path)

        timestamp = generated_at.strftime("%Y%m%d-%H%M%S")
        filename = f"dybot-{timestamp}.zip"
        return Response(
            content=archive.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "private, no-store",
            },
        )

    @app.post("/api/admin/environments/probe")
    def probe_environment_payload(
        data: EnvironmentProbeRequest,
        response: Response,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        return management.probe_connection(
            url=data.url.strip(),
            database=data.database.strip(),
            login=data.login.strip(),
            password=data.password,
        )

    @app.post("/api/admin/environments", status_code=201)
    def create_environment(
        data: EnvironmentData,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        payload = data.model_dump()
        try:
            return management.create(
                payload,
                actor_username=credential.username,
                grant_self=data.grant_self,
                bind_mcp_check=data.bind_mcp_check,
                physical_database=data.physical_database,
            )
        except EnvironmentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except EnvironmentNotFound as exc:
            raise HTTPException(404, str(exc) or "Environment not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/admin/environments/{environment_id}/probe")
    def probe_saved_environment(
        environment_id: str,
        response: Response,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        try:
            return management.probe_saved(environment_id)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc

    @app.put("/api/admin/environments/{environment_id}")
    def update_environment(
        environment_id: str,
        data: EnvironmentUpdate,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            return management.update(environment_id, data.model_dump())
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/admin/environments/{environment_id}", status_code=204)
    def delete_environment(
        environment_id: str,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            management.delete(environment_id)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        except EnvironmentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(status_code=204)

    @app.get("/api/admin/users")
    def admin_list_users(response: Response, credential=Depends(environment_admin)):
        response.headers["Cache-Control"] = "private, no-store"
        return management.list_users()

    @app.post("/api/admin/users", status_code=201)
    def admin_create_user(
        data: UserCreateRequest,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            return management.create_user(
                data.username.strip(),
                data.password,
                environment_admin=data.environment_admin,
            )
        except EnvironmentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.patch("/api/admin/users/{username}")
    def admin_update_user(
        username: str,
        data: UserUpdateRequest,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            return management.update_user(
                credential.username,
                username,
                active=data.active,
                environment_admin=data.environment_admin,
                password=data.password,
            )
        except EnvironmentNotFound as exc:
            raise HTTPException(404, str(exc) or "User not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/admin/environments/{environment_id}/grants")
    def admin_list_environment_grants(
        environment_id: str,
        response: Response,
        credential=Depends(environment_admin),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        try:
            return management.list_grants(environment_id)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc

    @app.post("/api/admin/environments/{environment_id}/grants/batch")
    def admin_batch_upsert_grants(
        environment_id: str,
        data: EnvironmentGrantBatchRequest,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            return management.batch_upsert_grants(
                environment_id,
                data.usernames,
                approval_access=data.approval_access,
                approval_publish=data.approval_publish,
                test_case_edit=data.test_case_edit,
                research_template_activate=data.research_template_activate,
            )
        except EnvironmentNotFound as exc:
            raise HTTPException(404, str(exc) or "Environment or user not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.put("/api/admin/environments/{environment_id}/grants/{username}")
    def admin_upsert_environment_grant(
        environment_id: str,
        username: str,
        data: EnvironmentGrantUpsertRequest,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            return management.upsert_grant(
                environment_id,
                username,
                approval_access=data.approval_access,
                approval_publish=data.approval_publish,
                test_case_edit=data.test_case_edit,
                research_template_activate=data.research_template_activate,
            )
        except EnvironmentNotFound as exc:
            raise HTTPException(404, str(exc) or "Environment or user not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/admin/environments/{environment_id}/grants/{username}", status_code=204)
    def admin_revoke_environment_grant(
        environment_id: str,
        username: str,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            management.revoke_grant(environment_id, username)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        return Response(status_code=204)

    @app.get("/api/admin/environments/{environment_id}/integrations")
    def admin_get_environment_integrations(
        environment_id: str,
        response: Response,
        credential=Depends(environment_admin),
    ):
        response.headers["Cache-Control"] = "private, no-store"
        try:
            return management.get_integrations(environment_id)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc

    @app.put("/api/admin/environments/{environment_id}/mcp-check-binding")
    def admin_update_mcp_check_binding(
        environment_id: str,
        data: McpCheckBindingUpdateRequest,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            binding = management.set_mcp_check_binding(
                environment_id,
                enabled=data.enabled,
                binding_id=data.binding_id,
            )
            return {"environment_id": environment_id, "mcp_check_binding": binding}
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        except EnvironmentConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.put("/api/admin/environments/{environment_id}/approval-contracts/{model_name}")
    def admin_upsert_approval_contract(
        environment_id: str,
        model_name: str,
        data: ReadSettings,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        normalized_model = model_name.strip()
        if not (1 <= len(normalized_model) <= 80 and MODEL_NAME_RE.match(normalized_model)):
            raise HTTPException(422, "Invalid Odoo model technical name")
        try:
            return management.upsert_approval_contract(environment_id, normalized_model, data)
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        except EnvironmentValidationError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/admin/environments/{environment_id}/approval-contracts/{model_name}", status_code=204)
    def admin_delete_approval_contract(
        environment_id: str,
        model_name: str,
        _writer=Depends(web_write),
        credential=Depends(environment_admin),
    ):
        try:
            deleted = management.delete_approval_contract(environment_id, model_name.strip())
        except EnvironmentNotFound as exc:
            raise HTTPException(404, "Environment not found") from exc
        if not deleted:
            raise HTTPException(404, "Approval contract not found")
        return Response(status_code=204)
