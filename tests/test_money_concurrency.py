"""Concurrent money movement: one account, several spenders.

The reconciliation tests prove that two *decisions* on the same account serialise.
This file proves the wider rule: every path that debits a collection account takes
the same account lock, so an ordinary split execution, a retry, and a reconciliation
decision cannot each read the same balance and then spend it.

The tests run real PostgreSQL transactions in separate sessions, because the
guarantee being tested is a row lock. An in-process check would pass without it.
"""

from __future__ import annotations

import threading
import uuid

import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    PayCycleStatus,
    TransactionKind,
    TransferStatus,
)
from app.models.ops import AuditLog
from app.providers.base import TransferOutcome
from app.services import collection_service, execution_service, ledger, transfer_service
from tests.conftest import fund_salary, signed_paystack_webhook

RECONCILE_NOTE = "provider statement shows the payout left the account"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _balance(client, headers) -> int:
    return client.get("/api/v1/collection-account", headers=headers).json()["balance_minor"]


def _account(client, headers) -> dict:
    response = client.post("/api/v1/collection-account", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _rule(client, headers, items) -> dict:
    response = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={"name": "Concurrency rule", "mode": "percentage", "activate": True, "items": items},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _drain(session, account_id: uuid.UUID, amount_minor: int) -> None:
    """Move money out of the collection account for a reason unrelated to a split.

    Standing in for the real world: funds leave the account without a pay cycle
    behind them, so a decision or an execution that assumed the old balance is now
    looking at money that is no longer there.
    """
    account = session.get(collection_service.CollectionAccount, account_id)
    assert account is not None
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    ledger.post_transaction(
        session,
        kind=TransactionKind.ADJUSTMENT,
        reference=f"drain:{uuid.uuid4()}",
        idempotency_key=f"drain:{uuid.uuid4()}",
        description="unrelated outflow",
        postings=[
            ledger.Posting(
                account_id=collection_service.collection_ledger_account_id(account),
                direction=EntryDirection.DEBIT,
                amount_minor=amount_minor,
                memo="unrelated outflow",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.CREDIT,
                amount_minor=amount_minor,
                memo="unrelated outflow",
            ),
        ],
    )
    session.commit()


def _pending_cycle(session, account, amount_minor: int, *, period: str) -> uuid.UUID:
    """Book a salary without executing it, so it can be run in a chosen order."""
    from datetime import datetime

    result = collection_service.record_inflow(
        session,
        account=account,
        amount_minor=amount_minor,
        provider_reference=f"pending-{period}",
        paid_at=datetime.fromisoformat(period),
    )
    session.commit()
    return result.cycle.id


def _parked_transfer(client, session, provider, account_number, *, amount=2_000_000):
    """A payout that failed, returned its funds, and then reported success."""
    provider.unknown_next = 1
    fund_salary(client, account_number, amount_kobo=amount, reference="conc-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 4001, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.reversal_transaction_id is not None

    signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": 4002, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.reconciliation_detail is not None
    return transfer


def _in_threads(targets: list, timeout: int = 60):
    """Run one callable per thread, released together, collecting results."""
    results: list = [None] * len(targets)
    errors: list[BaseException | None] = [None] * len(targets)
    barrier = threading.Barrier(len(targets))

    def run(index: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[index] = targets[index]()
        except BaseException as exc:  # noqa: BLE001 - asserted by the caller
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(targets))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=timeout)
    return results, errors


def _execute_in_new_session(cycle_id: uuid.UUID):
    """Run one cycle in its own session, the way a worker would."""

    def call():
        db = get_session_factory()()
        try:
            # A deadlock or an indefinite wait must fail the test, not hang it.
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            report = execution_service.execute_cycle(db, cycle_id)
            db.commit()
            return report.status
        finally:
            db.close()

    return call


def _decide_in_new_session(transfer_id: uuid.UUID, operator: str):
    def call():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            transfer = db.get(Transfer, transfer_id)
            assert transfer is not None
            transfer_service.resolve_reconciliation(
                db,
                transfer,
                decision="restore_commitment",
                operator=operator,
                note=RECONCILE_NOTE,
            )
            db.commit()
            return "restored"
        finally:
            db.close()

    return call


# --------------------------------------------------------------------------
# two ordinary executions
# --------------------------------------------------------------------------


def test_two_executions_on_one_account_cannot_both_spend_the_same_balance(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Both cycles are affordable alone. Only one is affordable at the same time."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    assert stored is not None
    first = _pending_cycle(session, stored, 1_200_000, period="2026-12-01T09:00:00")
    second = _pending_cycle(session, stored, 1_200_000, period="2026-11-01T09:00:00")
    # ₦24,000 of salary is on the account; ₦10,000 of it leaves for another reason.
    _drain(session, stored.id, 1_000_000)
    assert _balance(client, bvn_user) == 1_400_000

    results, errors = _in_threads(
        [_execute_in_new_session(first), _execute_in_new_session(second)]
    )

    assert errors == [None, None], errors
    statuses = [r for r in results if r is not None]
    assert statuses.count(PayCycleStatus.COMPLETED) == 1, results

    session.expire_all()
    cycles = session.scalars(sa.select(PayCycle)).all()
    completed = [c for c in cycles if c.status.value == "completed"]
    failed = [c for c in cycles if c.status.value == "failed"]
    assert len(completed) == 1, [c.status for c in cycles]
    assert len(failed) == 1
    assert "available funds" in (failed[0].failure_reason or "")

    # The loser moved nothing: no second payout, and the account is exactly short.
    assert _balance(client, bvn_user) == 200_000
    assert _balance(client, bvn_user) >= 0
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# a reconciliation decision against an ordinary execution
# --------------------------------------------------------------------------


def test_a_reconciliation_and_an_execution_cannot_both_spend_the_same_balance(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A restore and a split both want the same ₦10,000, and only one may have it."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    parked = _parked_transfer(client, session, payment_provider, account["account_number"])
    assert parked.amount_minor == 2_000_000

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    assert stored is not None
    # The parked funds are back on the account. Take them away for an unrelated
    # reason, then let a new salary arrive so both spenders are looking at ₦20,000.
    _drain(session, stored.id, 2_000_000)
    assert _balance(client, bvn_user) == 0
    cycle_id = _pending_cycle(session, stored, 2_000_000, period="2026-11-01T09:00:00")
    assert _balance(client, bvn_user) == 2_000_000

    results, errors = _in_threads(
        [
            _decide_in_new_session(parked.id, "lead-engineer"),
            _execute_in_new_session(cycle_id),
        ]
    )
    assert errors == [None, None], errors

    session.expire_all()
    restored = session.get(Transfer, parked.id)
    assert restored is not None
    cycle = session.get(PayCycle, cycle_id)
    assert cycle is not None

    restore_won = restored.status.value == "success"
    execution_won = cycle.status is PayCycleStatus.COMPLETED
    assert restore_won != execution_won, (restored.status, cycle.status, results)

    balance = _balance(client, bvn_user)
    assert balance == 0
    assert balance >= 0
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# all three at once
# --------------------------------------------------------------------------


def test_mixed_concurrent_spending_never_overdraws_the_account(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Two executions and a restore against one balance: still no overdraw."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    parked = _parked_transfer(client, session, payment_provider, account["account_number"])

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    assert stored is not None
    _drain(session, stored.id, 2_000_000)
    first = _pending_cycle(session, stored, 1_200_000, period="2026-11-01T09:00:00")
    second = _pending_cycle(session, stored, 1_200_000, period="2026-10-01T09:00:00")
    assert _balance(client, bvn_user) == 2_400_000

    results, errors = _in_threads(
        [
            _execute_in_new_session(first),
            _execute_in_new_session(second),
            _decide_in_new_session(parked.id, "ceo"),
        ]
    )
    assert errors == [None, None, None], errors

    balance = _balance(client, bvn_user)
    assert balance >= 0

    session.expire_all()
    succeeded = session.scalars(
        sa.select(Transfer).where(Transfer.status == "success")
    ).all()
    # Whatever won, the money that left is exactly the money that was booked out.
    assert 2_400_000 - balance == sum(t.amount_minor for t in succeeded)
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# retries reserve before they send
# --------------------------------------------------------------------------


def test_a_retry_does_not_send_money_the_account_no_longer_holds(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A failed attempt returned its funds. If they are gone, the retry must not send."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    payment_provider.fail_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="retry-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.reversal_transaction_id is not None
    assert _balance(client, bvn_user) == 2_000_000
    calls_before = len(payment_provider.initiate_calls)

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    assert stored is not None
    _drain(session, stored.id, 2_000_000)

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()

    # No provider call, no second commitment, and the reason is recorded.
    assert len(payment_provider.initiate_calls) == calls_before
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert "not available" in (transfer.last_error or "")
    assert transfer.status.value in ("pending", "processing")
    assert _balance(client, bvn_user) == 0
    assert _balance(client, bvn_user) >= 0
    ledger.assert_book_balanced(session)


def test_a_retry_that_can_be_funded_reserves_again_and_is_audited(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Taking the funds back is a real posting, and it leaves a trace."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    payment_provider.fail_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="retry-2")

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    first_commitment = transfer.ledger_transaction_id
    assert first_commitment is not None
    assert _balance(client, bvn_user) == 2_000_000

    # Model a provider that never received the instruction, which is the only
    # situation in which dispatch may send the same reference again.
    payment_provider.transfers.pop(transfer.provider_reference, None)

    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status.value == "success"
    # A new commitment, distinct from the one the reversal returned.
    assert transfer.ledger_transaction_id is not None
    assert transfer.ledger_transaction_id != first_commitment
    assert _balance(client, bvn_user) == 0

    audit_row = session.scalar(
        sa.select(AuditLog).where(AuditLog.action == "transfer.reserved_again")
    )
    assert audit_row is not None
    assert audit_row.detail["attempt"] == 2
    assert audit_row.detail["previous_reversal_transaction_id"]

    commits = session.scalars(
        sa.select(sa.func.count())
        .select_from(Transfer)
        .where(Transfer.provider_reference == transfer.provider_reference)
    ).all()
    assert commits == [1]
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# No database lock is held across a provider call
# --------------------------------------------------------------------------


class _LockProbe:
    """Reports whether the account row is locked while a provider call is running.

    The fake provider is wrapped so that, at the moment a transfer is initiated, a
    separate connection tries to take the account row with ``NOWAIT``. If that
    succeeds the lock is free, which is the requirement: a network call must never
    be made while holding it, or the reversal webhook for the same account queues
    behind it.
    """

    def __init__(self, inner, account_ledger_id):
        self.inner = inner
        self.account_ledger_id = account_ledger_id
        self.lock_free: list[bool] = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def initiate_transfer(self, **kwargs):
        probe = get_session_factory()()
        try:
            probe.execute(
                sa.text(
                    "SELECT id FROM ledger_accounts WHERE id = :id FOR UPDATE NOWAIT"
                ),
                {"id": self.account_ledger_id},
            )
            self.lock_free.append(True)
        except sa.exc.OperationalError:
            self.lock_free.append(False)
        finally:
            probe.rollback()
            probe.close()
        return self.inner.initiate_transfer(**kwargs)


def test_no_account_lock_is_held_while_the_provider_is_called(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The reservation is committed before the network call, not after it."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    cycle = _pending_cycle(session, stored, 1_000_000, period="2026-12-01T09:00:00")
    probe = _LockProbe(payment_provider, str(stored.ledger_account_id))

    report = execution_service.execute_cycle(session, cycle, provider=probe)

    assert report.status is PayCycleStatus.COMPLETED, report.failure_reason
    assert probe.lock_free == [True], "the account lock was held across the provider call"


def test_no_account_lock_is_held_while_a_retry_is_sent(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A retry re-takes the funds under the lock, then lets go before sending."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    payment_provider.fail_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="probe-1")

    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.reversal_transaction_id is not None
    # The provider has no record of the reference, so a resend is safe and allowed.
    payment_provider.transfers.pop(transfer.provider_reference, None)

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    probe = _LockProbe(payment_provider, str(stored.ledger_account_id))

    transfer_service.dispatch(session, transfer, provider=probe)

    assert probe.lock_free == [True], "the account lock was held across the retry's send"
    session.expire_all()
    assert session.scalar(sa.select(Transfer)).status is TransferStatus.SUCCESS


# --------------------------------------------------------------------------
# retry activity against a decision or a late-success webhook
# --------------------------------------------------------------------------


def _retry_in_new_session(transfer_id: uuid.UUID):
    """Retry one transfer in its own session, the way the scheduler would."""

    def call():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            transfer = db.get(Transfer, transfer_id)
            assert transfer is not None
            transfer_service.dispatch(db, transfer)
            db.commit()
            return transfer.status.value
        finally:
            db.close()

    return call


def _failed_once_transfer(client, session, provider, account_number, *, amount=2_000_000):
    """A payout that failed, returned its funds, and is waiting for another attempt."""
    provider.fail_next = 1
    fund_salary(client, account_number, amount_kobo=amount, reference="retry-1")
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.reversal_transaction_id is not None
    assert transfer.status is TransferStatus.PENDING
    return transfer


def test_a_retry_takes_the_transfer_lock_before_the_account_lock(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """The documented order is transfer, then collection account. Prove it here.

    Taking them the other way round is what a reconciliation decision does in
    reverse, and two transactions that disagree about the order can deadlock. An
    ordering assertion is the only way to pin the order itself rather than its
    happy-path outcome.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])

    order: list[str] = []
    real_lock_transfer = transfer_service.lock_transfer
    real_lock_account = ledger.lock_account

    def spy_transfer(db, row):
        order.append("transfer")
        return real_lock_transfer(db, row)

    def spy_account(db, account_id):
        order.append("account")
        return real_lock_account(db, account_id)

    monkeypatch.setattr(transfer_service, "lock_transfer", spy_transfer)
    monkeypatch.setattr(ledger, "lock_account", spy_account)

    # The reservation itself is where the order is decided, so it is called on its
    # own: going through dispatch() would hide an inversion behind the lock that
    # dispatch takes first.
    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    assert cycle is not None
    outcome = transfer_service._reserve_for_retry(session, transfer, cycle)
    session.commit()

    assert outcome == "reserved", outcome
    assert order == ["transfer", "account"], order


def test_a_retry_and_a_decision_on_the_same_transfer_do_not_deadlock(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The two paths that both want this transfer and then its account, at once."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    parked = _parked_transfer(client, session, payment_provider, account["account_number"])
    assert parked.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _balance(client, bvn_user) == 2_000_000

    results, errors = _in_threads(
        [
            _decide_in_new_session(parked.id, "lead-engineer"),
            _retry_in_new_session(parked.id),
        ]
    )
    # A deadlock would surface here as a database error, not as a wrong number.
    assert errors == [None, None], errors

    session.expire_all()
    settled = session.get(Transfer, parked.id)
    assert settled is not None
    assert settled.status is TransferStatus.SUCCESS, (settled.status, results)

    # Exactly one debit stands against the account: the payout is booked once, not
    # once by the decision and again by the retry.
    assert _balance(client, bvn_user) == 0
    ledger.assert_book_balanced(session)
    assert settled.reversal_transaction_id is None


def test_a_parked_transfer_is_never_dispatched_from_a_stale_copy(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A caller holding an out-of-date row cannot send a transfer that is parked."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    transfer_id = transfer.id

    # The caller's copy says "pending, retryable".
    assert transfer.status is TransferStatus.PENDING

    # Another transaction parks it, the way a late-success webhook does.
    other = get_session_factory()()
    try:
        row = other.get(Transfer, transfer_id)
        assert row is not None
        other.refresh(row, with_for_update=True)
        transfer_service.park_late_commitment(other, row)
        other.commit()
    finally:
        other.close()

    calls_before = len(payment_provider.initiate_calls)
    transfer_service.dispatch(session, transfer)
    session.commit()

    assert len(payment_provider.initiate_calls) == calls_before, "a parked transfer was sent"
    session.expire_all()
    still_parked = session.get(Transfer, transfer_id)
    assert still_parked is not None
    assert still_parked.status is TransferStatus.RECONCILIATION_REQUIRED
    # Parked means the funds are back on the account and nothing is held.
    assert _balance(client, bvn_user) == 2_000_000
    ledger.assert_book_balanced(session)


def test_a_parked_transfer_is_not_due_for_a_retry(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The scheduler's own query must not offer a parked transfer to a worker."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    parked = _parked_transfer(client, session, payment_provider, account["account_number"])
    session.expire_all()
    due = transfer_service.due_transfers(session)
    assert parked.id not in [row.id for row in due]


def test_a_retry_racing_a_late_success_webhook_never_double_reserves(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A retry and a late success for the same payout, released together.

    Whatever the interleaving, one of two things must hold: the payout is booked
    once with the funds held, or it is parked with the funds back on the account.
    A live reservation *and* a parked transfer would mean the money is counted
    twice, and that is what this asserts cannot happen.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    transfer_id = transfer.id

    # The provider's answer for this reference is now "success", so a retry that
    # does go out is answered with success rather than being refused.
    payment_provider.settle(reference, TransferOutcome.SUCCESS)

    def webhook():
        signed_paystack_webhook(
            client,
            {"event": "transfer.success", "data": {"id": 5001, "reference": reference}},
        )
        return "webhook"

    results, errors = _in_threads([_retry_in_new_session(transfer_id), webhook])
    assert errors == [None, None], errors

    session.expire_all()
    settled = session.get(Transfer, transfer_id)
    assert settled is not None
    balance = _balance(client, bvn_user)
    assert balance >= 0
    ledger.assert_book_balanced(session)

    if settled.status is TransferStatus.RECONCILIATION_REQUIRED:
        # Parked: nothing is held, so the whole salary is still on the account.
        assert balance == 2_000_000, (balance, results)
    else:
        assert settled.status is TransferStatus.SUCCESS, (settled.status, results)
        assert balance == 0, (balance, results)
        assert settled.reversal_transaction_id is None
