"""Keep tool collection approvals on the registered release endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "0043_plugin_tool_collection"
down_revision = "0042_mcp_tool_collection"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("plugin_release_endpoints", sa.Column("tool_schema_digest", sa.String(64)))
    op.add_column("plugin_release_endpoints", sa.Column("collection_fields", sa.JSON()))


def downgrade():
    op.drop_column("plugin_release_endpoints", "collection_fields")
    op.drop_column("plugin_release_endpoints", "tool_schema_digest")
