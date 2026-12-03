"""Record the release checks for a frozen plugin candidate."""

import sqlalchemy as sa
from alembic import op

revision = "0034_plugin_release_checks"
down_revision = "0033_plugin_host_checks"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_release_checks",
        sa.Column("draft_id", sa.String(32), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("check", sa.String(32), primary_key=True),
        sa.Column("candidate_sha256", sa.String(64), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("junit", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"]),
    )


def downgrade():
    op.drop_table("plugin_release_checks")
