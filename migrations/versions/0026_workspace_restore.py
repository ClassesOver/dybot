"""Record restore permissions, provenance, and preview receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0026_workspace_restore"
down_revision = "0025_workspace_backups"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("plugin_scope_members", sa.Column("can_restore", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("research_answer_revisions", sa.Column("restored_from", sa.Integer()))
    op.add_column("project_memory_revisions", sa.Column("restored_from", sa.Integer()))
    op.create_table(
        "workspace_restore_previews",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("base_revision", sa.Integer(), nullable=False),
        sa.Column("result", sa.JSON()),
    )


def downgrade():
    op.drop_table("workspace_restore_previews")
    op.drop_column("project_memory_revisions", "restored_from")
    op.drop_column("research_answer_revisions", "restored_from")
    op.drop_column("plugin_scope_members", "can_restore")
