"""Artifact download routes."""

from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request, Response

from dybot.artifacts import MAX_ARTIFACT_TAIL_BYTES, ArtifactIntegrityError


def register_artifact_routes(app: FastAPI, *, artifacts, catalog, file_user):
    def artifact_environment(credential, binding_id, environment_id):
        if binding_id is not None:
            if environment_id is not None:
                raise HTTPException(400, "Select either a binding or an environment")
            environment_id = catalog.resolve(credential.username, binding_id)
            if environment_id is None:
                raise HTTPException(404, "Binding not found")
        if environment_id is None:
            return credential.environment_id
        if (credential.environment_id not in (None, environment_id)
                or not catalog.resolve_environment(credential.username, environment_id)):
            raise HTTPException(404, "Environment not found")
        return environment_id

    @app.get("/api/artifacts/{artifact_id}")
    def download_artifact(
        artifact_id: str,
        request: Request,
        binding_id: str | None = Query(None, min_length=1, max_length=80),
        environment_id: str | None = Query(None, min_length=1, max_length=80),
    ):
        credential = file_user(request)
        environment_id = artifact_environment(credential, binding_id, environment_id)
        try:
            item = artifacts.read(credential.username, artifact_id, environment_id)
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

    @app.get("/api/artifacts/{artifact_id}/tail")
    def read_artifact_tail(
        artifact_id: str,
        request: Request,
        tail_bytes: int = Query(default=MAX_ARTIFACT_TAIL_BYTES, ge=1, le=MAX_ARTIFACT_TAIL_BYTES),
        binding_id: str | None = Query(None, min_length=1, max_length=80),
        environment_id: str | None = Query(None, min_length=1, max_length=80),
    ):
        credential = file_user(request)
        environment_id = artifact_environment(credential, binding_id, environment_id)
        try:
            item = artifacts.read_tail(credential.username, artifact_id, environment_id, limit=tail_bytes)
        except ArtifactIntegrityError:
            raise HTTPException(409, "Artifact failed integrity verification")
        if item is None:
            raise HTTPException(404, "Artifact not found")
        metadata, content = item
        return Response(content, media_type="text/plain", headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Artifact-Size": str(metadata["size"]),
            "X-Artifact-Tail-Bytes": str(len(content)),
        })
