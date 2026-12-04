"""Freeze replica test manifests on script revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0019_replica_executor"
down_revision = "0018_replica_test_manifest"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_script_revisions", sa.Column("replica_manifest", sa.JSON()))


def downgrade():
    op.drop_column("test_script_revisions", "replica_manifest")
