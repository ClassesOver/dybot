"""Allow one project per environment."""

import sqlalchemy as sa
from alembic import op

revision = "0067_one_project_per_environment"
down_revision = "0066_superpowers_http_mcp_traces"
branch_labels = None
depends_on = None

INDEX = "uq_plugin_data_scopes_environment_id"


def upgrade():
    scopes = sa.table("plugin_data_scopes", sa.column("id"), sa.column("environment_id"))
    duplicate_environments = (
        sa.select(scopes.c.environment_id)
        .group_by(scopes.c.environment_id)
        .having(sa.func.count() > 1)
    )
    conflicts = op.get_bind().execute(
        sa.select(scopes.c.environment_id, scopes.c.id)
        .where(scopes.c.environment_id.in_(duplicate_environments))
        .order_by(scopes.c.environment_id, scopes.c.id)
    ).all()
    if conflicts:
        detail = ", ".join(f"{environment_id}/{scope_id}" for environment_id, scope_id in conflicts)
        raise RuntimeError(f"以下环境绑定了多个项目，请明确每个项目的环境归属后重试：{detail}")
    op.create_index(INDEX, "plugin_data_scopes", ["environment_id"], unique=True)


def downgrade():
    op.drop_index(INDEX, table_name="plugin_data_scopes")
