"""Record redacted call metadata for private MCP bindings."""

import sqlalchemy as sa
from alembic import op

revision = "0039_mcp_call_logs"
down_revision = "0038_research_template_access"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_call_logs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("binding_id", sa.String(80), sa.ForeignKey("mcp_environment_bindings.id"), nullable=False),
        sa.Column("service_id", sa.String(80), sa.ForeignKey("mcp_services.id"), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("plugin_version", sa.String(80)),
        sa.Column("http_method", sa.String(8), nullable=False),
        sa.Column("rpc_method", sa.String(80)),
        sa.Column("tool_name", sa.String(80)),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at_ms", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_mcp_call_logs_binding_id", "mcp_call_logs", ["binding_id"])
    op.create_index("ix_mcp_call_logs_username", "mcp_call_logs", ["username"])
    op.create_index("ix_mcp_call_logs_created_at_ms", "mcp_call_logs", ["created_at_ms"])
    op.create_index("ix_mcp_call_logs_binding_created", "mcp_call_logs", ["binding_id", "created_at_ms"])


def downgrade():
    op.drop_index("ix_mcp_call_logs_binding_created", table_name="mcp_call_logs")
    op.drop_index("ix_mcp_call_logs_created_at_ms", table_name="mcp_call_logs")
    op.drop_index("ix_mcp_call_logs_username", table_name="mcp_call_logs")
    op.drop_index("ix_mcp_call_logs_binding_id", table_name="mcp_call_logs")
    op.drop_table("mcp_call_logs")
