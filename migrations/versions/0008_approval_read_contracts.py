"""Register Odoo approval models, fields and roles per environment."""

import sqlalchemy as sa
from alembic import op

revision = "0008_approval_read_contracts"
down_revision = "0007_approval_selections"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "approval_read_contracts",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("model_name", sa.String(80), primary_key=True),
        sa.Column("settings", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("approval_read_contracts")
