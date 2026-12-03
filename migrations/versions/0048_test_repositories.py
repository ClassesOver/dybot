"""Add Testbot repositories, saved workflows and immutable script content."""

import sqlalchemy as sa
from alembic import op

revision = "0048_test_repositories"
down_revision = "0047_test_run_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_repositories",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("environment_id", sa.String(80), sa.ForeignKey("environments.id"), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("git_url", sa.String(500)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("environment_id", "slug", name="uq_test_repository_slug"),
    )
    op.create_table(
        "test_repository_scripts",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("repository_id", sa.String(32), sa.ForeignKey("test_repositories.id"), nullable=False),
        sa.Column("path", sa.String(240), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("repository_id", "path", name="uq_test_repository_script_path"),
    )
    op.create_table(
        "test_workflows",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("username", sa.String(), sa.ForeignKey("users.username"), nullable=False),
        sa.Column("request_id", sa.String(120), nullable=False),
        sa.Column("repository_id", sa.String(32), sa.ForeignKey("test_repositories.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("targets", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.UniqueConstraint("username", "request_id", name="uq_test_workflow_request"),
    )
    op.create_index("ix_test_workflows_repository_id", "test_workflows", ["repository_id"])
    with op.batch_alter_table("test_batches") as batch:
        batch.add_column(sa.Column("workflow_id", sa.String(32), sa.ForeignKey("test_workflows.id", name="fk_test_batch_workflow")))
        batch.add_column(sa.Column("rerun_of", sa.String(32), sa.ForeignKey("test_batches.id", name="fk_test_batch_rerun")))
        batch.add_column(sa.Column("workflow_source", sa.JSON()))
        batch.create_index("ix_test_batches_workflow_id", ["workflow_id"])
    op.add_column("test_script_revisions", sa.Column("content", sa.String()))


def downgrade():
    op.drop_column("test_script_revisions", "content")
    with op.batch_alter_table("test_batches") as batch:
        batch.drop_index("ix_test_batches_workflow_id")
        batch.drop_constraint("fk_test_batch_workflow", type_="foreignkey")
        batch.drop_constraint("fk_test_batch_rerun", type_="foreignkey")
        batch.drop_column("workflow_source")
        batch.drop_column("rerun_of")
        batch.drop_column("workflow_id")
    op.drop_index("ix_test_workflows_repository_id", table_name="test_workflows")
    op.drop_table("test_workflows")
    op.drop_table("test_repository_scripts")
    op.drop_table("test_repositories")
