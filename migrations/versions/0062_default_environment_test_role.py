"""Allow default Testbot roles without a browser company binding."""

import sqlalchemy as sa
from alembic import op

revision = "0062_default_environment_test_role"
down_revision = "0061_environment_password_ciphertext"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("test_environment_roles") as batch_op:
        batch_op.alter_column("company_id", existing_type=sa.Integer(), nullable=True)


def downgrade():
    op.execute("UPDATE test_environment_roles SET company_id = 1 WHERE company_id IS NULL")
    with op.batch_alter_table("test_environment_roles") as batch_op:
        batch_op.alter_column("company_id", existing_type=sa.Integer(), nullable=False)
