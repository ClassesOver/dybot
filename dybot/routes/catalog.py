"""Web MCP catalog routes."""

from fastapi import Depends, FastAPI, HTTPException, Query, Response


def register_catalog_routes(app: FastAPI, *, catalog, web_user):
    @app.get("/api/mcp/catalog")
    def web_catalog(credential=Depends(web_user)):
        return catalog.list(credential.username, show_disabled=True)

    @app.get("/api/mcp/bindings/{binding_id}/calls")
    def web_mcp_calls(binding_id: str, response: Response, limit: int = Query(default=50, ge=1, le=200),
                      credential=Depends(web_user)):
        items = catalog.calls(credential.username, binding_id, limit)
        if items is None:
            raise HTTPException(404, "MCP binding not found")
        response.headers["Cache-Control"] = "private, no-store"
        return items
