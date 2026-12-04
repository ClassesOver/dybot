"""Assemble the dybot FastAPI control plane and Streamable HTTP MCP gateway."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
import secrets
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from starlette.responses import FileResponse
from starlette.staticfiles import StaticFiles

from dybot.artifacts import ArtifactService
from dybot.tools.catalog import Catalog
from dybot.tools.mcp_collection import CollectionRequest, MCPCollections
from dybot.plugin_management.deployments import PluginDeployments
from dybot.plugin_management.drafts import PluginDrafts
from dybot.plugin_management.releases import PluginReleases
from dybot.plugin_management.routes import register_plugin_routes
from dybot.plugin_management.project_data.project_memory import ProjectMemory
from dybot.plugin_management.tracing.remote_trace import RemoteTrace
from dybot.superpowers.routes import register_superpowers_routes
from dybot.superpowers.tracing import MCPTrace
from dybot.plugin_management.project_data.research_answers import ResearchAnswers
from dybot.plugin_management.project_data.research_templates import ResearchTemplates
from dybot.plugin_management.project_data.research_workbooks import ResearchWorkbooks
from dybot.runtime.store import RequestConflict, Store
from dybot.envs_management.routes import register_environment_routes
from dybot.testbot.batches import Batches
from dybot.testbot.case_store import Cases
from dybot.testbot.routes import register_testbot_routes
from dybot.testbot.scheduler import TestbotScheduler
from dybot.tools import FunctionCallingService
from dybot.tools.mcp_gateway import MCPGateway, bound_environment, mcp_binding, mcp_data_scope, mcp_user
from dybot.wkf.drafts import Drafts
from dybot.wkf.routes import register_wkf_routes
from dybot.plugin_management.workspace.backup import WorkspaceBackups
from dybot.plugin_management.workspace.restore import WorkspaceRestore
from dybot.routes.artifacts import register_artifact_routes
from dybot.routes.catalog import register_catalog_routes
from dybot.routes.runtime import RunResult, register_runtime_routes
from dybot.routes.session import COOKIE, register_session_routes


def create_app(store=None, *, function_calling: FunctionCallingService | None = None):
    store = store if store is not None else Store(os.environ["DYBOT_DATABASE_URL"])
    catalog = Catalog(store.engine)
    collections = MCPCollections(store.engine)
    templates = ResearchTemplates(store.engine)
    answers = ResearchAnswers(store.engine)
    workbooks = ResearchWorkbooks(store.engine)
    memory = ProjectMemory(store.engine)
    backups = WorkspaceBackups(store.engine)
    restores = WorkspaceRestore(store.engine)
    trace = RemoteTrace(store.engine)
    mcp_trace = MCPTrace(store.engine)
    plugin_drafts = PluginDrafts(store.engine)
    plugin_releases = PluginReleases(store.engine)
    plugin_deployments = PluginDeployments(store.engine)
    artifacts = ArtifactService(store.engine)
    batches = Batches(store.engine)
    cases = Cases(store.engine)
    drafts = Drafts(store.engine)

    gateway = MCPGateway(
        identify=store.identify, catalog=catalog, resolve_plugin=plugin_deployments.resolve,
        scope_for_environment=answers.scope_for_environment,
        function_calling=function_calling, trace=mcp_trace,
    )
    mcp = gateway.server
    scheduler = TestbotScheduler.from_env(batches)

    @asynccontextmanager
    async def lifespan(application):
        async with gateway.lifespan(application):
            stop_event = asyncio.Event()
            task = asyncio.create_task(scheduler.run_forever(stop_event)) if scheduler is not None else None
            try:
                yield
            finally:
                if task is not None:
                    stop_event.set()
                    await task

    app = FastAPI(lifespan=lifespan)

    def web_user(request: Request):
        credential = store.identify(request.cookies.get(COOKIE, ""), "web")
        if credential is None:
            raise HTTPException(401, "Sign in required")
        return credential

    def web_write(request: Request, credential=Depends(web_user)):
        received = request.headers.get("X-CSRF-Token", "").encode()
        if not secrets.compare_digest(received, credential.csrf_token.encode()):
            raise HTTPException(403, "Invalid CSRF token")
        return credential

    @app.get("/api/mcp/config")
    def web_mcp_config(credential=Depends(web_user)):
        return {"public_host": os.getenv("DYBOT_PUBLIC_HOST", "").strip().rstrip("/")}

    def environment_admin(credential=Depends(web_user)):
        if not store.is_environment_admin(credential.username):
            raise HTTPException(403, "Environment administrator permission required")
        return credential

    def file_user(request: Request, *, write=False):
        if "authorization" not in request.headers:
            credential = web_user(request)
            return web_write(request, credential) if write else credential
        scheme, _, token = request.headers["authorization"].partition(" ")
        credential = store.identify(token, "mcp") if scheme.lower() == "bearer" else None
        if credential is None:
            raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
        return credential

    register_session_routes(app, store=store, web_user=web_user, web_write=web_write)
    register_runtime_routes(app, store=store, artifacts=artifacts, web_user=web_user, web_write=web_write)
    register_environment_routes(
        app, store=store, environment_admin=environment_admin, web_write=web_write, web_user=web_user,
    )
    register_artifact_routes(app, artifacts=artifacts, catalog=catalog, file_user=file_user)

    @mcp.resource("dybot://artifacts/{artifact_id}", mime_type="application/octet-stream")
    def artifact_resource(artifact_id: str) -> bytes:
        item = artifacts.read(mcp_user.get(), artifact_id, bound_environment())
        if item is None:
            raise ValueError("Artifact not found")
        return item[1]

    register_wkf_routes(
        app, mcp, drafts=drafts,
        web_user=web_user, web_write=web_write, mcp_user=mcp_user, bound_environment=bound_environment,
    )
    register_testbot_routes(
        app, mcp, batches=batches, cases=cases,
        web_user=web_user, web_write=web_write, mcp_user=mcp_user, mcp_binding=mcp_binding,
        bound_environment=bound_environment, environment_admin=environment_admin,
    )
    register_plugin_routes(
        app, mcp, templates=templates, answers=answers, workbooks=workbooks, memory=memory,
        backups=backups, restores=restores, trace=trace,
        plugin_drafts=plugin_drafts, plugin_releases=plugin_releases, plugin_deployments=plugin_deployments,
        web_user=web_user, web_write=web_write, file_user=file_user,
        mcp_user=mcp_user, bound_environment=bound_environment, mcp_data_scope=mcp_data_scope,
    )
    register_superpowers_routes(app, mcp, engine=store.engine, trace=mcp_trace, web_user=web_user,
                                web_write=web_write, identify=store.identify)

    register_catalog_routes(
        app, catalog=catalog, plugin_deployments=plugin_deployments, web_user=web_user,
    )

    @mcp.resource("dybot://mcp/catalog", mime_type="application/json")
    def mcp_catalog() -> str:
        binding = mcp_binding.get()
        return json.dumps(catalog.list(mcp_user.get(), binding[0] if binding else None,
                                       environment_id=bound_environment()),
                          ensure_ascii=False)

    @mcp.tool()
    def run_artifact_list(run_id: str) -> list[dict]:
        """List artifacts, SHA-256 digests, and paths for byte downloads with the MCP bearer token."""
        binding = mcp_binding.get()
        environment_id = bound_environment()
        items = artifacts.list(mcp_user.get(), run_id, environment_id)
        if items is None:
            raise ValueError("Run not found")
        if binding:
            query = f"?binding_id={quote(binding[0], safe='')}"
        else:
            query = f"?environment_id={quote(environment_id, safe='')}" if environment_id else ""
        return [{**item, "download_path": f"/api/artifacts/{item['id']}{query}"} for item in items]

    @mcp.tool()
    def environment_list() -> list[dict]:
        """List environments the current account may access."""
        environment_id = bound_environment()
        rows = store.environments(mcp_user.get())
        return [row for row in rows if row["id"] == environment_id] if environment_id else rows

    @mcp.tool()
    def mcp_tool_collection_start(data: CollectionRequest) -> RunResult:
        """Queue collection of operator-approved output fields from a private MCP tool."""
        if mcp_data_scope.get() is not None:
            raise ValueError("Use an environment MCP connection to submit collections")
        try:
            run = collections.start(mcp_user.get(), data, environment_id=bound_environment())
        except RequestConflict as exc:
            raise ValueError(str(exc)) from exc
        if run is None:
            raise ValueError("Binding not found")
        return RunResult.model_validate(run)

    @mcp.tool()
    def run_get(run_id: str) -> RunResult:
        """Read a run in an authorized environment."""
        run = store.get_run(mcp_user.get(), run_id)
        if run is None or bound_environment() not in (None, run["environment_id"]):
            raise ValueError("Run not found")
        return RunResult.model_validate(run)

    app.add_route("/mcp", gateway, methods=["GET", "POST", "DELETE"])

    class GroupedMCPRoute:
        async def __call__(self, scope, receive, send):
            rewritten = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
            await gateway(rewritten, receive, send, use_environment_project=scope["path"].endswith("/dybot/mcp"))

    app.add_route("/{prefix:path}/mcp", GroupedMCPRoute(), methods=["GET", "POST", "DELETE"])

    frontend = Path(os.getenv("DYBOT_WEB_DIST", "web/dist"))
    if (frontend / "index.html").is_file() and (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        @app.get("/home", include_in_schema=False)
        @app.get("/home/", include_in_schema=False)
        @app.get("/approvals", include_in_schema=False)
        @app.get("/approvals/", include_in_schema=False)
        @app.get("/environments", include_in_schema=False)
        @app.get("/environments/", include_in_schema=False)
        @app.get("/users", include_in_schema=False)
        @app.get("/users/", include_in_schema=False)
        @app.get("/traces", include_in_schema=False)
        @app.get("/traces/", include_in_schema=False)
        @app.get("/project-memory", include_in_schema=False)
        @app.get("/project-memory/", include_in_schema=False)
        @app.get("/mcp/manage", include_in_schema=False)
        @app.get("/mcp/manage/", include_in_schema=False)
        @app.get("/wkf", include_in_schema=False)
        @app.get("/wkf/", include_in_schema=False)
        @app.get("/testbot", include_in_schema=False)
        @app.get("/testbot/", include_in_schema=False)
        def workbench():
            return FileResponse(frontend / "index.html", headers={"Cache-Control": "no-cache"})

    return app
