"""Remove database-backed plugin drafts, releases, and deployment selections."""

from uuid import uuid4

import sqlalchemy as sa
from alembic import op


revision = "0069_remove_plugin_management"
down_revision = "0068_repair_mcp_trace_event_id"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    active_endpoints = list(connection.execute(sa.text("""
        SELECT endpoint.binding_id, endpoint.username, endpoint.endpoint, endpoint.token_ref,
               endpoint.tool_schema_digest, endpoint.collection_fields,
               endpoint.resource_schema_digest, endpoint.collection_resources, endpoint.resource_catalog
        FROM plugin_release_selections AS selection
        JOIN plugin_release_endpoints AS endpoint
          ON endpoint.binding_id = selection.binding_id
         AND endpoint.release_scope_id = selection.release_scope_id
         AND endpoint.version = selection.version
    """)).mappings())
    active_keys = {(row["binding_id"], row["username"]) for row in active_endpoints}
    for endpoint in active_endpoints:
        duplicate = connection.execute(sa.text("""
            SELECT binding_id, username FROM mcp_private_upstreams
            WHERE endpoint = :endpoint
              AND NOT (binding_id = :binding_id AND username = :username)
            LIMIT 1
        """), endpoint).first()
        if duplicate and (duplicate[0], duplicate[1]) not in active_keys:
            raise RuntimeError(
                f"Cannot retire plugin release for binding {endpoint['binding_id']!r}: "
                f"endpoint {endpoint['endpoint']!r} is already assigned to another MCP upstream"
            )
    for endpoint in active_endpoints:
        connection.execute(sa.text("""
            UPDATE mcp_private_upstreams
            SET endpoint = :temporary_endpoint
            WHERE binding_id = :binding_id AND username = :username
        """), {
            "temporary_endpoint": f"https://plugin-retirement.invalid/{uuid4().hex}",
            "binding_id": endpoint["binding_id"],
            "username": endpoint["username"],
        })
    for endpoint in active_endpoints:
        connection.execute(sa.text("""
            UPDATE mcp_private_upstreams
            SET endpoint = :endpoint,
                token_ref = :token_ref,
                tool_schema_digest = :tool_schema_digest,
                collection_fields = :collection_fields,
                resource_schema_digest = :resource_schema_digest,
                collection_resources = :collection_resources,
                resource_catalog = :resource_catalog
            WHERE binding_id = :binding_id AND username = :username
        """), endpoint)

    for table in (
        "plugin_release_checks",
        "plugin_draft_release_bases",
        "plugin_release_selections",
        "plugin_release_endpoints",
        "plugin_releases",
        "plugin_test_reports",
        "plugin_draft_revisions",
        "plugin_drafts",
        "plugin_git_baselines",
        "plugin_host_checks",
    ):
        op.drop_table(table)


def downgrade():
    op.create_table(
        "plugin_git_baselines",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("commit", sa.String(64), primary_key=True),
        sa.Column("files", sa.JSON(), nullable=False),
    )
    op.create_table(
        "plugin_drafts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("commit", sa.String(64), nullable=False),
        sa.Column("latest", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["scope_id", "commit"], ["plugin_git_baselines.scope_id", "plugin_git_baselines.commit"]),
    )
    op.create_table(
        "plugin_draft_revisions",
        sa.Column("draft_id", sa.String(32), sa.ForeignKey("plugin_drafts.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
    )
    op.create_table(
        "plugin_test_reports",
        sa.Column("draft_id", sa.String(32), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("candidate_sha256", sa.String(64), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("junit", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"]),
    )
    op.create_table(
        "plugin_releases",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("version", sa.String(80), primary_key=True),
        sa.Column("draft_id", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_test_reports.draft_id", "plugin_test_reports.revision"]),
    )
    op.create_table(
        "plugin_release_checks",
        sa.Column("draft_id", sa.String(32), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("check", sa.String(32), primary_key=True),
        sa.Column("candidate_sha256", sa.String(64), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("junit", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"]),
    )
    op.create_table(
        "plugin_release_endpoints",
        sa.Column("binding_id", sa.String(80), primary_key=True),
        sa.Column("username", sa.String(80), primary_key=True),
        sa.Column("version", sa.String(80), primary_key=True),
        sa.Column("release_scope_id", sa.String(80), nullable=False),
        sa.Column("access_scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("endpoint", sa.String(500), nullable=False, unique=True),
        sa.Column("token_ref", sa.String(128), nullable=False),
        sa.Column("tool_schema_digest", sa.String(64)),
        sa.Column("collection_fields", sa.JSON()),
        sa.Column("resource_schema_digest", sa.String(64)),
        sa.Column("collection_resources", sa.JSON()),
        sa.Column("resource_catalog", sa.JSON()),
        sa.ForeignKeyConstraint(["binding_id", "username"], ["mcp_private_upstreams.binding_id", "mcp_private_upstreams.username"]),
        sa.ForeignKeyConstraint(["release_scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"]),
    )
    op.create_table(
        "plugin_release_selections",
        sa.Column("binding_id", sa.String(80), sa.ForeignKey("mcp_environment_bindings.id"), primary_key=True),
        sa.Column("release_scope_id", sa.String(80), nullable=False),
        sa.Column("version", sa.String(80), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["release_scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"]),
    )
    op.create_table(
        "plugin_draft_release_bases",
        sa.Column("draft_id", sa.String(32), sa.ForeignKey("plugin_drafts.id"), primary_key=True),
        sa.Column("scope_id", sa.String(80), nullable=False),
        sa.Column("version", sa.String(80), nullable=False),
        sa.ForeignKeyConstraint(["scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"]),
    )
    op.create_table(
        "plugin_host_checks",
        sa.Column("binding_id", sa.String(80), primary_key=True),
        sa.Column("username", sa.String(80), primary_key=True),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["binding_id", "username"], ["mcp_private_upstreams.binding_id", "mcp_private_upstreams.username"]),
    )
