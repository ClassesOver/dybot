"""Retain execution identity after a Testbot write slot is released."""

import sqlalchemy as sa
from alembic import op

revision = "0015_test_write_attempts"
down_revision = "0014_test_write_heartbeat"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_write_attempts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("test_batch_runs.run_id"), nullable=False),
        sa.Column("token_digest", sa.String(64), nullable=False, unique=True),
    )


def downgrade():
    op.drop_table("test_write_attempts")
