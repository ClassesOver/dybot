"""Remove remote Testbot runner registrations and leases."""

import sqlalchemy as sa
from alembic import op

revision = "0060_remove_testbot_runners"
down_revision = "0059_drop_repository_git_url"
branch_labels = None
depends_on = None


def downgrade():
    op.create_table(
        "test_check_runners",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("token_digest", sa.String(64), unique=True, nullable=False),
        sa.Column("executor", sa.String(32), server_default="odoo-readonly-check", nullable=False),
        sa.Column("last_seen_at", sa.Integer()),
        sa.Column("last_host", sa.String(120)),
        sa.Column("runner_version", sa.String(40)),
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


def upgrade():
    op.drop_table("test_check_runner_leases")
    op.drop_table("test_check_runners")
