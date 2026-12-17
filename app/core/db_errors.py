"""Telling a database failure that may pass from one that will not.

A webhook that loses a deadlock has done nothing wrong: the same work will very
likely succeed on the next delivery. A webhook that cannot find the collection
account it refers to will fail identically forever. Only the first is worth asking
the provider to send again, so the two have to be told apart from the error itself,
not from a guess about which handler raised it.

The classification is by SQLSTATE, which is the database's own statement of what
went wrong, with connection-level failures handled separately because they carry
no SQLSTATE at all: the request never reached a server that could decide anything.
"""

from __future__ import annotations

# States where the same statement can succeed if it is simply run again.
_TRANSIENT_STATES = {
    "40001",  # serialization_failure: a concurrent transaction won the race
    "40P01",  # deadlock_detected: PostgreSQL picked this transaction to abort
    "40003",  # statement_completion_unknown: the outcome of the statement is unknown
    "55P03",  # lock_not_available: a lock_timeout or NOWAIT refused the wait
    "57014",  # query_canceled: a statement_timeout ended the statement
}

# Whole classes: 08 connection exception, 53 insufficient resources (connections,
# memory, disk), 57 operator intervention (shutdown, crash recovery, not accepting).
_TRANSIENT_CLASSES = {"08", "53", "57"}

# Driver and SQLAlchemy error classes that mean "the connection failed" when no
# SQLSTATE came back with them.
_CONNECTION_ERROR_NAMES = {"OperationalError", "InterfaceError"}


def sqlstate_of(exc: BaseException) -> str | None:
    """The PostgreSQL SQLSTATE behind a driver or SQLAlchemy exception, if any."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        state = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        if state:
            return str(state)
        current = getattr(current, "orig", None) or current.__cause__
    return None


def is_transient_database_error(exc: BaseException) -> bool:
    """True when the failure is the database's and a later attempt may succeed."""
    state = sqlstate_of(exc)
    if state is not None:
        return state in _TRANSIENT_STATES or state[:2] in _TRANSIENT_CLASSES

    # No SQLSTATE: the server never answered. A refused, reset or closed connection
    # says nothing about the request, so it is worth trying again.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in _CONNECTION_ERROR_NAMES:
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


def is_lock_contention(exc: BaseException) -> bool:
    """True when the failure is only a lock this transaction did not get.

    Narrower than :func:`is_transient_database_error` on purpose: a heartbeat that
    could not take a lock has learned nothing about what it owns, so it should skip
    a beat rather than surrender the claim, while a broken connection is a different
    answer entirely.
    """
    return sqlstate_of(exc) in {"40001", "40P01", "55P03"}


__all__ = ["is_lock_contention", "is_transient_database_error", "sqlstate_of"]