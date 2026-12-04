"""Scope scripts bound to imported cases to their source environment."""

import sqlalchemy as sa
from alembic import op

revision = "0011_test_script_scope"
down_revision = "0010_test_cases"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("test_script_revisions") as batch:
        batch.add_column(sa.Column("environment_id", sa.String(80)))
        batch.create_foreign_key("fk_test_script_environment", "environments", ["environment_id"], ["id"])


def downgrade():
    with op.batch_alter_table("test_script_revisions") as batch:
        batch.drop_constraint("fk_test_script_environment", type_="foreignkey")
        batch.drop_column("environment_id")
