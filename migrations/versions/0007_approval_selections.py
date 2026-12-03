"""Persist approval selections against an immutable draft revision."""

import sqlalchemy as sa
from alembic import op

revision = "0007_approval_selections"
down_revision = "0006_approval_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "approval_selections",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("workflow_id", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("node_ids", sa.JSON(), nullable=False),
        sa.Column("edge_ids", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow_id", "revision"], ["approval_revisions.workflow_id", "approval_revisions.revision"],
        ),
    )


def downgrade():
    op.drop_table("approval_selections")
