"""Alembic environment for the Agentoria Control Plane.

Database URL resolution: ``-x db_url=...`` override, then the
``AGENTORIA_DB_URL`` environment variable, then ``sqlalchemy.url`` from
alembic.ini. No credentials are embedded in this file.

When the application migrates at startup it passes its own connection
via ``config.attributes["connection"]`` (already inside a
BEGIN IMMEDIATE transaction, which Alembic then treats as external and
leaves commit/rollback to the caller); that is also what makes
migrating an in-memory database possible at all.
"""

from __future__ import annotations

import os
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import create_engine, event, pool

from alembic import context

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.agent_runtime  # noqa: E402,F401  (registers agent tables on Base)
import app.execution  # noqa: E402,F401  (registers execution tables on Base)
from app.control_plane import Base  # noqa: E402

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# All tables (control + execution + agent runtime), so autogenerate /
# `alembic check` compare the whole schema, not only Batch 02's slice.
target_metadata = Base.metadata


def database_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    return (
        x_args.get("db_url")
        or os.environ.get("AGENTORIA_DB_URL")
        or config.get_main_option("sqlalchemy.url")
    )


def _configure(**kwargs) -> None:
    context.configure(
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
        compare_server_default=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    _configure(
        url=database_url(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    external = config.attributes.get("connection")
    if external is not None:
        _configure(connection=external)
        with context.begin_transaction():
            context.run_migrations()
        return
    connectable = create_engine(database_url(), poolclass=pool.NullPool)

    @event.listens_for(connectable, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        # SQLite's documented table-rebuild procedure (batch mode):
        # FK enforcement off + legacy rename semantics during the
        # migration transaction, verified by foreign_key_check in
        # 0005 before commit. Application connections keep FK ON.
        cur.execute("PRAGMA foreign_keys=OFF")
        cur.execute("PRAGMA legacy_alter_table=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA synchronous=FULL")
        cur.close()

    with connectable.connect() as connection:
        _configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
