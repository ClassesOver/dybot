"""Add an independent permission for approval publication."""

import sqlalchemy as sa
from alembic import op

revision = "0009_approval_publish_access"
down_revision = "0008_approval_read_contracts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("environment_grants", sa.Column(
        "approval_publish", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade():
    op.drop_column("environment_grants", "approval_publish")
