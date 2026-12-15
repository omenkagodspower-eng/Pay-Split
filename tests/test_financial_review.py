"""Financial review regressions.

Each test here exists because a specific way of losing or double-counting money was
found while reviewing the engine. They are regression tests first and documentation
second: the comment says what would go wrong without the fix.
"""

from __future__ import annotations

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus, TransactionKind, TransferStatus
from app.models.ledger import LedgerTransaction
from app.providers.base import TransferOutcome, TransferResult
from app.services import execution_service, ledger, transfer_service
from tests.conftest import INTERNAL_JOB_SECRET, fund_salary, signed_paystack_webhook


def _setup(client, headers, make_beneficiary, percentage="100.00"):
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "All to beneficiary",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": percentage,
                }
            ],
        },
    )
    assert rule.status_code == 201, rule.text
    return account


def _balance(client, headers) -> int:
    return client.get("/api/v1/collection-account", headers=headers).json()["balance_minor"]


def test_a_success_after_a_reversal_is_parked_until_a_person_decides(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Without the fix the transfer reads ``success`` while the money is back in the
    collection account, so the beneficiary is never paid and nothing retries.

    Booking it automatically would be the opposite mistake: the debit assumes the
    money is still there, and no provider call can prove it is. So it is parked, and
    the books agree with the provider only once someone confirms the payout.
    """
    account = _setup(client, bvn_user, make_beneficiary)
    payment_provider.unknown_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="late-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.ledger_transaction_id is not None  # committed, outcome unknown

    # The provider then reports failure: the funds come back.
    payment_provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 1001, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.reversal_transaction_id is not None
    assert _balance(client, bvn_user) == 2_000_000

    # ... and then a success for the same transfer, out of order.
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": 1002, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))

    # Nothing is booked on the strength of a webhook alone.
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert transfer.reversal_transaction_id is not None
    assert _balance(client, bvn_user) == 2_000_000
    assert not session.scalars(
        sa.select(LedgerTransaction).where(LedgerTransaction.reference.like("recommit:%"))
    ).all()

    # A person confirms it, and only then do the books agree with the provider.
    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers={"X-Internal-Secret": INTERNAL_JOB_SECRET},
        json={
            "decision": "restore_commitment",
            "operator": "lead-engineer",
            "note": "provider statement shows the payout left the account",
        },
    )
    assert response.status_code == 200, response.text

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.SUCCESS
    assert transfer.reversal_transaction_id is None
    assert _balance(client, bvn_user) == 0

    recommits = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.reference.like("recommit:%")
        )
    ).all()
    assert len(recommits) == 1
    # History is preserved: the original payout and the reversal are still there.
    originals = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.reference.like("payout:%")
        )
    ).all()
    reversals = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.reference.like("reversal:%")
        )
    ).all()
    assert len(originals) == 1
    assert len(reversals) == 1
    ledger.assert_book_balanced(session)

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.distributed_minor == 2_000_000
    assert execution_service.reconcile(session, cycle)["balanced"] is True


def test_a_repeated_failure_webhook_reverses_only_once(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Two different event ids for the same failure must not return the money twice."""
    account = _setup(client, bvn_user, make_beneficiary)
    payment_provider.unknown_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="twice-1")

    transfer = session.scalar(sa.select(Transfer))
    payment_provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    session.commit()

    for event_id in (2001, 2002, 2003):
        signed_paystack_webhook(
            client,
            {
                "event": "transfer.failed",
                "data": {"id": event_id, "reference": transfer.provider_reference},
            },
        )

    session.expire_all()
    reversals = session.scalars(
        sa.select(LedgerTransaction).where(LedgerTransaction.reference.like("reversal:%"))
    ).all()
    assert len(reversals) == 1
    assert _balance(client, bvn_user) == 2_000_000
    ledger.assert_book_balanced(session)


def test_a_reversal_never_posts_twice_even_called_directly(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The ledger idempotency key is the last line of defence, not the only one."""
    account = _setup(client, bvn_user, make_beneficiary)
    payment_provider.unknown_next = 1
    fund_salary(client, account["account_number"], amount_kobo=1_000_000, reference="direct-1")

    transfer = session.scalar(sa.select(Transfer))
    cycle = session.scalar(sa.select(PayCycle))
    for _ in range(3):
        transfer_service.apply_result(
            session,
            transfer,
            TransferResult(
                outcome=TransferOutcome.FAILED,
                provider_reference=transfer.provider_reference,
            ),
            cycle=cycle,
        )
    session.commit()

    reversals = session.scalars(
        sa.select(LedgerTransaction).where(LedgerTransaction.reference.like("reversal:%"))
    ).all()
    assert len(reversals) == 1
    assert _balance(client, bvn_user) == 1_000_000
    ledger.assert_book_balanced(session)


def test_an_uncertain_transfer_is_verified_before_any_retry(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    payment_provider.unknown_next = 1
    fund_salary(client, account["account_number"], amount_kobo=1_000_000, reference="verify-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.PROCESSING
    initiates = len(payment_provider.initiate_calls)

    for _ in range(3):
        transfer_service.dispatch(session, transfer)
        session.commit()

    # Verification was attempted each time; nothing was sent again.
    assert len(payment_provider.initiate_calls) == initiates
    assert payment_provider.verify_calls.count(transfer.provider_reference) >= 1
    assert transfer.attempts == 1


def test_a_duplicate_salary_period_does_not_double_distribute(
    client, bvn_user, session, make_beneficiary
):
    account = _setup(client, bvn_user, make_beneficiary)
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="dup-a")
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="dup-b")

    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 1
    assert session.scalar(sa.select(sa.func.count()).select_from(Transfer)) == 1
    inflows = session.scalars(
        sa.select(LedgerTransaction).where(
            LedgerTransaction.kind == TransactionKind.SALARY_INFLOW
        )
    ).all()
    assert len(inflows) == 1
    ledger.assert_book_balanced(session)


def test_pending_is_never_treated_as_paid(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A provider that says ``pending`` must not complete the cycle."""
    account = _setup(client, bvn_user, make_beneficiary)
    payment_provider.pending_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="pend-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.PROCESSING

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is not PayCycleStatus.COMPLETED
    assert cycle.status is PayCycleStatus.PARTIAL

    # And it is still owed to the beneficiary, not written off.
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": 3001, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.COMPLETED
    assert execution_service.reconcile(session, cycle)["balanced"] is True
