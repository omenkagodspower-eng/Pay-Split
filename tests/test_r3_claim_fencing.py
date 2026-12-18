"""R3: webhook claim ownership and fencing.

A claim is a token on the row, not a lock and not a timestamp. These tests prove the
three things that depend on it: only one delivery owns an event at a time, a worker
that lost the event cannot write anything against it, and a definitive failure ends
the attempt while an ambiguous one keeps its claim until the lease expires.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.models.enums import WebhookStatus
from app.models.ops import OutboxMessage, WebhookEvent
from app.services import notification_service
from app.services.webhook_service import (
    OwnershipLost,
    WebhookClaimFence,
    _acquire_claim,
    _fence,
    _record_processing_failure,
    store_event,
)

LEASE = 300


def _event(session, key: str = "evt-1") -> WebhookEvent:
    # The stored key is what store_event derives, so failure recording finds this row.
    event, _ = store_event(
        session,
        provider="paystack",
        event_type="charge.success",
        payload={"data": {"id": key}},
        signature_verified=True,
    )
    session.commit()
    return event


def _expire(session, event: WebhookEvent, seconds: int = LEASE + 100) -> None:
    session.execute(
        sa.update(WebhookEvent)
        .where(WebhookEvent.id == event.id)
        .values(
            claimed_at=sa.func.clock_timestamp()
            - sa.text(":s * interval '1 second'").bindparams(s=seconds)
        )
    )
    session.commit()


def _reload(session, event: WebhookEvent) -> WebhookEvent:
    session.expire_all()
    return session.get(WebhookEvent, event.id)


# --- acquisition -------------------------------------------------------------


def test_only_one_delivery_claims_an_event(session):
    event = _event(session)
    first = _acquire_claim(session, event.id)
    session.commit()
    assert first is not None

    second = _acquire_claim(session, event.id)
    assert second is None
    assert _reload(session, event).claim_token == first


def test_a_terminal_event_is_never_claimed(session):
    event = _event(session)
    session.execute(
        sa.update(WebhookEvent)
        .where(WebhookEvent.id == event.id)
        .values(status=WebhookStatus.PROCESSED)
    )
    session.commit()
    assert _acquire_claim(session, event.id) is None


def test_an_expired_lease_allows_takeover(session):
    event = _event(session)
    first = _acquire_claim(session, event.id)
    session.commit()
    _expire(session, event)

    second = _acquire_claim(session, event.id)
    session.commit()
    assert second is not None and second != first
    assert _reload(session, event).claim_token == second


def test_a_live_lease_blocks_takeover(session):
    event = _event(session)
    _acquire_claim(session, event.id)
    session.commit()
    assert _acquire_claim(session, event.id) is None


# --- ownership proof ---------------------------------------------------------


def test_the_fence_renews_the_lease(session):
    event = _event(session)
    token = _acquire_claim(session, event.id)
    session.commit()
    _expire(session, event, seconds=LEASE + 100)

    _fence(session, event.id, token)
    session.commit()

    # Renewed: a takeover is refused again.
    assert _acquire_claim(session, event.id) is None


def test_a_stale_token_cannot_pass_the_fence(session):
    event = _event(session)
    stale = _acquire_claim(session, event.id)
    session.commit()
    _expire(session, event)
    _acquire_claim(session, event.id)  # taken over
    session.commit()

    with pytest.raises(OwnershipLost):
        _fence(session, event.id, stale)


def test_a_fence_refuses_a_null_token():
    with pytest.raises(OwnershipLost):
        WebhookClaimFence(None, None)


# --- failure recording -------------------------------------------------------


def _fail(session, event, token, *, transient: bool):
    return _record_processing_failure(
        session,
        provider="paystack",
        event_type="charge.success",
        payload=event.payload,
        error=ValueError("boom"),
        transient=transient,
        token=token,
    )


def test_a_definitive_failure_releases_the_claim_in_one_write(session):
    event = _event(session)
    token = _acquire_claim(session, event.id)
    session.commit()

    result = _fail(session, event, token, transient=False)
    session.commit()

    row = _reload(session, event)
    assert result.status is WebhookStatus.FAILED
    assert row.status is WebhookStatus.FAILED
    assert row.claim_token is None and row.claimed_at is None
    # Released, so a retry claims immediately rather than waiting for the lease.
    assert _acquire_claim(session, event.id) is not None


def test_an_ambiguous_failure_keeps_the_claim(session):
    event = _event(session)
    token = _acquire_claim(session, event.id)
    session.commit()

    _fail(session, event, token, transient=True)
    session.commit()

    row = _reload(session, event)
    assert row.status is WebhookStatus.FAILED
    assert row.claim_token == token
    assert _acquire_claim(session, event.id) is None


def test_a_stale_worker_cannot_record_a_failure(session):
    event = _event(session)
    stale = _acquire_claim(session, event.id)
    session.commit()
    _expire(session, event)
    owner = _acquire_claim(session, event.id)
    session.commit()

    _fail(session, event, stale, transient=False)
    session.commit()

    row = _reload(session, event)
    assert row.status is WebhookStatus.RECEIVED
    assert row.claim_token == owner


# --- notifications -----------------------------------------------------------


def test_a_deduplicated_notification_is_queued_once(session):
    first = notification_service.enqueue(
        session, template="split_completed", recipient="a@b.test",
        context={"name": "A"}, dedupe_key="split_completed:cycle-1",
    )
    session.commit()
    second = notification_service.enqueue(
        session, template="split_completed", recipient="a@b.test",
        context={"name": "A"}, dedupe_key="split_completed:cycle-1",
    )
    session.commit()

    assert first is not None and second is None
    count = session.scalar(sa.select(sa.func.count()).select_from(OutboxMessage))
    assert count == 1


def test_a_missing_token_claims_before_recording_on_an_unowned_event(session):
    """No token still gets recorded, but only after ownership is taken."""
    payload = {'data': {'id': 'no-token-unowned'}}
    event, _ = store_event(
        session,
        provider='paystack',
        event_type='charge.success',
        payload=payload,
        signature_verified=True,
    )
    session.commit()

    result = _record_processing_failure(
        session,
        provider='paystack',
        event_type='charge.success',
        payload=payload,
        error=ValueError('boom'),
        transient=False,
        token=None,
    )

    session.commit()
    row = session.get(WebhookEvent, event.id)
    session.refresh(row)
    assert result.status is WebhookStatus.FAILED
    assert row.status is WebhookStatus.FAILED
    assert row.claim_token is None


def test_a_missing_token_cannot_modify_an_event_owned_by_another_worker(session):
    """The write fails closed rather than clearing a live owner claim."""
    payload = {'data': {'id': 'no-token-owned'}}
    event, _ = store_event(
        session,
        provider='paystack',
        event_type='charge.success',
        payload=payload,
        signature_verified=True,
    )
    session.commit()
    holder = _acquire_claim(session, event.id)
    session.commit()
    assert holder is not None

    result = _record_processing_failure(
        session,
        provider='paystack',
        event_type='charge.success',
        payload=payload,
        error=ValueError('boom'),
        transient=False,
        token=None,
    )

    session.commit()
    row = session.get(WebhookEvent, event.id)
    session.refresh(row)
    assert row.status is WebhookStatus.RECEIVED
    assert row.claim_token == holder
    assert result.transient is True
