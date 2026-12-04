"""Allow updates to saved Testbot workflows while keeping batch snapshots."""

import sqlalchemy as sa
from alembic import op

revision = "0051_test_workflow_revision"
down_revision = "0050_test_github_push"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_workflows", sa.Column("revision", sa.Integer(), server_default="1", nullable=False))
    op.add_column("test_workflows", sa.Column("creation_digest", sa.String(64)))
    op.add_column("test_batches", sa.Column("workflow_revision", sa.Integer()))


def downgrade():
    op.drop_column("test_batches", "workflow_revision")
    op.drop_column("test_workflows", "creation_digest")
    op.drop_column("test_workflows", "revision")
