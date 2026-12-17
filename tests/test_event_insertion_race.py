"""The race in `store_event`: two deliveries inserting the same event at once.

`store_event` inserts first and asks questions afterwards: on a unique violation it
looks for the row that beat it and reports that instead. That is only sound if the
competing row is visible by the time the insert fails. PostgreSQL makes it so, but
the reason is worth stating and testing rather than assuming, because the failure
mode is a raised assertion on a webhook that should simply have been acknowledged.

The rule the tests pin down: a conflicting insert blocks until the other transaction
ends, so the loser's insert raises only after the winner has committed, and a winner
that rolls back leaves nothing to conflict with.
"""

from __future__ import annotations

import threading
import time

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.enums import WebhookStatus
from app.models.ops import WebhookEvent
from app.services import webhook_service


def _payload(identifier: str) -> dict:
    return {"event": "charge.success", "data": {"id": identifier}}


def _competing_row(key: str, identifier: str) -> WebhookEvent:
    """The row the other transaction holds, keyed the way store_event keys it."""
    return WebhookEvent(
        provider="paystack",
        provider_event_id=key,
        event_type="charge.success",
        signature_verified=True,
        status=WebhookStatus.RECEIVED,
        payload=_payload(identifier),
    )


def _store_in_a_thread(identifier: str) -> dict:
    """Run store_event on its own session in another thread, and report the result."""
    result: dict = {}

    def run() -> None:
        session = get_session_factory()()
        try:
            event, created = webhook_service.store_event(
                session,
                provider="paystack",
                event_type="charge.success",
                payload=_payload(identifier),
                signature_verified=True,
            )
            result["created"] = created
            result["id"] = event.id
            session.commit()
        except BaseException as exc:  # noqa: BLE001 - reported to the test, not swallowed
            result["error"] = exc
            session.rollback()
        finally:
            session.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return {"thread": thread, "result": result}


def _wait_until_it_blocks(thread: threading.Thread, session) -> None:
    """Wait for the competing insert to be queued behind the open transaction."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        waiting = session.scalar(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE wait_event_type = 'Lock' AND pid <> pg_backend_pid() "
                "AND query LIKE '%webhook_events%'"
            )
        )
        session.rollback()
        if waiting:
            return
        time.sleep(0.02)
    raise AssertionError("the competing insert never blocked on the unique index")


def test_the_database_decides_duplicates_at_read_committed(session):
    """The re-read after a conflict is only sound at READ COMMITTED.

    Each statement takes a fresh snapshot there, so a row committed while our insert
    was waiting is visible to the SELECT that follows it. Under REPEATABLE READ the
    snapshot would predate the winner and the lookup would find nothing, so the
    assumption is asserted rather than assumed.
    """
    level = session.scalar(sa.text("SHOW transaction_isolation"))
    assert level == "read committed", level


def test_an_insert_that_loses_to_a_commit_adopts_the_winner(session):
    """The loser reports the committed row instead of raising."""
    identifier = "race-commit"
    key = webhook_service._event_key("charge.success", {"id": identifier})
    other = get_session_factory()()
    try:
        other.add(_competing_row(key, identifier))
        other.flush()  # holds the unique index entry, uncommitted

        runner = _store_in_a_thread(identifier)
        _wait_until_it_blocks(runner["thread"], session)
        assert runner["thread"].is_alive(), "the insert did not wait for the open row"

        other.commit()  # the winner's row becomes visible
        runner["thread"].join(timeout=20)
        assert not runner["thread"].is_alive(), "store_event never returned"

        result = runner["result"]
        assert "error" not in result, result.get("error")
        assert result["created"] is False, "the loser reported it had created the row"

        session.expire_all()
        rows = list(session.scalars(sa.select(WebhookEvent)))
        assert len(rows) == 1, rows
        assert rows[0].id == result["id"], "the loser returned a different event"
    finally:
        other.close()


def test_an_insert_that_loses_to_a_rollback_creates_the_row(session):
    """A competing insert that is abandoned leaves the event to us."""
    identifier = "race-rollback"
    key = webhook_service._event_key("charge.success", {"id": identifier})
    other = get_session_factory()()
    try:
        other.add(_competing_row(key, identifier))
        other.flush()

        runner = _store_in_a_thread(identifier)
        _wait_until_it_blocks(runner["thread"], session)

        other.rollback()  # the competing row never existed
        runner["thread"].join(timeout=20)
        assert not runner["thread"].is_alive(), "store_event never returned"

        result = runner["result"]
        assert "error" not in result, result.get("error")
        assert result["created"] is True, "the surviving insert was reported as a duplicate"

        session.expire_all()
        rows = list(session.scalars(sa.select(WebhookEvent)))
        assert len(rows) == 1, rows
        assert rows[0].id == result["id"]
    finally:
        other.close()
