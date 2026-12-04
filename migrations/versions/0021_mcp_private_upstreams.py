"""Register private Streamable HTTP MCP endpoints per user and binding."""

import sqlalchemy as sa
from alembic import op

revision = "0021_mcp_private_upstreams"
down_revision = "0020_replica_remote"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_private_upstreams",
        sa.Column("binding_id", sa.String(80), sa.ForeignKey("mcp_environment_bindings.id"), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), primary_key=True),
        sa.Column("endpoint", sa.String(500), nullable=False, unique=True),
        sa.Column("token_ref", sa.String(128), nullable=False),
    )


def downgrade():
    op.drop_table("mcp_private_upstreams")
