"""Add environment lifecycle state and environment administrators."""

import sqlalchemy as sa
from alembic import op

revision = "0056_environment_management"
down_revision = "0055_testbot_ci_hardening"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("environments", sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("users", sa.Column("environment_admin", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("users", "environment_admin")
    op.drop_column("environments", "active")
