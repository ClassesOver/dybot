import os

from alembic import context
from sqlalchemy import create_engine, pool

from dybot import artifacts
from dybot.plugin_management.project_data import project_memory, research_answers, research_templates, research_workbooks
from dybot.plugin_management.tracing import remote_trace
from dybot.plugin_management.workspace import backup as workspace_backup, restore as workspace_restore
from dybot.tools import catalog
from dybot.plugin_management import deployments, drafts as plugin_drafts, releases
from dybot.wkfbot import drafts
from dybot.runtime.store import Base
from dybot.testbot import batches, cases, replica_records  # Register Testbot models.

url = os.environ["DYBOT_DATABASE_URL"]

if context.is_offline_mode():
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
