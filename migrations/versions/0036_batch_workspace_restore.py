"""Persist all base revisions used by a batch restore preview."""

import sqlalchemy as sa
from alembic import op

revision = "0036_batch_workspace_restore"
down_revision = "0035_runner_revocation"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workspace_restore_previews", sa.Column("batch_bases", sa.JSON()))


def downgrade():
    op.drop_column("workspace_restore_previews", "batch_bases")
