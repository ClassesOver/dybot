import os
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from dybot.store import RequestConflict, Store

COOKIE = "dybot_session"
mcp_user: ContextVar[str] = ContextVar("mcp_user")


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class CheckRequest(BaseModel):
    request_id: str = Field(min_length=1, max_length=120)


class RunResult(BaseModel):
    id: str
    environment_id: str
    username: str
    status: str
    result: dict | None


class RevokeRequest(BaseModel):
    token: str = Field(min_length=1, max_length=128)


def create_app(store=None):
    store = store if store is not None else Store(os.environ["DYBOT_DATABASE_URL"])
    mcp = FastMCP("dybot", host="0.0.0.0", stateless_http=True, json_response=True)
    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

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

    @app.post("/api/session")
    def login(data: Login, request: Request, response: Response):
        if not store.authenticate(data.username, data.password):
            raise HTTPException(401, "Invalid credentials")
        old_secret = request.cookies.get(COOKIE, "")
        old = store.identify(old_secret, "web")
        if old:
            store.revoke(old_secret, "web", old.username)
        secret, csrf = store.issue(data.username, "web")
        response.set_cookie(COOKIE, secret, max_age=8 * 3600, httponly=True,
                            secure=True, samesite="strict")
        return {"username": data.username, "csrf_token": csrf}

    @app.get("/api/session")
    def session(credential=Depends(web_user)):
        return {"username": credential.username, "csrf_token": credential.csrf_token}

    @app.delete("/api/session", status_code=204)
    def logout(request: Request, response: Response, credential=Depends(web_write)):
        store.revoke(request.cookies[COOKIE], "web", credential.username)
        response.delete_cookie(COOKIE, httponly=True, secure=True, samesite="strict")

    @app.post("/api/tokens", status_code=201)
    def issue_token(response: Response, credential=Depends(web_write)):
        response.headers["Cache-Control"] = "no-store"
        token, _ = store.issue(credential.username, "mcp")
        return {"token": token}

    @app.post("/api/tokens/revoke", status_code=204)
    def revoke_token(data: RevokeRequest, credential=Depends(web_write)):
        store.revoke(data.token, "mcp", credential.username)

    @app.get("/api/environments")
    def environments(credential=Depends(web_user)):
        return store.environments(credential.username)

    @app.post("/api/environments/{environment_id}/check", status_code=202)
    def start_check(environment_id: str, data: CheckRequest, credential=Depends(web_write)):
        try:
            run = store.start_check(credential.username, environment_id, data.request_id)
        except RequestConflict:
            raise HTTPException(409, "Request ID already used for a different environment")
        if run is None:
            raise HTTPException(404, "Environment not found")
        return run

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, credential=Depends(web_user)):
        run = store.get_run(credential.username, run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        return run

    @mcp.tool()
    def environment_list() -> list[dict]:
        """List environments the current account may access."""
        return store.environments(mcp_user.get())

    @mcp.tool()
    def environment_check_start(environment_id: str, request_id: str) -> RunResult:
        """Queue an idempotent read-only Odoo connection check."""
        CheckRequest(request_id=request_id)
        try:
            run = store.start_check(mcp_user.get(), environment_id, request_id)
        except RequestConflict:
            raise ValueError("Request ID already used for a different environment")
        if run is None:
            raise ValueError("Environment not found")
        return RunResult.model_validate(run)

    @mcp.tool()
    def run_get(run_id: str) -> RunResult:
        """Read a run in an authorized environment."""
        run = store.get_run(mcp_user.get(), run_id)
        if run is None:
            raise ValueError("Run not found")
        return RunResult.model_validate(run)

    async def authenticated_mcp(scope, receive, send):
        headers = Headers(scope=scope)
        if headers.get("origin"):
            await JSONResponse({"detail": "Browser origins are not allowed"}, 403)(scope, receive, send)
            return
        scheme, _, token = headers.get("authorization", "").partition(" ")
        credential = None
        if scheme.lower() == "bearer" and token:
            credential = await run_in_threadpool(store.identify, token, "mcp")
        if credential is None:
            await JSONResponse({"detail": "Bearer token required"}, 401,
                               headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        if scope.get("query_string"):
            await JSONResponse({"detail": "Binding-specific MCP is unavailable"}, 400)(scope, receive, send)
            return
        context = mcp_user.set(credential.username)
        try:
            await mcp_app(scope, receive, send)
        finally:
            mcp_user.reset(context)

    class AuthenticatedMCP:
        async def __call__(self, scope, receive, send):
            await authenticated_mcp(scope, receive, send)

    app.add_route("/mcp", AuthenticatedMCP(), methods=["GET", "POST", "DELETE"])
    frontend = Path(os.getenv("DYBOT_WEB_DIST", "web/dist"))
    if (frontend / "index.html").is_file() and (frontend / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=frontend / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def workbench():
            return FileResponse(frontend / "index.html", headers={"Cache-Control": "no-cache"})

    return app
