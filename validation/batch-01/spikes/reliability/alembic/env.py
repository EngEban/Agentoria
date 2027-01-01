import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from alembic import context
from models import Base
from sqlalchemy import engine_from_config, pool

config = context.config


def run_migrations_online():
    cfg = config.get_section(config.config_ini_section)
    cfg["sqlalchemy.url"] = os.environ.get("VALIDATION_DB_URL", cfg["sqlalchemy.url"])
    connectable = engine_from_config(cfg, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as conn:
        context.configure(connection=conn, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()


run_migrations_online()
