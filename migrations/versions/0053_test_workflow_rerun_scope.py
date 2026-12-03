"""Record the job selection applied to a Testbot workflow rerun."""

import sqlalchemy as sa
from alembic import op

revision = "0053_test_workflow_rerun_scope"
down_revision = "0052_test_pytest_runners"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_batches", sa.Column("rerun_scope", sa.String(16)))


def downgrade():
    op.drop_column("test_batches", "rerun_scope")
