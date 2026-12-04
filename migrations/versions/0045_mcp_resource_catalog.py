"""Retain discovered resource metadata for URI-level collection authorization."""

import sqlalchemy as sa
from alembic import op

revision = "0045_mcp_resource_catalog"
down_revision = "0044_mcp_resource_collection"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("mcp_private_upstreams", sa.Column("resource_catalog", sa.JSON()))
    op.add_column("plugin_release_endpoints", sa.Column("resource_catalog", sa.JSON()))


def downgrade():
    op.drop_column("plugin_release_endpoints", "resource_catalog")
    op.drop_column("mcp_private_upstreams", "resource_catalog")
