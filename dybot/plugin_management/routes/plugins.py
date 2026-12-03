"""Plugin scope, draft, release, and deployment routes."""

from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from dybot.artifacts import MAX_ARTIFACT_BYTES, ArtifactIntegrityError
from dybot.plugin_management.drafts import DraftChanges, PluginDraftConflict

def register(app, mcp, *, answers, plugin_releases, plugin_drafts, plugin_deployments,
             web_user, web_write, file_user, mcp_user, bound_environment, mcp_data_scope):
    @app.get("/api/plugin-scopes")
    def web_plugin_scopes(response: Response, credential=Depends(web_user)):
        response.headers["Cache-Control"] = "private, no-store"
        return answers.list_scopes(credential.username)

    @app.get("/api/plugin-scopes/{scope_id}/versions")
    def web_plugin_versions(scope_id: str, response: Response, credential=Depends(web_user)):
        item = plugin_releases.versions(credential.username, scope_id)
        if item is None:
            raise HTTPException(404, "Data scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @mcp.tool()
    def plugin_list() -> list[dict[str, object]]:
        """List authorized plugin data scopes and projects."""
        return answers.list_scopes(
            mcp_user.get(), bound_environment(), scope_id=mcp_data_scope.get(),
        )

    @mcp.tool()
    def plugin_version_list(scope_id: str) -> dict[str, object]:
        """List Git baselines, drafts, and published releases for an authorized plugin scope."""
        bound_scope = mcp_data_scope.get()
        if bound_scope is not None and scope_id != bound_scope:
            raise ValueError("Data scope does not match connection binding")
        item = plugin_releases.versions(mcp_user.get(), scope_id, environment_id=bound_environment())
        if item is None:
            raise ValueError("Data scope not found")
        return item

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
        filename = quote(metadata.name, safe="")
        return Response(content, media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        })

    @app.post("/api/plugin-scopes/{scope_id}/drafts", status_code=201)
    def create_plugin_draft(scope_id: str, response: Response, commit: str | None = None,
                            version: str | None = None, credential=Depends(web_write)):
        try:
            item = plugin_drafts.create(credential.username, scope_id, commit, version=version)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Plugin baseline not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.get("/api/plugin-scopes/{scope_id}/drafts/{draft_id}")
    def read_plugin_draft(scope_id: str, draft_id: str, response: Response, revision: int | None = None,
                          diff: bool = False, credential=Depends(web_user)):
        item = plugin_drafts.read(credential.username, scope_id, draft_id, revision, diff=diff)
        if item is None:
            raise HTTPException(404, "Plugin draft not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.patch("/api/plugin-scopes/{scope_id}/drafts/{draft_id}")
    def save_plugin_draft(scope_id: str, draft_id: str, change: DraftChanges, response: Response,
                          credential=Depends(web_write)):
        try:
            item = plugin_drafts.save(credential.username, scope_id, draft_id, change)
        except PluginDraftConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Plugin draft not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.get("/api/plugin-scopes/{scope_id}/drafts/{draft_id}/{revision}/test-report")
    def plugin_test_report(scope_id: str, draft_id: str, revision: int, check: str = "candidate_pytest",
                           credential=Depends(web_user)):
        report = plugin_releases.report(credential.username, scope_id, draft_id, revision, check)
        if report is None:
            raise HTTPException(404, "Plugin test report not found")
        return Response(report, media_type="application/xml", headers={
            "Content-Disposition": 'attachment; filename="plugin-test.junit.xml"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/plugin-scopes/{scope_id}/drafts/{draft_id}/{revision}/release-checks")
    def plugin_release_checks(scope_id: str, draft_id: str, revision: int, response: Response,
                              credential=Depends(web_user)):
        try:
            result = plugin_releases.review(credential.username, scope_id, draft_id, revision)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Plugin draft revision not found")
        response.headers["Cache-Control"] = "private, no-store"
        return result

    @app.get("/api/plugin-scopes/{scope_id}/releases/{version}")
    def download_plugin_release(scope_id: str, version: str, credential=Depends(web_user)):
        try:
            content = plugin_releases.download(credential.username, scope_id, version)
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        if content is None:
            raise HTTPException(404, "Plugin release not found")
        return Response(content, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="plugin.zip"',
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        })

    @app.get("/api/plugin-bindings/{binding_id}/release")
    def plugin_release_status(binding_id: str, response: Response, credential=Depends(web_user)):
        result = plugin_deployments.status(credential.username, binding_id)
        if result is None:
            raise HTTPException(404, "Plugin release selection not found")
        response.headers["Cache-Control"] = "private, no-store"
        return result
