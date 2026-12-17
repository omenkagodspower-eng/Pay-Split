"""The dispatch heartbeat and the lock order it has to respect.

The heartbeat exists because a provider call can outlast the dispatch lease, and an
expired claim on a live worker is a lie that lets a second worker send the same
payout. So it renews the claim while the call is in flight, and it renews it only
while the row still carries its own token.

The claim lives on the transfer row, and that row is exactly what a webhook waits
for while holding the pay cycle. A bare UPDATE from a second connection therefore
puts the heartbeat on the wrong side of the documented order (cycle, then transfer)
and lets the two deadlock. These tests pin down the two properties that matter
after taking the cycle first: the claim is still renewed during a long call, and a
cycle that is busy makes the beat skip instead of stalling or dying.
"""

from __future__ import annotations

import time

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.cycle import Transfer
from app.services import transfer_service
from tests.conftest import signed_paystack_webhook
from tests.test_money_concurrency import (
    _account,
    _failed_once_transfer,
    _rule,
)


def _claimed_transfer(client, bvn_user, session, make_beneficiary, payment_provider) -> tuple:
    """A pending transfer holding a claim, the way a live dispatch worker leaves it."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    token = "token-" + transfer.id.hex[:12]
    session.execute(
        sa.text(
            "UPDATE transfers SET dispatch_claimed_at = now(), dispatch_claimed_by = 'test', "
            "dispatch_claim_token = :token WHERE id = :id"
        ),
        {"token": token, "id": transfer.id},
    )
    session.commit()
    return transfer.id, transfer.pay_cycle_id, token


def _claimed_at(session, transfer_id) -> object:
    session.expire_all()
    return session.scalar(
        sa.text("SELECT dispatch_claimed_at FROM transfers WHERE id = :id"),
        {"id": transfer_id},
    )


def test_a_heartbeat_renews_the_claim_during_a_long_provider_call(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The lease keeps moving while the call is in flight, so nobody takes over."""
    transfer_id, _cycle_id, token = _claimed_transfer(
        client, bvn_user, session, make_beneficiary, payment_provider
    )
    before = _claimed_at(session, transfer_id)

    lease = transfer_service.DispatchLease(transfer_id, token, lease_seconds=0.3)
    with lease:
        time.sleep(0.6)  # several beats, longer than the lease itself
        during = _claimed_at(session, transfer_id)
        assert lease.lost is False, "a live claim was reported as lost"

    assert during > before, "the heartbeat did not renew the claim"
    assert lease.lost is False


def test_a_busy_cycle_makes_the_heartbeat_skip_instead_of_waiting(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A cycle held by someone else costs a beat, not the claim and not a deadlock."""
    transfer_id, cycle_id, token = _claimed_transfer(
        client, bvn_user, session, make_beneficiary, payment_provider
    )
    before = _claimed_at(session, transfer_id)

    holder = get_session_factory()()
    try:
        holder.execute(
            sa.text("SELECT id FROM pay_cycles WHERE id = :id FOR UPDATE"), {"id": cycle_id}
        )
        assert _claimed_at(session, transfer_id) == before

        # The beat must give up on the cycle quickly and leave the claim alone.
        lease = transfer_service.DispatchLease(
            transfer_id, token, lease_seconds=0.15, lock_timeout_ms=100
        )
        with lease:
            time.sleep(0.4)
            assert lease.lost is False, "a busy cycle was read as a lost claim"
            assert _claimed_at(session, transfer_id) == before, "a skipped beat renewed"
    finally:
        holder.rollback()
        holder.close()

    # Once the cycle is free the beats resume and the claim moves again.
    renewed = transfer_service.DispatchLease(transfer_id, token, lease_seconds=0.15)
    with renewed:
        time.sleep(0.35)
    assert renewed.lost is False
    assert _claimed_at(session, transfer_id) > before


def test_a_claim_taken_over_is_reported_as_lost(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The token check is what makes a takeover visible, so it must still fire."""
    transfer_id, _cycle_id, token = _claimed_transfer(
        client, bvn_user, session, make_beneficiary, payment_provider
    )
    session.execute(
        sa.text("UPDATE transfers SET dispatch_claim_token = 'successor' WHERE id = :id"),
        {"id": transfer_id},
    )
    session.commit()

    lease = transfer_service.DispatchLease(transfer_id, token, lease_seconds=0.15)
    with lease:
        time.sleep(0.35)

    assert lease.lost is True, "a claim owned by someone else was still believed"
    session.expire_all()
    row = session.get(Transfer, transfer_id)
    assert row is not None
    assert row.dispatch_claim_token == "successor", "the old worker cleared a successor's claim"


def test_a_heartbeat_running_beside_webhooks_never_deadlocks(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The beat and the webhook touch the same two rows, so they are run together.

    A deadlock here would surface as the webhook answering "retry" with a deadlock
    in its recorded error. Taking the cycle first is what should make that
    impossible, and this is the check that it holds under repetition.
    """
    transfer_id, _cycle_id, token = _claimed_transfer(
        client, bvn_user, session, make_beneficiary, payment_provider
    )
    reference = session.scalar(
        sa.text("SELECT provider_reference FROM transfers WHERE id = :id"), {"id": transfer_id}
    )

    def success_event() -> dict:
        return {
            "event": "transfer.success",
            "data": {"id": 4242, "reference": reference, "status": "success"},
        }

    lease = transfer_service.DispatchLease(transfer_id, token, lease_seconds=0.15)
    responses = []
    with lease:
        for index in range(25):
            payload = success_event()
            payload["data"]["id"] = 4242 + index
            responses.append(signed_paystack_webhook(client, payload))

    assert lease.lost is False, "the claim was lost while webhooks were arriving"
    assert all(response["status_code"] == 200 for response in responses), [
        response for response in responses if response["status_code"] != 200
    ]
    assert not any(
        "deadlock" in str(response["json"].get("detail", "")).lower() for response in responses
    )
