"""Pin the deployment endpoint for remote replica jobs."""

import sqlalchemy as sa
from alembic import op

revision = "0020_replica_remote"
down_revision = "0019_replica_executor"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_replica_jobs", sa.Column("remote_url", sa.String(500)))


def downgrade():
    op.drop_column("test_replica_jobs", "remote_url")
