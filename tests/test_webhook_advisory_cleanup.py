"""The event's advisory lock must not outlive the delivery that took it.

An advisory lock belongs to a PostgreSQL session. SQLAlchemy's ``Connection.close()``
returns the DBAPI connection to the pool without ending that session, so a lock that
was never unlocked comes back with the next checkout and refuses every later delivery
of the same event. These tests prove the failure path ends the session instead, and
that the release is PostgreSQL's answer rather than Python's.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from unittest.mock import patch

import psycopg
import sqlalchemy as sa
from sqlalchemy.engine import Connection

from app.db.session import get_engine, get_session_factory
from app.models.ops import WebhookEvent
from app.services import webhook_service
from tests.conftest import DATABASE_URL, charge_payload, signed_paystack_webhook

# Long enough for a backend that was just disconnected to notice and exit, short
# enough that a lock which is genuinely leaked fails the test instead of hanging it.
FREE_AFTER_SECONDS = 15.0


def _params(key: str) -> dict:
    return {
        "namespace": webhook_service._ADVISORY_NAMESPACE,
        "key": webhook_service._event_lock_key(key),
    }


@contextmanager
def _probe_connection():
    """A session that cannot be the one holding the lock under test.

    The probe gets its own engine, and so its own pool and its own backend. Asking
    through the application's pool would not prove anything: a lock that was leaked
    back into that pool would be answered by the very session holding it, because
    ``pg_try_advisory_lock`` is re-entrant within a session.
    """
    engine = sa.create_engine(DATABASE_URL, pool_size=1, max_overflow=0)
    try:
        with engine.connect() as probe:
            yield probe
    finally:
        engine.dispose()


def _ask_postgres_whether_the_lock_is_free(key: str) -> bool:
    """True when PostgreSQL hands the lock to a session of its own.

    ``pg_try_advisory_lock`` is answered by the server, so this is evidence about the
    lock itself and not about any Python object that used to hold it.
    """
    with _probe_connection() as probe:
        took = bool(
            probe.execute(
                sa.text("SELECT pg_try_advisory_lock(:namespace, :key)"), _params(key)
            ).scalar()
        )
        if took:
            probe.execute(
                sa.text("SELECT pg_advisory_unlock(:namespace, :key)"), _params(key)
            )
    return took


def _wait_until_free(key: str) -> bool:
    deadline = time.monotonic() + FREE_AFTER_SECONDS
    while time.monotonic() < deadline:
        if _ask_postgres_whether_the_lock_is_free(key):
            return True
        time.sleep(0.1)
    return False


@contextmanager
def _unlock_fails():
    """Make the unlock statement fail, the way a dropped connection would."""
    real_execute = Connection.execute

    def execute(self, statement, *args, **kwargs):
        if "pg_advisory_unlock" in str(statement):
            raise psycopg.OperationalError("connection lost before the unlock")
        return real_execute(self, statement, *args, **kwargs)

    with patch.object(Connection, "execute", execute):
        yield


def test_a_failed_unlock_discards_the_session_that_held_the_lock():
    """The lock must not survive the delivery when the unlock cannot be sent."""
    key = "charge.success:unlock-failure"
    engine = get_engine()

    with _unlock_fails():
        with webhook_service._one_processor_per_event(key) as mine:
            assert mine is True, "the test could not take the event's lock"
            assert not _ask_postgres_whether_the_lock_is_free(key), (
                "the lock was free while the delivery still held it"
            )

    # The session that held the lock was ended rather than returned to the pool, so
    # PostgreSQL released the lock with it.
    assert _wait_until_free(key), (
        "the advisory lock outlived the session that held it: PostgreSQL still refuses "
        "it to another session"
    )
    assert engine.pool.checkedout() == 0, "a connection was left checked out"


@contextmanager
def _answer_is_lost():
    """PostgreSQL takes the lock, then the client never reads the answer.

    This is the ambiguous outcome: the statement ran, the server holds the lock, and
    the client raises before it can tell whether it does.
    """
    real_execute = Connection.execute

    def execute(self, statement, *args, **kwargs):
        if "pg_try_advisory_lock" in str(statement):
            real_execute(self, statement, *args, **kwargs)
            raise psycopg.OperationalError("connection lost before the answer arrived")
        return real_execute(self, statement, *args, **kwargs)

    with patch.object(Connection, "execute", execute):
        yield


def test_an_unknown_acquisition_outcome_discards_the_session():
    """A lock taken without a confirmed answer must not come back through the pool."""
    key = "charge.success:unknown-outcome"
    engine = get_engine()

    with _answer_is_lost():
        with webhook_service._one_processor_per_event(key) as mine:
            # Nothing is known, so the caller is told so and will report a transient
            # failure rather than decide anything about the event.
            assert mine is None, "an unconfirmed acquisition was reported as a decision"

    # The session is discarded, so PostgreSQL releases whatever it took with it.
    assert _wait_until_free(key), (
        "the session that may have taken the lock was returned to the pool: "
        "PostgreSQL still refuses the lock to another session"
    )
    assert engine.pool.checkedout() == 0, "a connection was left checked out"


def test_a_refused_acquisition_returns_the_connection_to_the_pool():
    """A confirmed "no" is not an unknown: the session holds nothing to leak."""
    key = "charge.success:refused"
    engine = get_engine()
    holder = get_session_factory()()
    try:
        holder.execute(
            sa.text("SELECT pg_advisory_lock(:namespace, :key)"), _params(key)
        )
        checkedin_before = engine.pool.checkedin()

        with webhook_service._one_processor_per_event(key) as mine:
            assert mine is False, "a held lock was reported as acquired"

        # Returned, not discarded: the pool still has the connection it lent out.
        assert engine.pool.checkedin() >= checkedin_before, (
            "a connection was discarded although it held nothing"
        )
        # The holder's own connection is still checked out here, so the only thing to
        # assert is that this delivery gave its connection back.
        assert engine.pool.checkedout() == 1, "the delivery kept its connection"
    finally:
        holder.execute(
            sa.text("SELECT pg_advisory_unlock(:namespace, :key)"), _params(key)
        )
        holder.close()


def test_returning_a_connection_without_unlocking_keeps_the_lock():
    """Why the failure path invalidates: close() alone hands back a locked session."""
    key = "charge.success:pooled-leak"
    engine = sa.create_engine(DATABASE_URL, pool_size=1, max_overflow=0)
    try:
        held = engine.connect()
        held.execute(
            sa.text("SELECT pg_advisory_lock(:namespace, :key)"), _params(key)
        )
        # Exactly what a bare close() after a failed unlock would do.
        held.close()

        assert not _ask_postgres_whether_the_lock_is_free(key), (
            "closing the Connection released the lock, so this test proves nothing"
        )

        # The same pooled session, unlocked by hand, so the test leaves nothing behind.
        again = engine.connect()
        again.execute(
            sa.text("SELECT pg_advisory_unlock(:namespace, :key)"), _params(key)
        )
        again.close()
    finally:
        engine.dispose()

    assert _wait_until_free(key), "the lock was not released after the hand unlock"


def test_a_successful_unlock_leaves_the_lock_free_and_the_connection_pooled():
    """The ordinary path is unchanged: unlock, then hand the connection back."""
    key = "charge.success:clean-unlock"
    engine = get_engine()
    checked_in_before = engine.pool.checkedin()

    with webhook_service._one_processor_per_event(key) as mine:
        assert mine is True
        assert not _ask_postgres_whether_the_lock_is_free(key)

    # No waiting: a delivered unlock is immediate.
    assert _ask_postgres_whether_the_lock_is_free(key)
    assert engine.pool.checkedout() == 0
    assert engine.pool.checkedin() >= checked_in_before, (
        "a healthy connection was discarded on the normal path"
    )


def test_an_acquisition_error_is_reported_as_a_transient_failure(
    client, bvn_user, session
):
    """A lock that cannot be taken says nothing about the event, so it is retryable."""
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 2_000_000, "lock-down-1")
    real_execute = Connection.execute

    def execute(self, statement, *args, **kwargs):
        if "pg_try_advisory_lock" in str(statement):
            raise psycopg.OperationalError("connection lost before the lock")
        return real_execute(self, statement, *args, **kwargs)

    with patch.object(Connection, "execute", execute):
        result = signed_paystack_webhook(client, payload)

    assert result["status_code"] == 503, result
    assert result["json"]["outcome"] == "failed", result
    session.expire_all()
    assert session.scalar(sa.select(sa.func.count()).select_from(WebhookEvent)) == 0

    # Nothing was decided, so the next delivery does the work.
    retried = signed_paystack_webhook(client, payload)
    assert retried["status_code"] == 200, retried
    assert retried["json"]["outcome"] == "processed", retried


def test_event_keys_separate_identifiers_that_share_a_long_prefix():
    """Two events are two events even when their identifiers start the same way."""
    prefix = "ref-" + "x" * 200
    first = webhook_service._event_key("charge.success", {"id": prefix + "-one"})
    second = webhook_service._event_key("charge.success", {"id": prefix + "-two"})

    assert first != second
    assert first == webhook_service._event_key("charge.success", {"id": prefix + "-one"})
    assert len(first) <= 128, "the stored identifier must fit the column"
