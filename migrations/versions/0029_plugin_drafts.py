"""Store Git baselines and revisions of plugin drafts."""

import sqlalchemy as sa
from alembic import op

revision = "0029_plugin_drafts"
down_revision = "0028_trace_generations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_git_baselines",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("commit", sa.String(64), primary_key=True),
        sa.Column("files", sa.JSON(), nullable=False),
    )
    op.create_table(
        "plugin_drafts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("commit", sa.String(64), nullable=False),
        sa.Column("latest", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["scope_id", "commit"], ["plugin_git_baselines.scope_id", "plugin_git_baselines.commit"]),
    )
    op.create_table(
        "plugin_draft_revisions",
        sa.Column("draft_id", sa.String(32), sa.ForeignKey("plugin_drafts.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
    )


def downgrade():
    op.drop_table("plugin_draft_revisions")
    op.drop_table("plugin_drafts")
    op.drop_table("plugin_git_baselines")
