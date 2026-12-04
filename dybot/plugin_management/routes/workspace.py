"""Workspace backup and restore routes."""

import os

from fastapi import Depends, HTTPException, Response, Path as PathParam
from pydantic import BaseModel, Field

from dybot.artifacts import ArtifactIntegrityError
from dybot.plugin_management.workspace.backup import BackupConflict, SignedEntry
from dybot.plugin_management.workspace.restore import RestoreBatch
from dybot.plugin_management.routes.dependencies import backup_token

class BackupAcknowledgement(BaseModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

def register(app, *, backups, restores, web_user, web_write):
    @app.get("/api/workspace-backups/{scope_id}/next")
    def next_workspace_backup(scope_id: str, response: Response, token=Depends(backup_token)):
        try:
            item = backups.next(scope_id, token, os.getenv("DYBOT_BACKUP_SIGNING_KEY", ""))
        except ValueError as exc:
            raise HTTPException(503, "Workspace backup signing key unavailable") from exc
        if item is None:
            raise HTTPException(404, "Backup scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.get("/api/workspace-backups/{scope_id}/{sequence}/blobs/{digest}")
    def workspace_backup_blob(scope_id: str, digest: str,
                              sequence: int = PathParam(ge=1, le=2147483647), token=Depends(backup_token)):
        try:
            content = backups.blob(scope_id, sequence, digest, token)
        except ArtifactIntegrityError as exc:
            raise HTTPException(409, "Backup artifact failed integrity verification") from exc
        if content is None:
            raise HTTPException(404, "Backup artifact not found")
        return Response(content, media_type="application/octet-stream", headers={"Cache-Control": "private, no-store"})

    @app.post("/api/workspace-backups/{scope_id}/{sequence}/ack")
    def acknowledge_workspace_backup(scope_id: str, data: BackupAcknowledgement,
                                     sequence: int = PathParam(ge=1, le=2147483647),
                                     token=Depends(backup_token)):
        try:
            item = backups.acknowledge(scope_id, sequence, data.sha256, token)
        except BackupConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Backup scope not found")
        return item

    @app.get("/api/plugin-scopes/{scope_id}/backup-status")
    def web_workspace_backup_status(scope_id: str, response: Response, credential=Depends(web_user)):
        item = backups.status(credential.username, scope_id)
        if item is None:
            raise HTTPException(404, "Data scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.post("/api/plugin-scopes/{scope_id}/restore/preview")
    def preview_workspace_restore(scope_id: str, entry: SignedEntry, response: Response, credential=Depends(web_write)):
        try:
            item = restores.preview(credential.username, scope_id, entry, os.getenv("DYBOT_BACKUP_VERIFY_KEY", ""))
        except (ValueError, ArtifactIntegrityError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Restore scope not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.post("/api/plugin-scopes/{scope_id}/restore/{preview_id}/confirm")
    def confirm_workspace_restore(scope_id: str, preview_id: str, entry: SignedEntry, response: Response,
                                  credential=Depends(web_write)):
        try:
            item = restores.confirm(credential.username, scope_id, preview_id, entry,
                                    os.getenv("DYBOT_BACKUP_VERIFY_KEY", ""))
        except (ValueError, ArtifactIntegrityError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Restore preview not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    def restore_workspace_batch(scope_id, batch, response, credential, preview_id=None):
        try:
            item = restores.restore_batch(credential.username, scope_id, batch,
                                         os.getenv("DYBOT_BACKUP_VERIFY_KEY", ""), preview_id=preview_id)
        except (ValueError, ArtifactIntegrityError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if item is None:
            raise HTTPException(404, "Restore scope or preview not found")
        response.headers["Cache-Control"] = "private, no-store"
        return item

    @app.post("/api/plugin-scopes/{scope_id}/restore/batch/preview")
    def preview_workspace_batch(scope_id: str, batch: RestoreBatch, response: Response, credential=Depends(web_write)):
        return restore_workspace_batch(scope_id, batch, response, credential)

    @app.post("/api/plugin-scopes/{scope_id}/restore/batch/{preview_id}/confirm")
    def confirm_workspace_batch(scope_id: str, preview_id: str, batch: RestoreBatch, response: Response,
                                credential=Depends(web_write)):
        return restore_workspace_batch(scope_id, batch, response, credential, preview_id)
