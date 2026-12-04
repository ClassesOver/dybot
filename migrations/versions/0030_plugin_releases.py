"""Persist candidate test reports and immutable plugin releases."""

import sqlalchemy as sa
from alembic import op

revision = "0030_plugin_releases"
down_revision = "0029_plugin_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_test_reports",
        sa.Column("draft_id", sa.String(32), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("candidate_sha256", sa.String(64), nullable=False),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("junit", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_draft_revisions.draft_id", "plugin_draft_revisions.revision"]),
    )
    op.create_table(
        "plugin_releases",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("version", sa.String(80), primary_key=True),
        sa.Column("draft_id", sa.String(32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["draft_id", "revision"], ["plugin_test_reports.draft_id", "plugin_test_reports.revision"]),
    )


def downgrade():
    op.drop_table("plugin_releases")
    op.drop_table("plugin_test_reports")
