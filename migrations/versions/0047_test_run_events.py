"""Persist ordered, sanitized Testbot run lifecycle events."""

import sqlalchemy as sa
from alembic import op

revision = "0047_test_run_events"
down_revision = "0046_approval_publications"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_run_events",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("run_id", sa.String(length=32), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("occurred_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=48), nullable=False),
        sa.Column("attempt_id", sa.String(length=32)),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "sequence", name="uq_test_run_events_run_sequence"),
    )
    op.create_index(
        "ix_test_run_events_run_time",
        "test_run_events",
        ["run_id", "occurred_at_ms"],
    )


def downgrade():
    op.drop_index("ix_test_run_events_run_time", table_name="test_run_events")
    op.drop_table("test_run_events")
