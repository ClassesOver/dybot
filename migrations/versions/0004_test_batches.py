"""Persist frozen Testbot script revisions and environment batches."""

import sqlalchemy as sa
from alembic import op

revision = "0004_test_batches"
down_revision = "0003_run_artifacts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_batches",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("username", "request_id"),
    )
    op.create_table(
        "test_script_revisions",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("revision", sa.String(80), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("cases", sa.JSON(), nullable=False),
    )
    op.create_table(
        "test_batch_runs",
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), primary_key=True),
        sa.Column("batch_id", sa.String(32), sa.ForeignKey("test_batches.id"), nullable=False),
        sa.Column("script_id", sa.String(80), nullable=False),
        sa.Column("revision", sa.String(80), nullable=False),
        sa.Column("completion_digest", sa.String(64)),
        sa.ForeignKeyConstraint(["script_id", "revision"], ["test_script_revisions.id", "test_script_revisions.revision"]),
    )
    op.create_index("ix_test_batch_runs_batch_id", "test_batch_runs", ["batch_id"])


def downgrade():
    op.drop_table("test_batch_runs")
    op.drop_table("test_script_revisions")
    op.drop_table("test_batches")
