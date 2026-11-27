"""Distinguish manually imported test revisions from built-in Runner revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0005_test_executors"
down_revision = "0004_test_batches"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_script_revisions", sa.Column(
        "executor", sa.String(), nullable=False, server_default="manual",
    ))


def downgrade():
    op.drop_column("test_script_revisions", "executor")
