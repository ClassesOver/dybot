"""Add Testbot webhook delivery audit logs and live run log chunks."""

import sqlalchemy as sa
from alembic import op

revision = "0058_testbot_p1_p2_enhancements"
down_revision = "0057_mcp_token_environment"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_run_log_chunks",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("run_id", sa.String(length=32), nullable=False),
        sa.Column("attempt_id", sa.String(length=32), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("offset_bytes", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "attempt_id", "sequence", name="uq_test_run_log_chunks_attempt_seq"),
    )
    op.create_index("ix_test_run_log_chunks_run_seq", "test_run_log_chunks", ["run_id", "sequence"])

    op.create_table(
        "test_webhook_deliveries",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("workflow_id", sa.String(length=32), nullable=False),
        sa.Column("batch_id", sa.String(length=32), nullable=True),
        sa.Column("event", sa.String(length=32), nullable=False),
        sa.Column("webhook_kind", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("error", sa.String(length=240), nullable=True),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("delivered_at", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["batch_id"], ["test_batches.id"]),
        sa.ForeignKeyConstraint(["workflow_id"], ["test_workflows.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_test_webhook_deliveries_workflow_time",
        "test_webhook_deliveries",
        ["workflow_id", "created_at"],
    )


def downgrade():
    op.drop_index("ix_test_webhook_deliveries_workflow_time", table_name="test_webhook_deliveries")
    op.drop_table("test_webhook_deliveries")
    op.drop_index("ix_test_run_log_chunks_run_seq", table_name="test_run_log_chunks")
    op.drop_table("test_run_log_chunks")
