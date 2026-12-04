"""Freeze the planned test names for a replica installation."""

import sqlalchemy as sa
from alembic import op

revision = "0018_replica_test_manifest"
down_revision = "0017_test_replica_jobs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_replica_jobs", sa.Column("manifest", sa.JSON()))


def downgrade():
    op.drop_column("test_replica_jobs", "manifest")
