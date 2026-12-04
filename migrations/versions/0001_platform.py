"""Store local identities, environment grants, and read-only check runs."""

import sqlalchemy as sa
from alembic import op

revision = "0001_platform"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "users",
        sa.Column("username", sa.String(80), primary_key=True),
        sa.Column("password_hash", sa.String(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "credentials",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("csrf_token", sa.String()),
    )
    op.create_table(
        "environments",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("database", sa.String(), nullable=False),
        sa.Column("login", sa.String(), nullable=False),
        sa.Column("password_ref", sa.String(), nullable=False),
    )
    op.create_table(
        "environment_grants",
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), primary_key=True),
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("username", sa.String(80), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.Integer()),
        sa.Column("lease_token", sa.String()),
        sa.Column("result", sa.JSON()),
        sa.UniqueConstraint("username", "request_id"),
    )
    op.create_index("ix_runs_environment_id", "runs", ["environment_id"])
    op.create_index("ix_runs_status", "runs", ["status"])


def downgrade():
    op.drop_table("runs")
    op.drop_table("environment_grants")
    op.drop_table("environments")
    op.drop_table("credentials")
    op.drop_table("users")
