"""Track managed Trace generations and unavailable source files."""

import sqlalchemy as sa
from alembic import op

revision = "0028_trace_generations"
down_revision = "0027_remote_trace"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("trace_sources") as batch:
        batch.add_column(sa.Column("parent_id", sa.String(80)))
        batch.create_foreign_key("fk_trace_sources_parent", "trace_sources", ["parent_id"], ["id"])
        batch.add_column(sa.Column("unavailable", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade():
    with op.batch_alter_table("trace_sources") as batch:
        batch.drop_column("unavailable")
        batch.drop_constraint("fk_trace_sources_parent", type_="foreignkey")
        batch.drop_column("parent_id")
