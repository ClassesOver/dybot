import json
import os
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import FileResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from dybot.artifacts import ArtifactIntegrityError, ArtifactService
from dybot.catalog import Catalog
from dybot.store import RequestConflict, Store
from dybot.testbot.batches import BatchRequest, Batches, Target

COOKIE = "dybot_session"
mcp_user: ContextVar[str] = ContextVar("mcp_user")
mcp_binding: ContextVar[tuple[str, str] | None] = ContextVar("mcp_binding", default=None)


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
    catalog = Catalog(store.engine)
    artifacts = ArtifactService(store.engine)
    batches = Batches(store.engine)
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

    @app.get("/api/runs/{run_id}/artifacts")
    def list_run_artifacts(run_id: str, res: Response, credential=Depends(web_user)):
        items = artifacts.list(credential.username, run_id)
        if items is None:
            raise HTTPException(404, "Run not found")
        res.headers["Cache-Control"] = "private, no-store"
        return items

    @app.get("/api/artifacts/{artifact_id}")
    def download_artifact(artifact_id: str, credential=Depends(web_user)):
        try:
            item = artifacts.read(credential.username, artifact_id)
        except ArtifactIntegrityError:
            raise HTTPException(409, "Artifact failed integrity verification")
        if item is None:
            raise HTTPException(404, "Artifact not found")
        metadata, content = item
        filename = quote(metadata["name"], safe="")
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    @mcp.resource("dybot://artifacts/{artifact_id}", mime_type="application/octet-stream")
    def artifact_resource(artifact_id: str) -> bytes:
        binding = mcp_binding.get()
        item = artifacts.read(mcp_user.get(), artifact_id, binding[1] if binding else None)
        if item is None:
            raise ValueError("Artifact not found")
        return item[1]

    @app.post("/api/test-batches", status_code=202)
    def start_test_batch(data: BatchRequest, credential=Depends(web_write)):
        try:
            batch = batches.start(credential.username, data.targets, data.request_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        if batch is None:
            raise HTTPException(404, "Batch target not found")
        return batch

    @app.get("/api/test-batches/{batch_id}")
    def get_test_batch(batch_id: str, credential=Depends(web_user)):
        batch = batches.get(credential.username, batch_id)
        if batch is None:
            raise HTTPException(404, "Batch not found")
        return batch

    @mcp.tool()
    def test_batch_start(targets: list[Target], request_id: str) -> dict:
        """Submit immutable script revisions in authorized environments."""
        binding = mcp_binding.get()
        batch = batches.start(mcp_user.get(), targets, request_id, binding[1] if binding else None)
        if batch is None:
            raise ValueError("Batch target not found")
        return batch

    @mcp.tool()
    def test_batch_get(batch_id: str) -> dict:
        """Read a batch if its full environment scope is authorized."""
        binding = mcp_binding.get()
        batch = batches.get(mcp_user.get(), batch_id, binding[1] if binding else None)
        if batch is None:
            raise ValueError("Batch not found")
        return batch

    @app.get("/api/mcp/catalog")
    def web_catalog(credential=Depends(web_user)):
        return catalog.list(credential.username, show_disabled=True)

    @mcp.resource("dybot://mcp/catalog", mime_type="application/json")
    def mcp_catalog() -> str:
        binding = mcp_binding.get()
        return json.dumps(catalog.list(mcp_user.get(), binding[0] if binding else None),
                          ensure_ascii=False)

    @mcp.tool()
    def run_artifact_list(run_id: str) -> list[dict]:
        """List immutable artifacts for an authorized run."""
        binding = mcp_binding.get()
        items = artifacts.list(mcp_user.get(), run_id, binding[1] if binding else None)
        if items is None:
            raise ValueError("Run not found")
        return items

    @mcp.tool()
    def environment_list() -> list[dict]:
        """List environments the current account may access."""
        binding = mcp_binding.get()
        rows = store.environments(mcp_user.get())
        return [row for row in rows if row["id"] == binding[1]] if binding else rows

    @mcp.tool()
    def environment_check_start(environment_id: str, request_id: str) -> RunResult:
        """Queue an idempotent read-only Odoo connection check."""
        binding = mcp_binding.get()
        if binding and environment_id != binding[1]:
            raise ValueError("Environment does not match connection binding")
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
        binding = mcp_binding.get()
        run = store.get_run(mcp_user.get(), run_id)
        if run is None or (binding and run["environment_id"] != binding[1]):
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
        binding = None
        query = scope.get("query_string", b"")
        if query:
            try:
                parameters = parse_qs(query.decode("ascii"), strict_parsing=True,
                                      keep_blank_values=True, max_num_fields=1)
                (identifier,) = parameters["binding_id"]
                if not 1 <= len(identifier) <= 80:
                    raise ValueError("Invalid binding ID")
            except (UnicodeError, ValueError, KeyError):
                await JSONResponse({"detail": "Invalid MCP binding query"}, 400)(scope, receive, send)
                return
            environment_id = await run_in_threadpool(catalog.resolve, credential.username, identifier)
            if environment_id is None:
                await JSONResponse({"detail": "Binding not found"}, 404)(scope, receive, send)
                return
            binding = identifier, environment_id
        context = mcp_user.set(credential.username)
        binding_context = mcp_binding.set(binding)
        try:
            await mcp_app(scope, receive, send)
        finally:
            mcp_binding.reset(binding_context)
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
