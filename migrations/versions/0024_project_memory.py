"""Store scoped project memory files and their immutable revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0024_project_memory"
down_revision = "0023_research_answers"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "project_memory_files",
        sa.Column("scope_id", sa.String(80), sa.ForeignKey("plugin_data_scopes.id"), primary_key=True),
        sa.Column("filename", sa.String(120), primary_key=True),
        sa.Column("latest", sa.Integer(), nullable=False),
    )
    op.create_table(
        "project_memory_revisions",
        sa.Column("scope_id", sa.String(80), primary_key=True),
        sa.Column("filename", sa.String(120), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("parent_revision", sa.Integer()),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["scope_id", "filename"], ["project_memory_files.scope_id", "project_memory_files.filename"]),
        sa.UniqueConstraint("scope_id", "request_id"),
        sa.UniqueConstraint("scope_id", "sequence"),
    )


def downgrade():
    op.drop_table("project_memory_revisions")
    op.drop_table("project_memory_files")
