"""Record when a write attempt begins executing its package."""

import sqlalchemy as sa
from alembic import op

revision = "0016_test_attempt_started"
down_revision = "0015_test_write_attempts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_write_attempts", sa.Column(
        "started", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade():
    op.drop_column("test_write_attempts", "started")
