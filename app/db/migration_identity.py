"""Proof that the migration connection and the application connection agree.

A direct URL and a pooled URL can look like the same database and reach different
ones. Running migrations against one database and serving from another is a failure
that stays invisible until something is missing at runtime.

The marker is a single row written by the schema migration. Reading the same token
through both connections proves they reach the same storage; it cannot prove which
branch was intended, only that the two agree.

Neither the URL nor the driver's message is ever logged: both can carry credentials.
"""

from __future__ import annotations

import logging
import uuid

import sqlalchemy as sa
from sqlalchemy import pool

from app.db.urls import to_psycopg3

logger = logging.getLogger(__name__)

# Short and bounded: a boot that cannot read one row in a few seconds has a problem
# that waiting will not fix, and the boot must fail rather than hang.
CONNECT_TIMEOUT_S = 5
STATEMENT_TIMEOUT_MS = 4_000

_SELECT = "SELECT token FROM migration_identity WHERE id = 1"


def read_token(url: str, *, label: str) -> uuid.UUID:
    """Read the identity token through one URL, on a connection of its own.

    ``NullPool`` so the check never borrows from, or returns to, the application's
    pool: the migration side and the serving side must stay separate.
    """
    engine = sa.create_engine(
        to_psycopg3(url),
        poolclass=pool.NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_S},
    )
    try:
        with engine.connect() as connection:
            connection.execute(
                sa.text(f"SET LOCAL statement_timeout = '{int(STATEMENT_TIMEOUT_MS)}ms'")
            )
            token = connection.execute(sa.text(_SELECT)).scalar()
    except Exception as exc:  # noqa: BLE001 - re-raised without the URL
        # The driver's message can contain the host and user, so only the type is
        # reported; the cause is suppressed so it cannot surface in the traceback.
        raise RuntimeError(
            f"could not read the database identity through the {label} connection "
            f"({type(exc).__name__})"
        ) from None
    finally:
        engine.dispose()
    if token is None:
        raise RuntimeError(
            f"the {label} connection reached a database with no identity marker"
        )
    return token


def verify(migration_url: str, application_url: str) -> uuid.UUID:
    """Fail unless both connections read the same, non-null token."""
    direct = read_token(migration_url, label="migration")
    application = read_token(application_url, label="application")
    if direct != application:
        raise RuntimeError(
            "the migration connection and the application connection reach different "
            "databases: their identity markers do not match"
        )
    return direct


def main() -> None:
    """Entry point for the boot sequence, after migrations and before the server."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from app.core.config import get_settings

    settings = get_settings()
    token = verify(settings.migration_url, settings.database_url)
    logger.info("migration and application connections share identity %s", token)


if __name__ == "__main__":
    main()
