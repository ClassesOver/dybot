"""Persist physical database identities and exclusive Testbot write claims."""

import sqlalchemy as sa
from alembic import op

revision = "0013_test_write_slots"
down_revision = "0012_test_roles"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_environment_databases",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("physical_database", sa.String(120), nullable=False),
    )
    op.create_table(
        "test_write_slots",
        sa.Column("physical_database", sa.String(120), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("test_batch_runs.run_id"), nullable=False, unique=True),
        sa.Column("reference", sa.String(200), nullable=False),
        sa.Column("token", sa.String(64), nullable=False),
    )


def downgrade():
    op.drop_table("test_write_slots")
    op.drop_table("test_environment_databases")
