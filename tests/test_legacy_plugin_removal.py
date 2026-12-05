from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, Table, inspect

from dybot.api import create_app
from dybot.project_data.research_answers import ResearchAnswers
from dybot.runtime.store import Store
from dybot.tools.catalog import Catalog


def test_active_plugin_endpoint_moves_to_private_upstream_before_tables_drop(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'plugin-removal.db'}"
    monkeypatch.setenv("DYBOT_DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0068_repair_mcp_trace_event_id")

    store = Store(url)
    store.add_user("alice", "test-password")
    store.add_environment("a", "A", "https://odoo.example", "db", "reader", "PASSWORD")
    store.grant_environment("alice", "a")
    Catalog(store.engine).bind_upstream(
        "binding-a", "private-service", "a", "alice", "https://mcp.example/base", "BASE_TOKEN",
    )
    answers = ResearchAnswers(store.engine)
    answers.register_scope("scope-a", "project-a", "a")
    answers.grant("scope-a", "alice", True)

    metadata = MetaData()
    tables = {
        name: Table(name, metadata, autoload_with=store.engine)
        for name in (
            "plugin_releases", "plugin_release_endpoints", "plugin_release_selections",
            "plugin_git_baselines", "plugin_drafts", "plugin_draft_revisions", "plugin_test_reports",
        )
    }
    with store.engine.begin() as connection:
        connection.execute(tables["plugin_git_baselines"].insert(), {
            "scope_id": "scope-a", "commit": "a" * 40, "files": {},
        })
        connection.execute(tables["plugin_drafts"].insert(), {
            "id": "draft-a", "scope_id": "scope-a", "commit": "a" * 40, "latest": 1,
        })
        connection.execute(tables["plugin_draft_revisions"].insert(), {
            "draft_id": "draft-a", "revision": 1, "files": {}, "username": "alice", "sha256": "b" * 64,
        })
        connection.execute(tables["plugin_test_reports"].insert(), {
            "draft_id": "draft-a", "revision": 1, "candidate_sha256": "b" * 64,
            "passed": True, "junit": b"<testsuite />",
        })
        connection.execute(tables["plugin_releases"].insert(), {
            "scope_id": "scope-a", "version": "v1", "draft_id": "draft-a", "revision": 1,
            "sha256": "b" * 64, "content": b"plugin archive",
        })
        connection.execute(tables["plugin_release_endpoints"].insert(), {
            "binding_id": "binding-a", "username": "alice", "version": "v1",
            "release_scope_id": "scope-a", "access_scope_id": "scope-a",
            "endpoint": "https://mcp.example/v1", "token_ref": "RELEASE_TOKEN",
            "tool_schema_digest": "c" * 64, "collection_fields": {"read": ["total"]},
            "resource_schema_digest": None, "collection_resources": None, "resource_catalog": None,
        })
        connection.execute(tables["plugin_release_selections"].insert(), {
            "binding_id": "binding-a", "release_scope_id": "scope-a", "version": "v1", "sequence": 1,
        })

    command.upgrade(config, "head")

    _, upstream = Catalog(store.engine).resolve_upstream("alice", "binding-a")
    assert upstream.endpoint == "https://mcp.example/v1"
    assert upstream.token_ref == "RELEASE_TOKEN"
    assert upstream.tool_schema_digest == "c" * 64
    assert upstream.collection_fields == {"read": ["total"]}
    assert "plugin_data_scopes" in inspect(store.engine).get_table_names()
    assert "research_answer_revisions" in inspect(store.engine).get_table_names()
    route_paths = {route.path for route in create_app(store).routes if hasattr(route, "path")}
    assert "/api/plugin-scopes" in route_paths
    assert "/api/plugin-scopes/{scope_id}/versions" not in route_paths
    assert "/api/plugin-scopes/{scope_id}/drafts" not in route_paths
    assert not {
        "plugin_git_baselines", "plugin_drafts", "plugin_draft_revisions", "plugin_test_reports",
        "plugin_releases", "plugin_release_checks", "plugin_release_endpoints",
        "plugin_release_selections", "plugin_draft_release_bases", "plugin_host_checks",
    } & set(inspect(store.engine).get_table_names())
