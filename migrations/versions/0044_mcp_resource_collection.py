"""Pin MCP resource contracts and explicitly approved resource fields."""

import sqlalchemy as sa
from alembic import op

revision = "0044_mcp_resource_collection"
down_revision = "0043_plugin_tool_collection"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mcp_private_upstreams", sa.Column("resource_schema_digest", sa.String(64)))
    op.add_column("mcp_private_upstreams", sa.Column("collection_resources", sa.JSON()))
    op.add_column("plugin_release_endpoints", sa.Column("resource_schema_digest", sa.String(64)))
    op.add_column("plugin_release_endpoints", sa.Column("collection_resources", sa.JSON()))


def downgrade():
    op.drop_column("plugin_release_endpoints", "collection_resources")
    op.drop_column("plugin_release_endpoints", "resource_schema_digest")
    op.drop_column("mcp_private_upstreams", "collection_resources")
    op.drop_column("mcp_private_upstreams", "resource_schema_digest")
