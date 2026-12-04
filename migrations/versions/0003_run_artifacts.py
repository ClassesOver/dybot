"""Store immutable run artifacts and deduplicate their contents."""

import sqlalchemy as sa
from alembic import op

revision = "0003_run_artifacts"
down_revision = "0002_mcp_catalog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "artifact_blobs",
        sa.Column("sha256", sa.String(64), primary_key=True),
        sa.Column("content", sa.LargeBinary(), nullable=False),
    )
    op.create_table(
        "run_artifacts",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("sha256", sa.String(64), sa.ForeignKey("artifact_blobs.sha256"), nullable=False),
        sa.Column("name", sa.String(240), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.UniqueConstraint("run_id", "name"),
    )
    op.create_index("ix_run_artifacts_sha256", "run_artifacts", ["sha256"])


def downgrade():
    op.drop_table("run_artifacts")
    op.drop_table("artifact_blobs")
