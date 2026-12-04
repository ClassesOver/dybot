"""Allow an environment-scoped machine to run repository pytest jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0052_test_pytest_runners"
down_revision = "0051_test_workflow_revision"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_check_runners", sa.Column(
        "executor", sa.String(32), server_default="odoo-readonly-check", nullable=False,
    ))


def downgrade():
    op.execute("DELETE FROM test_check_runner_leases WHERE runner_id IN "
               "(SELECT id FROM test_check_runners WHERE executor = 'repository-pytest')")
    op.execute("DELETE FROM test_check_runners WHERE executor = 'repository-pytest'")
    op.drop_column("test_check_runners", "executor")
