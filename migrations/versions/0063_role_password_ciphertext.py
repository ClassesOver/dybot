"""Add encrypted password storage to Testbot environment roles."""

import sqlalchemy as sa
from alembic import op

revision = "0063_role_password_ciphertext"
down_revision = "0062_default_environment_test_role"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("test_environment_roles", sa.Column("password_ciphertext", sa.String(2048), nullable=True))


def downgrade():
    op.drop_column("test_environment_roles", "password_ciphertext")
