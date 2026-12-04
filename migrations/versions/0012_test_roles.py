"""Register browser roles and companies for Testbot environments."""

import sqlalchemy as sa
from alembic import op

revision = "0012_test_roles"
down_revision = "0011_test_script_scope"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_environment_roles",
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
        sa.Column("role", sa.String(120), primary_key=True),
        sa.Column("login", sa.String(254), nullable=False),
        sa.Column("password_ref", sa.String(128), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("test_environment_roles")
