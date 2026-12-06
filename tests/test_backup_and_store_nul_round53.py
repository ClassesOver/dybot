"""Regression tests for Round 53 NUL guards in WorkspaceBackups and Store."""

import pytest

from dybot.workspace.backup import WorkspaceBackups


def test_workspace_backups_admin_methods_reject_nul(migrated_store):
    backups = WorkspaceBackups(migrated_store.engine)
    with pytest.raises(ValueError, match="Unknown data scope"):
        backups.backfill("scope\x00bad")
    with pytest.raises(ValueError, match="Unknown data scope"):
        backups.register("scope\x00bad", "runner_1", "x" * 32)
    assert backups.revoke("scope\x00bad", "runner_1") is False
    assert backups.revoke("scope-ok", "runner\x00bad") is False


def test_store_user_grant_and_issue_reject_nul(migrated_store):
    store = migrated_store
    with pytest.raises(ValueError, match="Invalid username"):
        store.add_user("u\x001", "password123456")
    assert store.disable_user("u\x001") is False
    with pytest.raises(ValueError, match="Invalid username or environment_id"):
        store.grant_environment("u\x001", "env-1")
    with pytest.raises(ValueError, match="Invalid username or environment_id"):
        store.grant_environment("alice", "env\x001")
    with pytest.raises(ValueError, match="Invalid token issuance parameters"):
        store.issue("u\x001", "mcp")
    with pytest.raises(ValueError, match="Invalid token issuance parameters"):
        store.issue("alice", "mcp", environment_id="env\x001")
