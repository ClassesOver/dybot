"""Register workbooks against immutable research answer revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0037_research_workbook_exports"
down_revision = "0036_batch_workspace_restore"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "research_workbook_exports",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("scope_id", sa.String(80), nullable=False),
        sa.Column("answer_id", sa.String(80), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["scope_id", "answer_id", "revision"],
            ["research_answer_revisions.scope_id", "research_answer_revisions.answer_id", "research_answer_revisions.revision"],
        ),
    )


def downgrade():
    op.drop_table("research_workbook_exports")
