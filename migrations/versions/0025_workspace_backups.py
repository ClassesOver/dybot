"""Persist workspace backup events and assigned Runner progress."""

import sqlalchemy as sa
from alembic import op

revision = "0025_workspace_backups"
down_revision = "0024_project_memory"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "workspace_backup_events",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("manifest", sa.JSON(), nullable=False),
    )
    op.create_table(
        "workspace_backup_runners",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("runner_id", sa.String(80), nullable=False),
        sa.Column("token_digest", sa.String(64), unique=True, nullable=False),
        sa.Column("acknowledged", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("workspace_backup_runners")
    op.drop_table("workspace_backup_events")
