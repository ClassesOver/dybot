"""Store unified HTTP MCP call traces."""

import sqlalchemy as sa
from alembic import op


revision = "0066_superpowers_http_mcp_traces"
down_revision = "0065_test_run_odoo_user_snapshot"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_trace_events",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True),
        sa.Column("username", sa.String(length=80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("environment_id", sa.String(length=80), sa.ForeignKey("environments.id"), nullable=True),
        sa.Column("scope_id", sa.String(length=80), sa.ForeignKey("plugin_data_scopes.id"), nullable=True),
        sa.Column("trace_id", sa.String(length=128), nullable=True),
        sa.Column("event", sa.JSON(), nullable=False),
        sa.Column("created_at_ms", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_mcp_trace_events_username", "mcp_trace_events", ["username"])
    op.create_index("ix_mcp_trace_events_trace_id", "mcp_trace_events", ["trace_id"])
    op.create_index("ix_mcp_trace_events_created_at_ms", "mcp_trace_events", ["created_at_ms"])
    op.create_index("ix_mcp_trace_owner_trace", "mcp_trace_events", ["username", "trace_id", "created_at_ms"])
    op.create_index("ix_mcp_trace_scope_created", "mcp_trace_events", ["scope_id", "created_at_ms"])


def downgrade():
    op.drop_index("ix_mcp_trace_scope_created", table_name="mcp_trace_events")
    op.drop_index("ix_mcp_trace_owner_trace", table_name="mcp_trace_events")
    op.drop_index("ix_mcp_trace_events_created_at_ms", table_name="mcp_trace_events")
    op.drop_index("ix_mcp_trace_events_trace_id", table_name="mcp_trace_events")
    op.drop_index("ix_mcp_trace_events_username", table_name="mcp_trace_events")
    op.drop_table("mcp_trace_events")
