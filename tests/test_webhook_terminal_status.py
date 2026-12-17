"""Recording a failed webhook attempt must never overturn a terminal decision.

A delivery that fails writes ``failed`` onto the event row. The row may have moved on
while that delivery was working, so the write is one conditional UPDATE that the row
itself arbitrates, never a read of the status followed by a write of it. ``processed``
and ``ignored`` are decisions: a failing delivery has no standing to overturn either.

**Ownership fencing is not provided here and is not claimed.** Detecting a delivery
that lost its event to another delivery needs a per-delivery token on the row, which
the current schema does not have; a timestamp is not a token. That fencing is a
separate, migration-backed change that adds a ``claim_token`` column. Until it lands,
these tests cover terminal decisions only, and no test here asserts ownership
protection.

Both the update and the read that explains a refusal are guarded together, so a
database error in either is reported as a transient failure instead of escaping a path
whose whole job is to record a failure.

These tests use real PostgreSQL, because the guarantee is a row-level predicate
evaluated under the row lock, which a mock cannot reproduce.
"""

from __future__ import annotations

from unittest.mock import patch

import sqlalchemy as sa
from sqlalchemy.orm import Session as OrmSession

from app.models.enums import WebhookStatus
from app.models.ops import WebhookEvent
from app.services import webhook_service

EVENT_TYPE = "charge.success"
PAYLOAD = {
    "event": EVENT_TYPE,
    "data": {"reference": "terminal-status-ref", "id": 424242, "amount": 250000},
}


def _stored_event(session, reference: str = "terminal-status-ref") -> WebhookEvent:
    """A committed event row, as a delivery would find it on a retry."""
    payload = {**PAYLOAD, "data": {**PAYLOAD["data"], "reference": reference}}
    event, created = webhook_service.store_event(
        session,
        provider="paystack",
        event_type=EVENT_TYPE,
        payload=payload,
        signature_verified=True,
    )
    assert created
    session.commit()
    return event


def _status(session, provider_event_id: str) -> WebhookStatus:
    return session.execute(
        sa.select(WebhookEvent.status).where(
            WebhookEvent.provider_event_id == provider_event_id
        )
    ).scalar_one()


def _decide(session, provider_event_id: str, status: WebhookStatus) -> None:
    session.execute(
        sa.update(WebhookEvent)
        .where(WebhookEvent.provider_event_id == provider_event_id)
        .values(status=status)
    )
    session.commit()


def _record(session, event: WebhookEvent, *, transient: bool = True):
    return webhook_service._record_processing_failure(
        session,
        provider="paystack",
        event_type=EVENT_TYPE,
        payload=event.payload,
        error=RuntimeError("the split could not be executed"),
        transient=transient,
    )


def test_a_finished_event_is_not_overwritten_by_a_failing_delivery(session):
    """PROCESSED is a decision. A delivery that failed afterwards has no standing."""
    event = _stored_event(session)
    _decide(session, event.provider_event_id, WebhookStatus.PROCESSED)

    result = _record(session, event)

    assert result.status is WebhookStatus.PROCESSED
    assert result.duplicate is True
    assert result.transient is False
    assert _status(session, event.provider_event_id) is WebhookStatus.PROCESSED


def test_an_ignored_event_is_not_overwritten_by_a_failing_delivery(session):
    """IGNORED is terminal too: it is the decision that there was nothing to do."""
    event = _stored_event(session, reference="terminal-status-ignored")
    _decide(session, event.provider_event_id, WebhookStatus.IGNORED)

    result = _record(session, event)

    assert result.status is WebhookStatus.IGNORED
    assert result.duplicate is True
    assert _status(session, event.provider_event_id) is WebhookStatus.IGNORED


def test_the_current_owner_records_the_failure(session):
    """The ordinary path still works: the write lands and says why."""
    event = _stored_event(session, reference="terminal-status-owner")

    result = _record(session, event)

    assert result.status is WebhookStatus.FAILED
    assert result.transient is True
    assert result.event_id is not None
    assert _status(session, event.provider_event_id) is WebhookStatus.FAILED
    stored_error = session.execute(
        sa.select(WebhookEvent.error).where(
            WebhookEvent.provider_event_id == event.provider_event_id
        )
    ).scalar_one()
    assert "could not be executed" in stored_error


def test_a_missing_event_row_is_reported_as_transient(session):
    """No row, no decision: the delivery is retryable and nothing is invented.

    The row can be gone when the rollback removed it and storing it again did not
    bring it back. It is simulated here by handing the recorder an event object whose
    row was never written, which is the same shape the update sees.
    """
    missing = WebhookEvent(
        provider="paystack",
        provider_event_id="terminal-status-missing",
        event_type=EVENT_TYPE,
        signature_verified=True,
        payload=PAYLOAD,
        status=WebhookStatus.RECEIVED,
    )
    with patch.object(webhook_service, "store_event", return_value=(missing, False)):
        result = _record(session, missing)

    assert result.transient is True
    assert result.event_id is None
    assert result.detail["reason"] == "the event is no longer stored"
    assert session.execute(
        sa.select(sa.func.count())
        .select_from(WebhookEvent)
        .where(WebhookEvent.provider_event_id == "terminal-status-missing")
    ).scalar_one() == 0
    # The failure path left the session usable.
    assert session.execute(sa.text("SELECT 1")).scalar_one() == 1


def test_a_failing_diagnostic_read_is_retryable_not_fatal(session):
    """The read that explains a refusal is guarded like the write.

    Without that guard the exception would escape the failure-recording path and
    replace the original cause with its own, which is the defect this path exists to
    avoid. Here the write is refused (the event is terminal) and the diagnostic read
    then fails: the result must still be a transient answer, not an exception.
    """
    event = _stored_event(session, reference="terminal-status-diagnostic")
    _decide(session, event.provider_event_id, WebhookStatus.PROCESSED)

    original = OrmSession.execute

    def failing_read(self, statement, *args, **kwargs):
        if str(statement).lstrip().upper().startswith("SELECT"):
            raise sa.exc.OperationalError(
                "SELECT", {}, Exception("server closed the connection")
            )
        return original(self, statement, *args, **kwargs)

    with patch.object(OrmSession, "execute", failing_read):
        result = _record(session, event)

    assert result.transient is True
    assert result.event_id is None
    assert result.detail["reason"] == "the attempt could not be recorded"
    # The session is usable again afterwards, so the request can finish cleanly.
    assert session.execute(sa.text("SELECT 1")).scalar_one() == 1
    assert _status(session, event.provider_event_id) is WebhookStatus.PROCESSED
