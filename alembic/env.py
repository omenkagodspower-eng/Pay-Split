"""Alembic environment.

The database URL always comes from application settings, so the same command works
locally and on the deployed host without editing this file.

Migrations run under a session-level advisory lock on a dedicated direct connection,
so concurrent application starts cannot race. See ``app.db.migration_lock``.
"""

from __future__ import annotations

import logging
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context
from app.core.config import get_settings
from app.db import migration_lock
from app.db.target_guard import check_targets
from app.models import Base

logger = logging.getLogger(__name__)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# The migration connection, which is the direct endpoint: a transaction pooler cannot
# hold a session-level lock. Falls back to the application URL outside production.
# Before anything is migrated: a migration URL that points at the wrong database
# changes that database's schema. This runs here as well as in scripts/start.sh so a
# hand-run alembic command cannot bypass it.
check_targets(get_settings())

config.set_main_option("sqlalchemy.url", get_settings().migration_url)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        # Taken before Alembic opens its own transaction, and held until this block
        # ends: the lock is session-level, so Alembic's commits do not release it.
        migration_lock.acquire(connection)
        try:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                compare_type=True,
            )
            with context.begin_transaction():
                context.run_migrations()
        except BaseException:
            # Roll back and release without letting either replace the failure that
            # caused them; the original exception is re-raised unchanged.
            migration_lock.abort(connection)
            raise
        # A failure here is fatal by design: the run may not have been exclusive.
        migration_lock.release(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
