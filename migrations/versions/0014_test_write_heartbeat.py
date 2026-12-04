"""Detect expired Testbot write claims while retaining the database slot."""

import sqlalchemy as sa
from alembic import op

revision = "0014_test_write_heartbeat"
down_revision = "0013_test_write_slots"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_write_slots", sa.Column(
        "expires_at", sa.Integer(), nullable=False, server_default="0",
    ))
    op.create_index("ix_test_write_slots_expires_at", "test_write_slots", ["expires_at"])


def downgrade():
    op.drop_index("ix_test_write_slots_expires_at", table_name="test_write_slots")
    with op.batch_alter_table("test_write_slots") as batch:
        batch.drop_column("expires_at")
