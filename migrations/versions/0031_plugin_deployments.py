"""Persist environment plugin selections and private release endpoints."""

import sqlalchemy as sa
from alembic import op

revision = "0031_plugin_deployments"
down_revision = "0030_plugin_releases"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_release_endpoints",
        sa.Column("binding_id", sa.String(80), primary_key=True),
        sa.Column("username", sa.String(80), primary_key=True),
        sa.Column("version", sa.String(80), primary_key=True),
        sa.Column("release_scope_id", sa.String(80), nullable=False),
        sa.Column("access_scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("endpoint", sa.String(500), nullable=False, unique=True),
        sa.Column("token_ref", sa.String(128), nullable=False),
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


def downgrade():
    op.drop_table("plugin_release_selections")
    op.drop_table("plugin_release_endpoints")
