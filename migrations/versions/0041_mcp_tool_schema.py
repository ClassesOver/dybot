"""Store the discovered tool schema digest for each private MCP endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "0041_mcp_tool_schema"
down_revision = "0040_check_binding_revision"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mcp_private_upstreams", sa.Column("tool_schema_digest", sa.String(64)))


def downgrade():
    op.drop_column("mcp_private_upstreams", "tool_schema_digest")
