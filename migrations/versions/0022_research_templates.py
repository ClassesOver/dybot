"""Store published research templates and environment selections."""

import sqlalchemy as sa
from alembic import op

revision = "0022_research_templates"
down_revision = "0021_mcp_private_upstreams"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "research_templates",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("project", sa.String(80), nullable=False),
        sa.Column("module", sa.String(80), nullable=False),
        sa.Column("latest", sa.Integer(), nullable=False),
        sa.UniqueConstraint("project", "module"),
    )
    op.create_table(
        "research_template_revisions",
        sa.Column("template_id", sa.String(80), sa.ForeignKey("research_templates.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("definition", sa.JSON(), nullable=False),
        sa.Column("generator", sa.String(80), nullable=False),
    )
    op.create_table(
        "research_template_artifacts",
        sa.Column("template_id", sa.String(80), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(4), primary_key=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["template_id", "revision"],
                                ["research_template_revisions.template_id", "research_template_revisions.revision"]),
    )
    op.create_table(
        "research_template_selections",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("template_id", sa.String(80), primary_key=True),
        sa.Column("sequence", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["template_id", "revision"],
                                ["research_template_revisions.template_id", "research_template_revisions.revision"]),
    )


def downgrade():
    op.drop_table("research_template_selections")
    op.drop_table("research_template_artifacts")
    op.drop_table("research_template_revisions")
    op.drop_table("research_templates")
