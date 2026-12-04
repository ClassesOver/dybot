"""Pin the MCP binding revision for queued connection checks."""

import sqlalchemy as sa
from alembic import op

revision = "0040_check_binding_revision"
down_revision = "0039_mcp_call_logs"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("runs") as batch:
        batch.add_column(sa.Column("binding_id", sa.String(80)))
        batch.add_column(sa.Column("binding_revision", sa.Integer()))
        batch.create_foreign_key("fk_runs_binding_id", "mcp_environment_bindings", ["binding_id"], ["id"])


def downgrade():
    with op.batch_alter_table("runs") as batch:
        batch.drop_constraint("fk_runs_binding_id", type_="foreignkey")
        batch.drop_column("binding_revision")
        batch.drop_column("binding_id")
