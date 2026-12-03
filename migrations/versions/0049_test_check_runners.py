"""Register environment-scoped machines for Testbot Odoo checks."""

import sqlalchemy as sa
from alembic import op

revision = "0049_test_check_runners"
down_revision = "0048_test_repositories"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_check_runners",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("token_digest", sa.String(64), unique=True, nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_test_check_runners_environment_id", "test_check_runners", ["environment_id"])
    op.create_table(
        "test_check_runner_leases",
        sa.Column("run_id", sa.String(32), sa.ForeignKey("test_batch_runs.run_id"), primary_key=True),
        sa.Column("runner_id", sa.String(80), sa.ForeignKey("test_check_runners.id"), nullable=False),
        sa.Column("attempt_id", sa.String(32), nullable=False),
        sa.Column("response_digest", sa.String(64)),
    )
    op.create_index("ix_test_check_runner_leases_runner_id", "test_check_runner_leases", ["runner_id"])


def downgrade():
    op.drop_table("test_check_runner_leases")
    op.drop_table("test_check_runners")
