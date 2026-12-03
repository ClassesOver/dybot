"""Record the published base of plugin drafts."""

import sqlalchemy as sa
from alembic import op

revision = "0032_plugin_release_drafts"
down_revision = "0031_plugin_deployments"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_draft_release_bases",
        sa.Column("draft_id", sa.String(32), sa.ForeignKey("plugin_drafts.id"), primary_key=True),
        sa.Column("scope_id", sa.String(80), nullable=False),
        sa.Column("version", sa.String(80), nullable=False),
        sa.ForeignKeyConstraint(["scope_id", "version"], ["plugin_releases.scope_id", "plugin_releases.version"]),
    )


def downgrade():
    op.drop_table("plugin_draft_release_bases")
