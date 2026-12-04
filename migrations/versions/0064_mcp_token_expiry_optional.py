"""Allow environment MCP credentials to have no expiry."""

import sqlalchemy as sa
from alembic import op

revision = "0064_mcp_token_expiry_optional"
down_revision = "0063_role_password_ciphertext"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("credentials") as batch:
        batch.alter_column("expires_at", existing_type=sa.Integer(), nullable=True)


def downgrade():
    op.execute("UPDATE credentials SET expires_at = 0 WHERE expires_at IS NULL")
    with op.batch_alter_table("credentials") as batch:
        batch.alter_column("expires_at", existing_type=sa.Integer(), nullable=False)
