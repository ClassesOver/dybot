"""Store immutable Testbot case revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0010_test_cases"
down_revision = "0009_approval_publish_access"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("environment_grants", sa.Column(
        "test_case_edit", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.create_table(
        "test_case_revisions",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("case_id", sa.String(80), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("test_case_revisions")
    op.drop_column("environment_grants", "test_case_edit")
