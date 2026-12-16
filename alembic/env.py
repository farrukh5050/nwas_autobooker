from alembic import context

from database.postgres import Base, engine
import database.pg_models  # noqa: F401  (registers models)

if context.is_offline_mode():
    raise RuntimeError("Offline migrations are not supported.")

with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()