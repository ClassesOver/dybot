"""Resolve authorized Superpowers projects to server-side workspaces."""

import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from dybot.project_data.research_answers import DataScope, ScopeMember
from dybot.runtime.store import Environment, EnvironmentGrant, User


def workspace_for_scope(engine, username: str, environment_id: str | None, scope_id: str | None,
                        *, write: bool = False) -> Path:
    workspace, _ = workspace_access_for_scope(engine, username, environment_id, scope_id, write=write)
    return workspace


def workspace_access_for_scope(engine, username: str, environment_id: str | None, scope_id: str | None,
                               *, write: bool = False, create: bool = True) -> tuple[Path, bool]:
    if not scope_id:
        raise ValueError("Select a project data scope when connecting to Superpowers MCP")
    if any(isinstance(value, str) and "\x00" in value for value in (username, environment_id, scope_id)):
        raise ValueError("Project data scope not found")
    root_value = os.environ.get("DYBOT_WORKSPACES_ROOT", "").strip()
    if not root_value:
        raise ValueError("DYBOT_WORKSPACES_ROOT is not configured")

    root = Path(root_value).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Superpowers workspace root must be a real directory")
    root = root.resolve(strict=True)

    with Session(engine) as db:
        statement = (
            select(ScopeMember.can_write).select_from(DataScope)
            .join(ScopeMember, ScopeMember.scope_id == DataScope.id)
            .join(User, User.username == ScopeMember.username)
            .join(EnvironmentGrant, EnvironmentGrant.username == User.username)
            .where(
                DataScope.id == scope_id,
                DataScope.environment_id == environment_id,
                User.username == username,
                User.active.is_(True),
                EnvironmentGrant.environment_id == DataScope.environment_id,
            )
        )
        if write:
            statement = statement.join(Environment, Environment.id == DataScope.environment_id).where(
                ScopeMember.can_write.is_(True), Environment.active.is_(True),
            )
        can_write = db.scalar(statement)
        if can_write is None:
            raise ValueError("Project data scope not found")

    workspace = root / scope_id
    if workspace.parent != root or workspace.name in (".", "..") or workspace.is_symlink():
        raise ValueError("Registered project workspace is unavailable")
    if create:
        try:
            workspace.mkdir(mode=0o750, exist_ok=True)
        except FileExistsError as exc:
            raise ValueError("Registered project workspace is unavailable") from exc
    resolved = workspace.resolve(strict=create)
    if not resolved.is_relative_to(root):
        raise ValueError("Project workspace escapes the configured workspace root")
    return resolved, can_write
