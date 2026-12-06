"""Project scope and attachment routes."""

from fastapi import HTTPException, Request, Response, Depends
from starlette.concurrency import run_in_threadpool

from dybot.artifacts import ArtifactIntegrityError, MAX_ARTIFACT_BYTES
from dybot.responses import private_attachment_response


def register(app, *, answers, web_user, file_user):
    @app.get("/api/plugin-scopes")
    def web_project_scopes(response: Response, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return answers.list_scopes(credential.username)

    @app.post("/api/plugin-scopes/{scope_id}/artifacts", status_code=201)
    async def upload_scope_artifact(scope_id: str, name: str, request: Request):
        credential = await run_in_threadpool(file_user, request, write=True)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_ARTIFACT_BYTES:
                raise HTTPException(413, "Attachment exceeds 8 MiB")
            body.extend(chunk)
        try:
            item = await run_in_threadpool(
                answers.upload, credential.username, scope_id, name, bytes(body),
                environment_id=credential.environment_id,
            )
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, "Attachment failed integrity verification") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Data scope not found")
        return item

    @app.get("/api/plugin-scopes/{scope_id}/artifacts/{artifact_id}")
    def download_scope_artifact(scope_id: str, artifact_id: str, request: Request):
        credential = file_user(request)
        try:
            item = answers.download(credential.username, scope_id, artifact_id, environment_id=credential.environment_id)
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, "Attachment failed integrity verification") from exc
        if item is None:
            raise HTTPException(404, "Attachment not found")
        metadata, content = item
        return private_attachment_response(content, metadata.name)
