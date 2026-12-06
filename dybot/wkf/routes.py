"""Assemble Wkf approval Web routes, MCP tools, and draw.io canvas endpoints."""

from base64 import urlsafe_b64decode
import hashlib
from inspect import getdoc
import json
import os
from pathlib import Path
import secrets

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.responses import HTMLResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from dybot.wkf.canvas import apply_canvas_layout, canvas_xml, workflow_svg
from dybot.wkf.drafts import (
    CreateDraft, DraftConflict, Drafts, DryRun, PatchDraft, PublishDraft, RestoreDraft, SelectDraft, UpdateDraft,
    WorkflowForbidden, WorkflowNotFound,
)
from dybot.wkf.odoo import ApprovalReadError, PublicationUnavailable


class CanvasEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    xml: str = Field(max_length=1024 * 1024)
    baseVersion: int = Field(ge=1, lt=2147483647)
    stateId: str


class CanvasTrace(BaseModel):
    model_config = ConfigDict(extra="forbid")
    edges: list[str]
    stop: str


def register_wkf_routes(app, mcp, *, drafts: Drafts, web_user, web_write, mcp_user, bound_environment):
    tools = []

    def wkf_tool(function):
        registered = mcp.tool()(function)
        tools.append({"name": function.__name__, "description": getdoc(function) or ""})
        return registered

    @app.get("/api/mcp/wkf/tools")
    def list_wkf_tools(credential=Depends(web_user)):
        return sorted(tools, key=lambda tool: tool["name"])

    canvas = Path(os.getenv("DYBOT_APPROVAL_CANVAS", "web/canvas-build"))
    shell_template = canvas / "shell" / "index.html"
    canvas_available = (shell_template.is_file() and (canvas / "shell" / "shell.js").is_file()
                        and (canvas / "drawio" / "index.html").is_file())

    def with_canvas(item):
        if canvas_available:
            item["canvas_path"] = f'/approval-canvas/{item["id"]}/{item["revision"]}'
        return item

    def check_workflow_environment(environment_id):
        bound = bound_environment()
        if bound is not None and bound != environment_id:
            raise WorkflowNotFound("Approval environment not found")

    @app.exception_handler(WorkflowNotFound)
    async def workflow_missing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(WorkflowForbidden)
    async def workflow_forbidden(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.exception_handler(DraftConflict)
    async def workflow_conflict(request, exc):
        return JSONResponse({"detail": str(exc), "current_revision": exc.current_revision}, status_code=409)

    @app.exception_handler(ApprovalReadError)
    async def workflow_read_failed(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(PublicationUnavailable)
    async def workflow_publication_unavailable(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.get("/api/environments/{environment_id}/workflows")
    def workflows(environment_id: str, credential=Depends(web_user)):
        return drafts.list(credential.username, environment_id)

    @app.get("/api/environments/{environment_id}/workflow-catalog")
    def web_workflow_catalog(environment_id: str, model_name: str | None = None, credential=Depends(web_user)):
        return drafts.catalog(credential.username, environment_id, model_name)

    @app.post("/api/environments/{environment_id}/workflows", status_code=201)
    def create_workflow(environment_id: str, data: CreateDraft, credential=Depends(web_write)):
        return with_canvas(drafts.create(credential.username, environment_id, data))

    @app.get("/api/workflows/{workflow_id}")
    def get_workflow(workflow_id: str, revision: int | None = Query(default=None, ge=1, le=2147483647),
                     credential=Depends(web_user)):
        return with_canvas(drafts.get(credential.username, workflow_id, revision))

    @app.post("/api/workflows/{workflow_id}/draft")
    def save_workflow(workflow_id: str, data: UpdateDraft, credential=Depends(web_write)):
        return with_canvas(drafts.save(credential.username, workflow_id, data))

    @app.get("/api/workflows/{workflow_id}/revisions")
    def workflow_history(workflow_id: str, credential=Depends(web_user)):
        return drafts.history(credential.username, workflow_id)

    @app.post("/api/workflows/{workflow_id}/restore")
    def restore_workflow(workflow_id: str, data: RestoreDraft, credential=Depends(web_write)):
        return with_canvas(drafts.restore(credential.username, workflow_id, data))

    @app.post("/api/workflows/{workflow_id}/selections", status_code=201)
    def select_workflow(workflow_id: str, data: SelectDraft, credential=Depends(web_write)):
        return drafts.create_selection(credential.username, workflow_id, data)

    @app.post("/api/workflows/{workflow_id}/dry-run")
    def simulate_workflow(workflow_id: str, data: DryRun,
                          revision: int = Query(ge=1, le=2147483647), credential=Depends(web_write)):
        return drafts.dry_run(credential.username, workflow_id, revision, data)

    @app.get("/api/workflows/{workflow_id}/publication-check")
    def check_workflow_publication(workflow_id: str, revision: int = Query(ge=1, le=2147483647),
                                   credential=Depends(web_user)):
        return drafts.validate(credential.username, workflow_id, revision, target=True)

    @app.post("/api/workflows/{workflow_id}/publish")
    def publish_workflow(workflow_id: str, data: PublishDraft, credential=Depends(web_write)):
        return drafts.publish(credential.username, workflow_id, data)

    @app.get("/api/workflows/{workflow_id}/publication-status")
    def workflow_publication_status(workflow_id: str, revision: int = Query(ge=1, le=2147483647),
                                    credential=Depends(web_user)):
        return drafts.publication_status(credential.username, workflow_id, revision)

    @wkf_tool
    def workflow_catalog(environment_id: str, model_name: str | None = None) -> dict[str, object]:
        """List registered approval models, fields, and static role mappings in an authorized environment."""
        check_workflow_environment(environment_id)
        return drafts.catalog(mcp_user.get(), environment_id, model_name)

    @wkf_tool
    def workflow_list(environment_id: str) -> list[dict[str, object]]:
        """List approval drafts in an authorized environment."""
        check_workflow_environment(environment_id)
        return drafts.list(mcp_user.get(), environment_id)

    @wkf_tool
    def workflow_get(workflow_id: str, revision: int | None = None,
                     selection_id: str | None = None) -> dict[str, object]:
        """Read an approval revision or only the objects in a workbench selection."""
        if selection_id is not None:
            if revision is not None:
                raise ValueError("A selection already identifies its revision")
            return drafts.get_selection(mcp_user.get(), workflow_id, selection_id, bound_environment())
        return drafts.get(mcp_user.get(), workflow_id, revision, bound_environment())

    @wkf_tool
    def workflow_create_draft(environment_id: str, data: CreateDraft) -> dict[str, object]:
        """Create an approval draft and return its workbench link."""
        check_workflow_environment(environment_id)
        return drafts.create(mcp_user.get(), environment_id, data)

    @wkf_tool
    def workflow_update_draft(workflow_id: str, data: UpdateDraft | PatchDraft) -> dict[str, object]:
        """Save a graph or apply operations to a selection, creating a new snapshot revision."""
        if isinstance(data, PatchDraft):
            return drafts.patch_selection(mcp_user.get(), workflow_id, data, bound_environment())
        return drafts.save(mcp_user.get(), workflow_id, data, bound_environment())

    @wkf_tool
    def workflow_history(workflow_id: str) -> list[dict[str, object]]:
        """List saved snapshot revisions and their authors."""
        return drafts.history(mcp_user.get(), workflow_id, bound_environment())

    @wkf_tool
    def workflow_diff(workflow_id: str, from_revision: int, to_revision: int) -> dict[str, object]:
        """Compare two saved snapshots by node and edge ID, including layout changes."""
        return drafts.diff(mcp_user.get(), workflow_id, from_revision, to_revision, bound_environment())

    @wkf_tool
    def workflow_preview_svg(workflow_id: str, revision: int) -> dict[str, object]:
        """Render a saved snapshot to a standalone SVG preview."""
        item = drafts.get(mcp_user.get(), workflow_id, revision, bound_environment())
        return {"workflow_id": workflow_id, "revision": revision, "mime_type": "image/svg+xml",
                "svg": workflow_svg(item["graph"], item["name"])}

    @wkf_tool
    def workflow_validate(workflow_id: str, revision: int, target: bool = False) -> dict[str, object]:
        """Validate the graph, optionally compiling routes against the registered Odoo mapping."""
        return drafts.validate(mcp_user.get(), workflow_id, revision, bound_environment(), target=target)

    @wkf_tool
    def workflow_dry_run(workflow_id: str, revision: int, data: DryRun) -> dict[str, object]:
        """Simulate a saved revision using sample inputs or a registered Odoo record."""
        return drafts.dry_run(mcp_user.get(), workflow_id, revision, data, bound_environment())

    @wkf_tool
    def workflow_publication_status(workflow_id: str, revision: int) -> dict[str, object]:
        """Read the active Odoo revision. Requires approval publication permission."""
        return drafts.publication_status(mcp_user.get(), workflow_id, revision, bound_environment())

    @wkf_tool
    def workflow_publish(workflow_id: str, data: PublishDraft) -> dict[str, object]:
        """Publish a saved revision as the active Odoo snapshot. Requires approval publication permission."""
        return drafts.publish(mcp_user.get(), workflow_id, data, bound_environment())

    @wkf_tool
    def workflow_deactivate(workflow_id: str,
                            expected_active_revision: int = Field(strict=True, ge=1, le=2147483647),
                            ) -> dict[str, object]:
        """Deactivate the expected managed Odoo snapshot. Requires approval publication permission."""
        return drafts.deactivate(mcp_user.get(), workflow_id, expected_active_revision, bound_environment())

    if canvas_available:
        app.mount("/shell", StaticFiles(directory=canvas / "shell"), name="approval-shell")
        app.mount("/drawio", StaticFiles(directory=canvas / "drawio"), name="approval-drawio")

        @app.get("/approval-canvas/{workflow_id}/{revision}", include_in_schema=False)
        def approval_canvas(workflow_id: str, revision: int, layout: bool = False,
                            trace: str | None = Query(None, pattern=r"^[A-Za-z0-9_-]+$"),
                            credential=Depends(web_user)):
            item = drafts.get(credential.username, workflow_id, revision, edit=layout)
            if layout:
                item = drafts.get(credential.username, workflow_id, edit=True)
            config = {
                "sessionId": f'r{item["revision"]}',
                "apiBase": f'/approval-canvas/{item["id"]}/{item["revision"]}',
                "drawioBaseUrl": "/drawio/index.html?offline=1",
                "lang": "zh",
            }
            if layout:
                config.update(apiBase=f'/approval-layout/{item["id"]}', token=credential.csrf_token)
            elif trace:
                config["apiBase"] += f"/trace/{trace}"
            html = shell_template.read_text(encoding="utf-8").replace("{{CONFIG_JSON}}", json.dumps(config), 1)
            return HTMLResponse(html, headers={
                "Cache-Control": "private, no-store", "Content-Security-Policy": "frame-ancestors 'self'",
            })

        def canvas_state(item, *, movable=False, visited=(), stop=None):
            return JSONResponse({
                "xml": canvas_xml(item["graph"], movable=movable, visited=visited, stop=stop),
                "version": item["revision"], "stateId": item["id"],
                "blank": False, "syncRequested": False, "exportFormat": None, "exportXml": None,
                "exportOptions": None, "exportId": None,
            }, headers={"Cache-Control": "private, no-store"})

        @app.get("/approval-canvas/{workflow_id}/{revision}/state", include_in_schema=False)
        @app.get("/approval-canvas/{workflow_id}/{revision}/trace/{trace}/state", include_in_schema=False)
        def approval_canvas_state(workflow_id: str, revision: int, trace: str | None = None,
                                  credential=Depends(web_user)):
            item = drafts.get(credential.username, workflow_id, revision)
            if trace is None:
                return canvas_state(item)
            try:
                decoded = urlsafe_b64decode(trace + "=" * (-len(trace) % 4))
                highlight = CanvasTrace.model_validate_json(decoded)
            except (ValueError, ValidationError) as exc:
                raise HTTPException(422, "Invalid approval trace") from exc
            return canvas_state(item, visited=highlight.edges, stop=highlight.stop)

        @app.get("/approval-layout/{workflow_id}/state", include_in_schema=False)
        def approval_layout_state(workflow_id: str, credential=Depends(web_user)):
            return canvas_state(drafts.get(credential.username, workflow_id, edit=True), movable=True)

        @app.post("/approval-layout/{workflow_id}/state", include_in_schema=False)
        def save_approval_layout(workflow_id: str, data: CanvasEdit, request: Request,
                                 credential=Depends(web_user)):
            received = request.headers.get("X-Drawio-Token", "").encode()
            if not secrets.compare_digest(received, credential.csrf_token.encode()):
                raise HTTPException(403, "Invalid CSRF token")
            item = drafts.get(credential.username, workflow_id, data.baseVersion, edit=True)
            if data.stateId != item["id"]:
                raise DraftConflict("Canvas state does not match the workflow", item["current_revision"])
            catalog = drafts.catalog(credential.username, item["environment_id"], item["model_name"])
            model = catalog["models"][0] if catalog["models"] else {}
            field_labels = model.get("fields", {})
            field_types = model.get("field_types", {})
            try:
                graph = apply_canvas_layout(item["graph"], data.xml, field_labels, field_types)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if graph == item["graph"]:
                if item["revision"] != item["current_revision"]:
                    raise DraftConflict("Canvas revision has changed", item["current_revision"])
                return {"version": item["revision"]}
            fingerprint = hashlib.sha256(json.dumps(graph, sort_keys=True).encode()).hexdigest()
            try:
                update_draft = UpdateDraft(
                    request_id=f"canvas:{workflow_id}:{data.baseVersion}:{fingerprint}",
                    expected_revision=data.baseVersion, graph=graph,
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            saved = drafts.save(credential.username, workflow_id, update_draft)
            return {"version": saved["revision"]}

        @app.get("/approval-layout/{workflow_id}/history", include_in_schema=False)
        def approval_layout_history(workflow_id: str, credential=Depends(web_user)):
            item = drafts.get(credential.username, workflow_id, edit=True)
            return JSONResponse({"entries": [], "stateId": item["id"], "currentId": None},
                                headers={"Cache-Control": "private, no-store"})

        @app.get("/approval-canvas/{workflow_id}/{revision}/history", include_in_schema=False)
        @app.get("/approval-canvas/{workflow_id}/{revision}/trace/{trace}/history", include_in_schema=False)
        def approval_canvas_history(workflow_id: str, revision: int, trace: str | None = None,
                                    credential=Depends(web_user)):
            item = drafts.get(credential.username, workflow_id, revision)
            return JSONResponse({"entries": [], "stateId": item["id"], "currentId": None},
                                headers={"Cache-Control": "private, no-store"})
