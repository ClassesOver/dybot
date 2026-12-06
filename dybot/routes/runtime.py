"""Environment and run routes."""

from fastapi import Depends, FastAPI, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from dybot.runtime.store import RequestConflict


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=120)

    @field_validator("request_id")
    @classmethod
    def check_no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("request_id must not contain NUL characters")
        return value


class RunResult(BaseModel):
    id: str
    environment_id: str
    username: str
    status: str
    result: dict | None


def register_runtime_routes(app: FastAPI, *, store, artifacts, web_user, web_write):
    def _check_database():
        try:
            with store.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except (OSError, SQLAlchemyError) as exc:
            raise HTTPException(503, "Database unavailable") from exc

    @app.get("/api/health", include_in_schema=False)
    def health(response: Response):
        _check_database()
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ok"}

    @app.get("/api/ready", include_in_schema=False)
    def ready(response: Response):
        _check_database()
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ok", "database": "ok"}

    @app.get("/api/environments")
    def environments(credential=Depends(web_user)):
        return store.environments(credential.username)

    @app.post("/api/environments/{environment_id}/check", status_code=202)
    def start_check(environment_id: str, data: CheckRequest, credential=Depends(web_write)):
        try:
            run = store.start_check(credential.username, environment_id, data.request_id)
        except RequestConflict:
            raise HTTPException(409, "Request ID already used for a different check")
        if run is None:
            raise HTTPException(404, "Environment not found")
        return run

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, res: Response, credential=Depends(web_user)):
        run = store.get_run(credential.username, run_id)
        if run is None:
            raise HTTPException(404, "Run not found")
        res.headers["Cache-Control"] = "private, no-store"
        return run

    @app.get("/api/runs/{run_id}/artifacts")
    def list_run_artifacts(run_id: str, res: Response, credential=Depends(web_user)):
        items = artifacts.list(credential.username, run_id)
        if items is None:
            raise HTTPException(404, "Run not found")
        res.headers["Cache-Control"] = "private, no-store"
        return items
