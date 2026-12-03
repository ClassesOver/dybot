"""Store environment-scoped approval drafts and immutable revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0006_approval_drafts"
down_revision = "0005_test_executors"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("environment_grants", sa.Column("approval_access", sa.String(8)))
    op.create_table(
        "approval_workflows",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("model_name", sa.String(80), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False),
    )
    op.create_index("ix_approval_workflows_environment_id", "approval_workflows", ["environment_id"])
    op.create_table(
        "approval_revisions",
        sa.Column("workflow_id", sa.String(32), sa.ForeignKey("approval_workflows.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("graph", sa.JSON(), nullable=False),
        sa.UniqueConstraint("username", "request_id", name="uq_approval_revision_request"),
    )


def downgrade():
    op.drop_table("approval_revisions")
    op.drop_table("approval_workflows")
    op.drop_column("environment_grants", "approval_access")
