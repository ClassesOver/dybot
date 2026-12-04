"""Persist remote Trace source generations and committed byte intervals."""

import sqlalchemy as sa
from alembic import op

revision = "0027_remote_trace"
down_revision = "0026_workspace_restore"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "trace_sources",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("workspace", sa.String(80), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("revision", sa.String(80), nullable=False),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id")),
        sa.Column("token_digest", sa.String(64), nullable=False),
        sa.Column("cursor", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "trace_lines",
        sa.Column("source_id", sa.String(80), sa.ForeignKey("trace_sources.id"), primary_key=True),
        sa.Column("offset", sa.BigInteger(), primary_key=True),
        sa.Column("end", sa.BigInteger(), nullable=False),
        sa.Column("metadata_json", sa.JSON()),
        sa.Column("trace_id", sa.String(80)),
    )
    op.create_index("ix_trace_lines_trace_id", "trace_lines", ["trace_id"])


def downgrade():
    op.drop_table("trace_lines")
    op.drop_table("trace_sources")
