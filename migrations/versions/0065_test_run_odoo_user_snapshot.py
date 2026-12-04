"""Snapshot an optional Odoo user selection on each Testbot run."""

import sqlalchemy as sa
from alembic import op


revision = "0065_test_run_odoo_user_snapshot"
down_revision = "0064_mcp_token_expiry_optional"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_batch_runs", sa.Column("odoo_user_uid", sa.Integer(), nullable=True))
    op.add_column("test_batch_runs", sa.Column("odoo_user_login", sa.String(length=254), nullable=True))


def downgrade():
    op.drop_column("test_batch_runs", "odoo_user_login")
    op.drop_column("test_batch_runs", "odoo_user_uid")
