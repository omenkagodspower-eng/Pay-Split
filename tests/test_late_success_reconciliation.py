"""A success that arrives after the funds were already returned.

The old behaviour booked the payout unconditionally, on the assumption that the
money was still in the collection account. That assumption is exactly what these
tests remove: the commitment is only restored when the funds position can be
established, and otherwise the transfer is parked with the evidence attached.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    PayCycleStatus,
    TransactionKind,
    TransferStatus,
)
from app.models.ledger import LedgerTransaction
from app.models.ops import AuditLog
from app.providers.base import TransferOutcome
from app.services import ledger, limits, scheduler, transfer_service
from tests.conftest import fund_salary, signed_paystack_webhook


def _setup(client, headers, make_beneficiary, *, fixed_minor=None):
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    item: dict = {
        "target_type": "beneficiary",
        "target_id": beneficiary["id"],
    }
    if fixed_minor is None:
        item["percentage"] = "100.00"
    else:
        item["fixed_amount"] = f"{fixed_minor / 100:.2f}"
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Late success rule",
            "mode": "percentage" if fixed_minor is None else "fixed",
            "activate": True,
            "items": [item],
        },
    )
    assert rule.status_code == 201, rule.text
    return account


def _balance(client, headers) -> int:
    return client.get("/api/v1/collection-account", headers=headers).json()["balance_minor"]


def _failed_then_reversed(client, session, provider, account_number, *, amount=2_000_000):
    """Fund a salary, let the payout fail, and confirm the funds came back."""
    provider.unknown_next = 1
    fund_salary(client, account_number, amount_kobo=amount, reference="late-rs-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 2001, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    # A failure inside the retry budget goes back to pending for another attempt;
    # either way the funds have been returned.
    assert transfer.status in (
        TransferStatus.PENDING,
        TransferStatus.FAILED,
        TransferStatus.REVERSED,
    )
    assert transfer.reversal_transaction_id is not None
    return transfer


def _late_success(client, session, transfer, event_id=2002):
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": event_id, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    return session.scalar(sa.select(Transfer))


def _count(session, prefix: str) -> int:
    return int(
        session.scalar(
            sa.select(sa.func.count())
            .select_from(LedgerTransaction)
            .where(LedgerTransaction.reference.like(f"{prefix}%"))
        )
        or 0
    )


# --------------------------------------------------------------------------
# Restoring is allowed only when the funds position is verified
# --------------------------------------------------------------------------


def test_a_late_success_is_restored_only_after_the_balance_is_checked(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    assert _balance(client, bvn_user) == 2_000_000
    assert payment_provider.balance_calls == 0

    payment_provider.balance_minor = 100_000_000  # provider holds the cash
    transfer = _late_success(client, session, transfer)

    assert payment_provider.balance_calls >= 1, "the funds position was never asked for"
    assert transfer.status is TransferStatus.SUCCESS
    assert transfer.reversal_transaction_id is None
    assert _balance(client, bvn_user) == 0
    assert _count(session, "recommit:") == 1
    ledger.assert_book_balanced(session)


def test_an_unreadable_balance_parks_the_transfer_instead_of_assuming_funds(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """An unknown balance is not funded and not empty: nothing is posted."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )

    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert transfer.reversal_transaction_id is not None  # reversal still stands
    assert _balance(client, bvn_user) == 2_000_000, "the money must stay accounted for"
    assert _count(session, "recommit:") == 0
    assert transfer.reconciliation_detail["reason"] == transfer_service.BALANCE_UNAVAILABLE
    ledger.assert_book_balanced(session)


def test_a_balance_endpoint_outage_parks_the_transfer(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )

    payment_provider.raise_balance = 1
    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert transfer.reconciliation_detail["reason"] == transfer_service.BALANCE_UNAVAILABLE
    assert "simulated balance endpoint outage" in (
        transfer.reconciliation_detail["provider_error"] or ""
    )
    assert _count(session, "recommit:") == 0


def test_a_late_success_is_parked_when_the_collection_account_cannot_cover_it(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )

    # One kobo leaves the collection account for another reason, so restoring the
    # commitment would overdraw it.
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    target = session.get(
        ledger.LedgerAccount, transfer_service._collection_account(session, cycle).ledger_account_id
    )
    ledger.post_transaction(
        session,
        kind=TransactionKind.ADJUSTMENT,
        reference="manual:drain-1",
        idempotency_key="manual:drain-1",
        description="unrelated debit",
        postings=[
            ledger.Posting(
                account_id=target.id,
                direction=EntryDirection.DEBIT,
                amount_minor=1,
                memo="unrelated",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.CREDIT,
                amount_minor=1,
                memo="unrelated",
            ),
        ],
    )
    session.commit()
    assert _balance(client, bvn_user) == 1_999_999

    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert (
        transfer.reconciliation_detail["reason"]
        == transfer_service.LOCAL_FUNDS_INSUFFICIENT
    )
    assert _balance(client, bvn_user) == 1_999_999
    assert _count(session, "recommit:") == 0


def test_a_late_success_is_parked_when_the_provider_holds_less_than_the_ledger_would_claim(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Half the salary goes out; the ledger would claim 1,000,000 remains."""
    account = _setup(client, bvn_user, make_beneficiary, fixed_minor=1_000_000)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    assert transfer.amount_minor == 1_000_000
    assert _balance(client, bvn_user) == 2_000_000

    payment_provider.balance_minor = 999_999  # one kobo short of the claim
    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert (
        transfer.reconciliation_detail["reason"]
        == transfer_service.PROVIDER_FUNDS_INSUFFICIENT
    )
    assert transfer.reconciliation_detail["provider_balance_minor"] == 999_999
    assert _count(session, "recommit:") == 0


# --------------------------------------------------------------------------
# A parked transfer is inert: no send, no duplicate payout
# --------------------------------------------------------------------------


def test_a_parked_transfer_is_never_sent_again(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)

    sent_before = len(payment_provider.initiate_calls)
    transfer_service.dispatch(session, transfer)
    session.commit()

    assert len(payment_provider.initiate_calls) == sent_before
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert transfer not in transfer_service.due_transfers(session)


def test_a_parked_transfer_is_not_dispatched_by_the_scheduler(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)

    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    sent_before = len(payment_provider.initiate_calls)

    summary = scheduler.run_tick(session)

    assert len(payment_provider.initiate_calls) == sent_before
    assert summary["transfers_reconciled"] == 0
    session.expire_all()
    assert session.scalar(sa.select(Transfer)).status is (
        TransferStatus.RECONCILIATION_REQUIRED
    )


def test_a_second_late_success_never_posts_a_second_commitment(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = 100_000_000
    transfer = _late_success(client, session, transfer, event_id=2002)
    assert transfer.status is TransferStatus.SUCCESS

    transfer = _late_success(client, session, transfer, event_id=2003)

    assert transfer.status is TransferStatus.SUCCESS
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0
    ledger.assert_book_balanced(session)


def test_a_late_success_on_a_parked_transfer_stays_parked(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer, event_id=2002)
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED

    transfer = _late_success(client, session, transfer, event_id=2003)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _count(session, "recommit:") == 0


# --------------------------------------------------------------------------
# The record: what happened, and which ledger entries are involved
# --------------------------------------------------------------------------


def test_the_parked_transfer_records_both_ledger_references_and_the_conflict(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    commitment_id = str(transfer.ledger_transaction_id)
    reversal_id = str(transfer.reversal_transaction_id)

    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)

    detail = transfer.reconciliation_detail
    assert detail["commitment_transaction_id"] == commitment_id
    assert detail["reversal_transaction_id"] == reversal_id
    assert detail["conflicting_event"] == "success after reversal"
    assert detail["amount_minor"] == 2_000_000
    assert detail["provider_reference"] == transfer.provider_reference
    assert detail["flagged_at"]

    entries = session.scalars(
        sa.select(AuditLog).where(
            AuditLog.action == "transfer.reconciliation_required"
        )
    ).all()
    assert len(entries) == 1
    assert entries[0].detail["reversal_transaction_id"] == reversal_id


def test_the_cycle_reports_reconciliation_rather_than_zero_failures(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    _late_success(client, session, transfer)

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.PARTIAL
    assert "need reconciliation" in (cycle.failure_reason or "")
    assert "0 transfer" not in (cycle.failure_reason or "")


# --------------------------------------------------------------------------
# Recovery: resolution is retried, and posts exactly once
# --------------------------------------------------------------------------


def test_resolution_restores_the_commitment_once_the_balance_can_be_read(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED

    # The balance becomes readable, and the retry is due.
    payment_provider.balance_minor = 100_000_000
    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()

    summary = scheduler.run_tick(session)
    session.commit()

    assert summary["transfers_reconciled"] == 1
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.SUCCESS
    assert transfer.reconciliation_detail is None
    assert _balance(client, bvn_user) == 0
    assert _count(session, "recommit:") == 1
    ledger.assert_book_balanced(session)

    # A second tick must not post again.
    scheduler.run_tick(session)
    session.commit()
    session.expire_all()
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0


def test_reconciliation_gives_up_after_the_attempt_budget(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)

    transfer.reconciliation_attempts = 24  # budget spent
    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()

    assert transfer not in transfer_service.due_reconciliations(session)
    summary = scheduler.run_tick(session)
    assert summary["transfers_reconciled"] == 0


def test_a_parked_transfer_counts_against_the_daily_limit(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The money may have left, so the limit must assume it did."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    payment_provider.balance_minor = None
    transfer = _late_success(client, session, transfer)
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED

    user_id = transfer.user_id
    assert limits.disbursed_today(session, user_id) == 2_000_000
