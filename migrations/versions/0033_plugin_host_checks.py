"""Record plugin host checks for an environment selection."""

import sqlalchemy as sa
from alembic import op

revision = "0033_plugin_host_checks"
down_revision = "0032_plugin_release_drafts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_host_checks",
        sa.Column("binding_id", sa.String(80), primary_key=True),
        sa.Column("username", sa.String(80), primary_key=True),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("binding_revision", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["binding_id", "username"],
                                ["mcp_private_upstreams.binding_id", "mcp_private_upstreams.username"]),
    )


def downgrade():
    op.drop_table("plugin_host_checks")
