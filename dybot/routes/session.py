"""Web session and MCP token routes."""

import os

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from dybot.runtime.ratelimit import SlidingWindowLimiter

COOKIE = "dybot_session"


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=1024)


class RevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=128)


class EnvironmentTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expires_in_days: int | None = Field(default=None, strict=True, ge=1, le=3650)


def register_session_routes(app: FastAPI, *, store, web_user, web_write):
    login_limit = int(os.getenv("DYBOT_LOGIN_RATE_LIMIT", "30"))
    login_limiter = SlidingWindowLimiter(max_calls=max(1, login_limit), window_seconds=60.0)
    ip_login_limiter = SlidingWindowLimiter(max_calls=max(10, login_limit * 3), window_seconds=60.0)
    secure_cookie = os.getenv("DYBOT_INSECURE_COOKIE", "").strip() not in ("1", "true", "yes")

    @app.post("/api/session")
    def login(data: Login, request: Request, response: Response):
        client_host = request.client.host if request.client else "unknown"
        ip_login_limiter.enforce(client_host, detail="Too many sign-in attempts; please retry later")
        login_limiter.enforce(f"{client_host}:{data.username}", detail="Too many sign-in attempts; please retry later")
        if not store.authenticate(data.username, data.password):
            raise HTTPException(401, "Invalid credentials")
        old_secret = request.cookies.get(COOKIE, "")
        old = store.identify(old_secret, "web")
        if old:
            store.revoke(old_secret, "web", old.username)
        try:
            secret, csrf = store.issue(data.username, "web")
        except PermissionError as exc:
            raise HTTPException(401, "Invalid credentials") from exc
        response.headers["Cache-Control"] = "no-store"
        response.set_cookie(COOKIE, secret, max_age=8 * 3600, httponly=True,
                            secure=secure_cookie, samesite="strict")
        return {
            "username": data.username,
            "csrf_token": csrf,
            "environment_admin": store.is_environment_admin(data.username),
        }

    @app.get("/api/session")
    def session(response: Response, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return {
            "username": credential.username,
            "csrf_token": credential.csrf_token,
            "environment_admin": store.is_environment_admin(credential.username),
        }

    @app.delete("/api/session", status_code=204)
    def logout(request: Request, response: Response, credential=Depends(web_write)):
        store.revoke(request.cookies[COOKIE], "web", credential.username)
        response.delete_cookie(COOKIE, httponly=True, secure=secure_cookie, samesite="strict")

    @app.post("/api/environments/{environment_id}/mcp-tokens", status_code=201)
    def issue_environment_token(environment_id: str, response: Response,
                                data: EnvironmentTokenRequest = EnvironmentTokenRequest(),
                                credential=Depends(web_write)):
        response.headers["Cache-Control"] = "no-store"
        try:
            lifetime = data.expires_in_days * 86400 if data.expires_in_days is not None else None
            token, _ = store.issue(credential.username, "mcp", environment_id=environment_id, lifetime=lifetime)
        except PermissionError as exc:
            raise HTTPException(404, "Environment not found") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"token": token, "environment_id": environment_id}

    @app.post("/api/tokens/revoke", status_code=204)
    def revoke_token(data: RevokeRequest, credential=Depends(web_write)):
        store.revoke(data.token, "mcp", credential.username)

    @app.get("/api/environments/{environment_id}/mcp-tokens")
    def environment_tokens(environment_id: str, response: Response, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "no-store"
        return store.list_environment_tokens(credential.username, environment_id)

    @app.delete("/api/environments/{environment_id}/mcp-tokens/{identifier}", status_code=204)
    def revoke_environment_token(environment_id: str, identifier: str, credential=Depends(web_write)):
        store.revoke_environment_token(credential.username, environment_id, identifier)
