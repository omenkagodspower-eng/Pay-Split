"""A duplicate delivery steps aside; it does not queue behind another delivery.

The stall this pins: two deliveries of one event, the first holding the event row in
an open transaction, the second waiting on that row with nothing to bound the wait.
In a test run it showed up as a suite that never finished, because the second
delivery never returned and the run had nothing that would make it.

Two properties are asserted here, and they are the two halves of the correction:

* the second delivery is turned away before it writes anything, so it never becomes
  the waiter in the first place;
* if a delivery does reach the row and the row is held by something else, the wait
  expires instead of lasting as long as the holder does.
"""

from __future__ import annotations

import threading
import time

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.enums import WebhookStatus
from app.models.ops import WebhookEvent
from app.services import webhook_service
from tests.conftest import charge_payload, signed_paystack_webhook

# Longer than the claim's own bound, short enough that a wait with no bound shows up
# as a failure rather than as a suite that never finishes.
PATIENCE_SECONDS = 25


def _deliver_within(client, payload: dict, patience: float = PATIENCE_SECONDS) -> dict:
    """Deliver in a thread and fail if it has not returned by the deadline."""
    result: dict = {}

    def deliver() -> None:
        try:
            result.update(signed_paystack_webhook(client, payload))
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            result["error"] = repr(exc)

    thread = threading.Thread(target=deliver, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout=patience)
    elapsed = time.monotonic() - started
    assert not thread.is_alive(), (
        f"the delivery never returned: it was still waiting after {elapsed:.1f}s"
    )
    assert "error" not in result, result.get("error")
    assert result, "the delivery returned nothing"
    return result


def test_a_second_delivery_is_turned_away_before_it_touches_a_row(client, bvn_user, session):
    """The loser must not write, and must not wait, while the winner holds the event."""
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 2_000_000, "dup-wait-2")
    key = webhook_service._event_key("charge.success", payload["data"])

    with webhook_service._one_processor_per_event(key) as mine:
        assert mine, "the test could not take the event's lock"
        started = time.monotonic()
        result = signed_paystack_webhook(client, payload)
        elapsed = time.monotonic() - started

    assert result["status_code"] == 503, result
    assert result["json"]["outcome"] == WebhookStatus.FAILED.value, result
    # Turned away at the lock, not after a wait on a row: no store, no processing.
    assert elapsed < 5, f"the delivery spent {elapsed:.1f}s before being turned away"
    session.expire_all()
    assert session.scalar(sa.select(sa.func.count()).select_from(WebhookEvent)) == 0


def test_a_held_event_row_does_not_hold_a_delivery_open(client, bvn_user, session):
    """A row locked by a transaction nobody is using must expire, not block forever."""
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 2_000_000, "dup-wait-1")
    first = signed_paystack_webhook(client, payload)
    assert first["status_code"] == 200, first

    holder = get_session_factory()()
    try:
        holder.execute(sa.select(WebhookEvent).with_for_update()).all()
        assert holder.scalar(sa.select(sa.func.count()).select_from(WebhookEvent)) == 1

        result = _deliver_within(client, payload)
        # The work is done, so the answer is the one a duplicate gets; what matters is
        # that it arrives at all while the row is still held. Both answers are honest:
        # the attempt that could not claim the row says the event is finished, and one
        # that gave up entirely says to come back.
        assert result["status_code"] in (200, 503), result
        if result["status_code"] == 200:
            assert result["json"]["duplicate"] is True, result
            assert result["json"]["outcome"] in (
                WebhookStatus.PROCESSED.value,
                WebhookStatus.IGNORED.value,
            ), result
    finally:
        holder.rollback()
        holder.close()

    # With the holder gone the event is still decided, and a delivery says so quickly.
    started = time.monotonic()
    again = signed_paystack_webhook(client, payload)
    elapsed = time.monotonic() - started
    assert again["status_code"] == 200, again
    assert again["json"]["outcome"] == WebhookStatus.IGNORED.value, again
    assert again["json"]["duplicate"] is True, again
    assert elapsed < 5, f"a duplicate of finished work took {elapsed:.1f}s"


def test_a_delivery_turned_away_is_finished_by_the_next_one(client, bvn_user, session):
    """Being told to come back must leave work that a later delivery completes."""
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 2_000_000, "dup-wait-3")
    key = webhook_service._event_key("charge.success", payload["data"])

    with webhook_service._one_processor_per_event(key) as mine:
        assert mine
        turned_away = signed_paystack_webhook(client, payload)
    assert turned_away["status_code"] == 503, turned_away

    # The provider retries the same event once the first delivery is done.
    retried = signed_paystack_webhook(client, payload)
    assert retried["status_code"] == 200, retried
    assert retried["json"]["outcome"] == WebhookStatus.PROCESSED.value, retried

    session.expire_all()
    events = session.scalars(sa.select(WebhookEvent)).all()
    assert len(events) == 1, [event.provider_event_id for event in events]
    assert events[0].status is WebhookStatus.PROCESSED, events[0].status
    assert events[0].error is None, events[0].error
