"""Persist Testbot replica operation IDs and receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0017_test_replica_jobs"
down_revision = "0016_test_attempt_started"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_replica_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("test_batch_runs.run_id"), nullable=False),
        sa.Column("operation", sa.String(12), nullable=False),
        sa.Column("release", sa.String(120), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("receipt", sa.JSON()),
        sa.UniqueConstraint("run_id", "operation"),
    )


def downgrade():
    op.drop_table("test_replica_jobs")
