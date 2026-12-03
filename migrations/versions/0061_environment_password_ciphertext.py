"""Store environment passwords as encrypted database values."""

import sqlalchemy as sa
from alembic import op

revision = "0061_environment_password_ciphertext"
down_revision = "0060_remove_testbot_runners"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("environments", sa.Column("password_ciphertext", sa.String(2048), nullable=True))


def downgrade():
    op.drop_column("environments", "password_ciphertext")
