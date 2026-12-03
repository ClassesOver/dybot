"""Replace GitHub-specific push columns with Testbot native CI scheduling and trigger tokens."""

import sqlalchemy as sa
from alembic import op

revision = "0054_testbot_native_ci"
down_revision = "0053_test_workflow_rerun_scope"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("test_workflows") as batch:
        batch.drop_column("github_secret_ref")
        batch.drop_column("github_ref")
        batch.drop_column("github_repository_id")
        batch.add_column(sa.Column("schedule_interval_seconds", sa.Integer()))
        batch.add_column(sa.Column("next_run_at", sa.Integer()))
        batch.add_column(sa.Column("last_scheduled_at", sa.Integer()))
        batch.add_column(sa.Column("trigger_token_digest", sa.String(64)))
        batch.create_index("ix_test_workflows_next_run_at", ["next_run_at"])


def downgrade():
    with op.batch_alter_table("test_workflows") as batch:
        batch.drop_index("ix_test_workflows_next_run_at")
        batch.drop_column("trigger_token_digest")
        batch.drop_column("last_scheduled_at")
        batch.drop_column("next_run_at")
        batch.drop_column("schedule_interval_seconds")
        batch.add_column(sa.Column("github_repository_id", sa.String(20)))
        batch.add_column(sa.Column("github_ref", sa.String(240)))
        batch.add_column(sa.Column("github_secret_ref", sa.String(128)))
