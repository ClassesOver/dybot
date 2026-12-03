"""Store project scopes, private attachments, and research answer revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0023_research_answers"
down_revision = "0022_research_templates"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "plugin_data_scopes",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("project", sa.String(80), nullable=False),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
    )
    op.create_table(
        "plugin_scope_members",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), primary_key=True),
        sa.Column("can_write", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "plugin_scope_artifacts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), nullable=False),
        sa.Column("name", sa.String(240), nullable=False),
        sa.Column("sha256", sa.String(64), sa.ForeignKey("artifact_blobs.sha256"), nullable=False),
    )
    op.create_table(
        "research_answer_revisions",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("answer_id", sa.String(80), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("template_id", sa.String(80), nullable=False),
        sa.Column("template_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("items", sa.JSON(), nullable=False),
        sa.UniqueConstraint("scope_id", "request_id"),
        sa.ForeignKeyConstraint(["template_id", "template_revision"],
                                ["research_template_revisions.template_id", "research_template_revisions.revision"]),
    )


def downgrade():
    op.drop_table("research_answer_revisions")
    op.drop_table("plugin_scope_artifacts")
    op.drop_table("plugin_scope_members")
    op.drop_table("plugin_data_scopes")
