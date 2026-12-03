"""Bind MCP credentials to a specific environment."""

import sqlalchemy as sa
from alembic import op

revision = "0057_mcp_token_environment"
down_revision = "0056_environment_management"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("credentials") as batch:
        batch.add_column(sa.Column("environment_id", sa.String(80), nullable=True))
        batch.create_foreign_key("fk_credentials_environment_id", "environments", ["environment_id"], ["id"])


def downgrade():
    credentials = sa.table("credentials", sa.column("environment_id", sa.String(80)))
    op.execute(credentials.delete().where(credentials.c.environment_id.is_not(None)))
    with op.batch_alter_table("credentials") as batch:
        batch.drop_constraint("fk_credentials_environment_id", type_="foreignkey")
        batch.drop_column("environment_id")
