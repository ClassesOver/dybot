"""Add Runner heartbeats, staged workflow policies, webhook notifications and replica agent bindings."""

import sqlalchemy as sa
from alembic import op

revision = "0055_testbot_ci_hardening"
down_revision = "0054_testbot_native_ci"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("test_check_runners") as batch:
        batch.add_column(sa.Column("last_seen_at", sa.Integer()))
        batch.add_column(sa.Column("last_host", sa.String(120)))
        batch.add_column(sa.Column("runner_version", sa.String(40)))

    with op.batch_alter_table("test_workflows") as batch:
        batch.add_column(sa.Column("fail_fast", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("timeout_seconds", sa.Integer()))
        batch.add_column(sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("webhook_url", sa.String(500)))
        batch.add_column(sa.Column("webhook_kind", sa.String(24)))
        batch.add_column(sa.Column("webhook_secret_ref", sa.String(128)))

    with op.batch_alter_table("test_batches") as batch:
        batch.add_column(sa.Column("fail_fast", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("timeout_seconds", sa.Integer()))
        batch.add_column(sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("notified_conclusion", sa.String(24)))

    with op.batch_alter_table("test_batch_runs") as batch:
        batch.add_column(sa.Column("stage", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"))

    op.create_table(
        "test_environment_replica_agents",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("endpoint", sa.String(500), nullable=False),
        sa.Column("token_ref", sa.String(128), nullable=False),
        sa.Column("default_release", sa.String(120), nullable=False),
    )


def downgrade():
    op.drop_table("test_environment_replica_agents")

    with op.batch_alter_table("test_batch_runs") as batch:
        batch.drop_column("retry_count")
        batch.drop_column("stage")

    with op.batch_alter_table("test_batches") as batch:
        batch.drop_column("notified_conclusion")
        batch.drop_column("max_retries")
        batch.drop_column("timeout_seconds")
        batch.drop_column("fail_fast")

    with op.batch_alter_table("test_workflows") as batch:
        batch.drop_column("webhook_secret_ref")
        batch.drop_column("webhook_kind")
        batch.drop_column("webhook_url")
        batch.drop_column("max_retries")
        batch.drop_column("timeout_seconds")
        batch.drop_column("fail_fast")

    with op.batch_alter_table("test_check_runners") as batch:
        batch.drop_column("runner_version")
        batch.drop_column("last_host")
        batch.drop_column("last_seen_at")
