"""Register the categorized MCP service catalog and environment bindings."""

import sqlalchemy as sa
from alembic import op

revision = "0002_mcp_catalog"
down_revision = "0001_platform"
branch_labels = None
depends_on = None


def upgrade():
    categories = op.create_table(
        "mcp_service_categories",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
    )
    services = op.create_table(
        "mcp_services",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("category_id", sa.String(80), sa.ForeignKey("mcp_service_categories.id"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
    )
    op.create_table(
        "mcp_environment_bindings",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("service_id", sa.String(80), sa.ForeignKey("mcp_services.id"), nullable=False),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("service_id", "environment_id"),
    )
    op.bulk_insert(categories, [
        {"id": "approvals", "name": "审批流", "position": 10},
        {"id": "testbot", "name": "业务测试", "position": 20},
        {"id": "plugins", "name": "插件与调研", "position": 30},
        {"id": "business-data", "name": "业务数据", "position": 40},
        {"id": "observability", "name": "跟踪与观测", "position": 50},
        {"id": "general", "name": "通用服务", "position": 60},
    ])
    op.bulk_insert(services, [{
        "id": "environment-check", "category_id": "general",
        "name": "Odoo 环境检查", "source": "builtin",
    }])


def downgrade():
    op.drop_table("mcp_environment_bindings")
    op.drop_table("mcp_services")
    op.drop_table("mcp_service_categories")
