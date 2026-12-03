"""Freeze private MCP tool collections and their approved output fields."""

import sqlalchemy as sa
from alembic import op

revision = "0042_mcp_tool_collection"
down_revision = "0041_mcp_tool_schema"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mcp_private_upstreams", sa.Column("collection_fields", sa.JSON()))
    op.add_column("runs", sa.Column("tool_collection", sa.JSON()))


def downgrade():
    op.drop_column("runs", "tool_collection")
    op.drop_column("mcp_private_upstreams", "collection_fields")
