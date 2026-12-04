"""Configure GitHub push triggers for saved Testbot workflows."""

import sqlalchemy as sa
from alembic import op

revision = "0050_test_github_push"
down_revision = "0049_test_check_runners"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_workflows", sa.Column("github_repository_id", sa.String(20)))
    op.add_column("test_workflows", sa.Column("github_ref", sa.String(240)))
    op.add_column("test_workflows", sa.Column("github_secret_ref", sa.String(128)))


def downgrade():
    op.drop_column("test_workflows", "github_secret_ref")
    op.drop_column("test_workflows", "github_ref")
    op.drop_column("test_workflows", "github_repository_id")
