"""Remote trace ingestion and query routes."""

import json

from fastapi import Depends, HTTPException, Query, Response
from starlette.responses import JSONResponse

from dybot.plugin_management.tracing.remote_trace import TraceAvailability, TraceGeneration, TraceUpload
from dybot.plugin_management.routes.dependencies import backup_token

def register(app, mcp, *, trace, web_user, mcp_user, bound_environment):
    @app.get("/api/trace-sources/{source_id}/cursor")
    def trace_cursor(source_id: str, token=Depends(backup_token)):
        result = trace.cursor(source_id, token)
        if result is None:
            raise HTTPException(404, "Trace source not found")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/api/trace-sources/{source_id}/generations")
    def register_trace_generation(source_id: str, data: TraceGeneration, token=Depends(backup_token)):
        try:
            result = trace.register_generation(source_id, token, data.generation)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Trace source not found")
        return result

    @app.put("/api/trace-sources/{source_id}/availability")
    def update_trace_availability(source_id: str, data: TraceAvailability, token=Depends(backup_token)):
        result = trace.set_unavailable(source_id, token, data.unavailable)
        if result is None:
            raise HTTPException(404, "Trace generation not found")
        return result

    @app.post("/api/trace-sources/{source_id}/events")
    def ingest_trace(source_id: str, batch: TraceUpload, token=Depends(backup_token)):
        try:
            result = trace.ingest(source_id, token, batch)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Trace source not found")
        return result

    @app.get("/api/trace-sources")
    def web_trace_sources(response: Response, scope_id: str | None = None,
                          environment_id: str | None = None, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return trace.list_sources(credential.username, scope_id=scope_id, environment_id=environment_id)

    @app.get("/api/trace-sources/{source_id}/events")
    def web_trace(source_id: str, trace_id: str, response: Response,
                  after: int = Query(0, ge=0, le=2**63 - 1), limit: int = Query(50, ge=1, le=200),
                  credential=Depends(web_user)):
        result = trace.read(credential.username, source_id, trace_id, after, limit)
        if result is None:
            raise HTTPException(404, "Trace source not found")
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @mcp.resource("dybot://trace/{source_id}/{trace_id}/{after}", mime_type="application/json")
    def trace_resource(source_id: str, trace_id: str, after: str) -> str:
        cursor = int(after)
        if not 0 <= cursor <= 2**63 - 1:
            raise ValueError("Invalid trace cursor")
        result = trace.read(mcp_user.get(), source_id, trace_id, cursor, 50, environment_id=bound_environment())
        if result is None:
            raise ValueError("Trace source not found")
        return json.dumps(result, ensure_ascii=False)
