"""Track published Odoo approval workflow snapshots in the center database."""

import sqlalchemy as sa
from alembic import op

revision = "0046_approval_publications"
down_revision = "0045_mcp_resource_catalog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "approval_publications",
        sa.Column("workflow_id", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("environment_id", sa.String(length=80), nullable=False),
        sa.Column("model_name", sa.String(length=80), nullable=False),
        sa.Column("snapshot_id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(length=80), nullable=False),
        sa.Column("request_id", sa.String(length=120), nullable=False),
        sa.Column("staging", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["workflow_id"], ["approval_workflows.id"]),
        sa.ForeignKeyConstraint(["environment_id"], ["environments.id"]),
        sa.ForeignKeyConstraint(["actor"], ["users.username"]),
        sa.PrimaryKeyConstraint("workflow_id", "revision"),
        sa.UniqueConstraint("environment_id", "snapshot_id", name="uq_approval_publication_snapshot"),
    )
    op.create_index(
        op.f("ix_approval_publications_environment_id"),
        "approval_publications",
        ["environment_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_approval_publications_model_name"),
        "approval_publications",
        ["model_name"],
        unique=False,
    )


def downgrade():
    op.drop_index(op.f("ix_approval_publications_model_name"), table_name="approval_publications")
    op.drop_index(op.f("ix_approval_publications_environment_id"), table_name="approval_publications")
    op.drop_table("approval_publications")
