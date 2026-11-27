import os

from alembic import context
from sqlalchemy import create_engine, pool

from dybot import artifacts, catalog  # Register models from each area.
from dybot.store import Base
from dybot.testbot import batches  # Register Testbot models.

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
