"""The advisory lock that serialises Alembic runs.

Two instances booting at once both run ``alembic upgrade head``. Nothing in the
migration itself stops them from racing, and a race on the revision table is how a
database ends up half-migrated with a version stamp that lies.

The lock is **session-level**, not transaction-level. Alembic runs every revision
inside one transaction, and a transaction-level lock would be released at the commit
that ends it, which is the exact moment the lock must still be held. A session-level
lock is released only by an explicit unlock, by the session ending, or by the backend
being terminated, so it survives Alembic's own commits.

It must be taken on a **direct** connection. A transaction-mode pooler can hand the
next statement a different server connection, in which case the lock is neither held
nor released where this module believes it is.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy.engine import Connection

logger = logging.getLogger(__name__)

# Distinct from the webhook advisory-lock namespace (0x5053) so a migration can never
# be blocked by, or block, a webhook delivery.
MIGRATION_LOCK_NAMESPACE = 0x4D47  # "MG"
MIGRATION_LOCK_KEY = 1

# How long a booting instance waits for another instance's migration to finish. The
# wait is bounded so a stuck migration fails the boot instead of hanging it forever;
# the lock is not acquired without it.
MIGRATION_LOCK_TIMEOUT_MS = 120_000

_PARAMS = {"namespace": MIGRATION_LOCK_NAMESPACE, "key": MIGRATION_LOCK_KEY}


def acquire(connection: Connection) -> None:
    """Wait for the migration lock, or fail after the bound.

    Blocking rather than trying: a second instance should queue behind the first and
    then find the migrations already applied, not fail to boot. The statement timeout
    is what keeps that queue from being unbounded.
    """
    connection.execute(sa.text(f"SET statement_timeout = '{int(MIGRATION_LOCK_TIMEOUT_MS)}ms'"))
    try:
        connection.execute(sa.text("SELECT pg_advisory_lock(:namespace, :key)"), _PARAMS)
    except Exception:
        # The timeout cancelled the statement and left the transaction aborted; a
        # connection in that state cannot be used, and this run must not migrate.
        connection.rollback()
        raise
    connection.execute(sa.text("RESET statement_timeout"))
    # Close the implicit transaction the statements above opened. The lock is
    # session-level, so it is still held; committing simply means Alembic starts from
    # a clean connection rather than nesting inside this one.
    connection.commit()


def release(connection: Connection) -> None:
    """Release the lock and verify that this session actually held it.

    A false result means the lock was not held by this session, which means the
    connection was replaced at some point and the serialisation this run depended on
    was never in force. That is a failure, not a warning: the caller must not treat
    the migration as safely applied.
    """
    released = connection.execute(
        sa.text("SELECT pg_advisory_unlock(:namespace, :key)"), _PARAMS
    ).scalar()
    connection.commit()
    if not released:
        raise RuntimeError(
            "the migration advisory lock was not held at release, so this run cannot "
            "be trusted to have been the only one migrating"
        )


def abort(connection: Connection) -> None:
    """Clean up after a failed migration without replacing its exception.

    This runs inside an ``except`` block, so it must never raise. A rollback can fail
    when the connection is already gone, and the unlock can fail for the same reason;
    either would otherwise become the exception the operator sees, hiding the
    migration error that actually stopped the run.

    Both steps are attempted regardless of the other. The lock is released even when
    the rollback failed, because a lock left behind blocks every later boot until the
    session ends. Each failure is logged with its traceback, and the caller re-raises
    the original exception unchanged.
    """
    try:
        connection.rollback()
    except Exception:  # noqa: BLE001 - must not mask the migration failure
        logger.exception("could not roll back after a failed migration")
    try:
        release(connection)
    except Exception:  # noqa: BLE001 - must not mask the migration failure
        logger.exception("could not release the migration advisory lock")
