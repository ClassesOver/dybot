"""移除测试仓库的 Git 地址。"""

import sqlalchemy as sa
from alembic import op

revision = "0059_drop_repository_git_url"
down_revision = "0058_testbot_p1_p2_enhancements"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_column("test_repositories", "git_url")


def downgrade():
    op.add_column("test_repositories", sa.Column("git_url", sa.String(500), nullable=True))
