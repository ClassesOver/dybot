"""Revoke remote Runner access without removing its history."""

import sqlalchemy as sa
from alembic import op

revision = "0035_runner_revocation"
down_revision = "0034_plugin_release_checks"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("workspace_backup_runners", "trace_sources"):
        op.add_column(table, sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False))


def downgrade():
    for table in ("trace_sources", "workspace_backup_runners"):
        op.drop_column(table, "enabled")
