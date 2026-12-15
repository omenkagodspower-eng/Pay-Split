"""Transfer identity, retry safety and settlement."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import TransferStatus
from app.providers.base import TransferOutcome
from app.services import transfer_service
from tests.conftest import wallet_id_for


def _cycle_with_beneficiary(client, headers, make_beneficiary, payment_provider):
    from tests.conftest import charge_payload, signed_paystack_webhook

    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    savings = wallet_id_for(client, headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Split",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "50.00",
                },
                {"target_type": "wallet", "target_id": savings, "percentage": "50.00"},
            ],
        },
    )
    assert rule.status_code == 201, rule.text
    signed_paystack_webhook(client, charge_payload(account["account_number"], 2_000_000, "tr-ref"))
    return beneficiary


def test_reference_is_deterministic():
    cycle_id = uuid.uuid4()
    first = transfer_service.reference_for(cycle_id, "item-1")
    second = transfer_service.reference_for(cycle_id, "item-1")
    other = transfer_service.reference_for(cycle_id, "item-2")
    assert first == second
    assert first != other
    assert len(first) <= 64


def test_creating_the_same_transfer_twice_yields_one_row(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    from app.models.split_rule import SplitRuleItem

    _cycle_with_beneficiary(client, bvn_user, make_beneficiary, payment_provider)
    cycle = session.scalar(sa.select(PayCycle))
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None

    # The rule item id is what the engine uses as the allocation key, so reusing
    # it must reproduce the same provider reference.
    item = session.scalar(
        sa.select(SplitRuleItem).where(SplitRuleItem.target_type == "beneficiary")
    )
    again = transfer_service.create_transfer(
        session,
        cycle=cycle,
        beneficiary_id=transfer.beneficiary_id,
        amount_minor=transfer.amount_minor,
        item_key=str(item.id),
    )
    assert again.id == transfer.id
    assert session.scalar(sa.select(sa.func.count()).select_from(Transfer)) == 1


def test_uncertain_outcome_is_verified_not_resent(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    _cycle_with_beneficiary(client, bvn_user, make_beneficiary, payment_provider)
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.status is TransferStatus.SUCCESS

    # Force it back into an uncertain state and dispatch again.
    transfer.status = TransferStatus.PROCESSING
    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()

    calls_before = len(payment_provider.initiate_calls)
    transfer_service.dispatch(session, transfer)
    session.commit()

    assert len(payment_provider.initiate_calls) == calls_before
    assert transfer.provider_reference in payment_provider.verify_calls
    assert transfer.status is TransferStatus.SUCCESS


def test_settlement_is_idempotent(client, bvn_user, session, make_beneficiary, payment_provider):
    _cycle_with_beneficiary(client, bvn_user, make_beneficiary, payment_provider)
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None

    first = transfer_service.settle_by_reference(
        session, transfer.provider_reference, TransferOutcome.SUCCESS
    )
    second = transfer_service.settle_by_reference(
        session, transfer.provider_reference, TransferOutcome.SUCCESS
    )
    assert first.id == second.id
    assert first.ledger_transaction_id == second.ledger_transaction_id


def test_unknown_reference_is_a_not_found(session):
    from app.core.errors import NotFound

    try:
        transfer_service.settle_by_reference(session, "no-such-reference", TransferOutcome.SUCCESS)
    except NotFound:
        pass
    else:  # pragma: no cover
        raise AssertionError("unknown reference must not settle anything")


def test_due_transfers_respects_the_backoff(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    _cycle_with_beneficiary(client, bvn_user, make_beneficiary, payment_provider)
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None

    transfer.status = TransferStatus.PENDING
    transfer.next_attempt_at = datetime.now(UTC) + timedelta(hours=1)
    session.commit()
    assert transfer_service.due_transfers(session) == []

    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    due = transfer_service.due_transfers(session)
    assert [item.id for item in due] == [transfer.id]


def test_attempts_are_counted_and_bounded(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    # Every attempt fails: the fake is told before the first call, and it answers
    # a repeated reference with the same answer, exactly like a real provider.
    payment_provider.fail_next = 99
    _cycle_with_beneficiary(client, bvn_user, make_beneficiary, payment_provider)

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.status is TransferStatus.PENDING
    assert transfer.attempts == 1

    for _ in range(4):
        transfer_service.dispatch(session, transfer)
        session.commit()

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.FAILED
    assert transfer.attempts <= 3
    references = {call["reference"] for call in payment_provider.initiate_calls}
    assert references == {transfer.provider_reference}
