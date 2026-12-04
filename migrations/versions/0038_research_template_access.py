"""Grant project editing and environment activation for research templates."""

import sqlalchemy as sa
from alembic import op

revision = "0038_research_template_access"
down_revision = "0037_research_workbook_exports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "research_template_grants",
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), primary_key=True),
        sa.Column("project", sa.String(80), primary_key=True),
    )
    op.add_column("environment_grants", sa.Column("research_template_activate", sa.Boolean(),
                                                  nullable=False, server_default=sa.false()))
    op.add_column("research_template_revisions", sa.Column("published_by", sa.String(80), nullable=True))


def downgrade():
    op.drop_column("research_template_revisions", "published_by")
    op.drop_column("environment_grants", "research_template_activate")
    op.drop_table("research_template_grants")
