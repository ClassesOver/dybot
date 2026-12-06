"""Regression tests for Round 51 PostgreSQL NUL hardening across MCP gateway, catalog, scopes, and workspace."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from dybot.api import create_app
from dybot.project_data.research_answers import ResearchAnswers
from dybot.superpowers.workspace import workspace_access_for_scope
from dybot.tools.catalog import Catalog


def test_catalog_lookup_methods_reject_nul_cleanly(migrated_store):
    catalog = Catalog(migrated_store.engine)
    assert catalog.resolve("alice", "b\x001") is None
    assert catalog.resolve("ali\x00ce", "b1") is None
    assert catalog.resolve_upstream("alice", "b\x001") is None
    assert catalog.upstream_binding_for_audit("alice", "b\x001") is None
    assert catalog.resolve_environment("alice", "e\x001") is None
    assert catalog.private_service_binding("alice", "s\x001", "e1") is None
    assert catalog.private_service_binding("alice", "s1", "e\x001") is None
    assert catalog.calls("alice", "b\x001") is None
    assert catalog.list("alice", binding_id="b\x001") == []
    assert catalog.list("alice", environment_id="e\x001") == []


def test_research_answers_and_workspace_reject_nul_cleanly(migrated_store, tmp_path, monkeypatch):
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(tmp_path))
    answers = ResearchAnswers(migrated_store.engine)
    assert answers.scope_environment("alice", "s\x001") is None
    assert answers.scope_for_environment("alice", "e\x001") is None
    assert answers.list_scopes("alice", environment_id="e\x001") == []
    assert answers.list_scopes("alice", scope_id="s\x001") == []
    with pytest.raises(ValueError, match="Scope and environment grant required"):
        answers.grant("s\x001", "alice", True)
    with pytest.raises(ValueError, match="Project data scope not found"):
        workspace_access_for_scope(migrated_store.engine, "alice", "e1", "s\x001")
    with pytest.raises(ValueError, match="Project data scope not found"):
        workspace_access_for_scope(migrated_store.engine, "alice", "e\x001", "s1")


def test_http_mcp_gateway_and_superpowers_files_reject_nul_without_500(
    migrated_store, tmp_path, monkeypatch,
):
    monkeypatch.setenv("DYBOT_WORKSPACES_ROOT", str(tmp_path))
    user = f"gw_u_{uuid4().hex[:8]}"
    env_id = f"gw-env-{uuid4().hex[:8]}"
    migrated_store.add_user(user, "password123456")
    migrated_store.add_environment(env_id, "GW Env", "https://odoo.example", "db1", "admin", "secret")
    migrated_store.grant_environment(user, env_id)
    token, _ = migrated_store.issue(user, "mcp", environment_id=env_id)

    app = create_app(migrated_store)
    with TestClient(app, base_url="https://testserver") as client:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        for query in ("binding_id=b%001", "service_id=s%001", "environment_id=e%001"):
            resp = client.post(f"/mcp?{query}", headers=headers, json=body)
            assert resp.status_code == 400

        login = client.post("/api/session", json={"username": user, "password": "password123456"})
        assert login.status_code == 200
        files_resp = client.get("/api/superpowers/files/bad%00scope")
        assert files_resp.status_code == 404
