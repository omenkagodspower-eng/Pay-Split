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
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from app.db.session import get_session_factory
from app.models.beneficiary import Beneficiary
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    PayCycleStatus,
    TransactionKind,
    TransferStatus,
)
from app.models.ops import AuditLog
from app.providers.base import TransferOutcome, TransferResult
from app.providers.paystack import PaystackProvider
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
            report = execution_service.execute_cycle(db, cycle_id, fence=execution_service.NO_FENCE)
            db.commit()
            return report.status
        finally:
            db.close()

    return call


_CYCLE_BUSY = "pay cycle is being processed by another worker"


def _execute_allowing_a_busy_cycle(cycle_id: uuid.UUID):
    """Run one cycle, treating the documented "another worker has it" refusal as an outcome.

    ``claim_cycle`` takes the cycle row with ``FOR UPDATE SKIP LOCKED``, so when a
    decision holds that row the scheduler is supposed to see nothing and step aside
    rather than queue behind it. Reporting "cycle busy" is that contract working, and
    a test that called it a failure would be asserting the scheduler must never meet
    a decision, which is not what the locking promises.

    Only that exact refusal is converted. A deadlock, a serialisation failure, a lock
    timeout or any other application error is re-raised, so it still reaches the
    caller as a failure instead of being absorbed here.
    """
    execute = _execute_in_new_session(cycle_id)

    def call():
        try:
            return execute()
        except Exception as exc:  # noqa: BLE001 - narrowed below
            if exc.__class__.__name__ == "Conflict" and _CYCLE_BUSY in str(exc):
                return "cycle busy"
            raise

    return call


class _Refused(Exception):
    """A decision that lost the race and was correctly refused for lack of funds."""


def _decide_allowing_refusal(transfer_id: uuid.UUID, operator: str):
    """A decision that may legitimately be refused when another spender won.

    Under contention the financially valid answer for the loser is a refusal, not a
    successful posting. A test that treated that refusal as a failure would be
    asserting that the race has one fixed winner.
    """
    decide = _decide_in_new_session(transfer_id, operator)

    def call():
        try:
            return decide()
        except Exception as exc:  # noqa: BLE001 - narrowed below
            if exc.__class__.__name__ == "Conflict":
                return "refused"
            raise _Refused(str(exc)) from exc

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
            _decide_allowing_refusal(parked.id, "lead-engineer"),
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
            _decide_allowing_refusal(parked.id, "ceo"),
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

    def __init__(self, inner, account_ledger_id, transfer_id, cycle_id=None):
        self.inner = inner
        self.account_ledger_id = account_ledger_id
        self.transfer_id = transfer_id
        self.cycle_id = cycle_id
        self.lock_free: list[bool] = []
        self.transfer_lock_free: list[bool] = []
        self.cycle_lock_free: list[bool] = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _take(self, table, identifier):
        probe = get_session_factory()()
        try:
            probe.execute(
                sa.text(f"SELECT id FROM {table} WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": identifier},
            )
            return True
        except sa.exc.OperationalError:
            return False
        finally:
            probe.rollback()
            probe.close()

    def initiate_transfer(self, **kwargs):
        # All three rows, not just the account: the release of the whole lock chain is
        # what the send depends on, and a probe that checked one row would pass while
        # the cycle or the transfer was still held.
        self.lock_free.append(self._take("ledger_accounts", self.account_ledger_id))
        if self.transfer_id is not None:
            self.transfer_lock_free.append(self._take("transfers", self.transfer_id))
        if self.cycle_id is not None:
            self.cycle_lock_free.append(self._take("pay_cycles", self.cycle_id))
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
    # The transfer row does not exist until execution creates it, so only the
    # account row can be probed here; the retry test probes both.
    probe = _LockProbe(payment_provider, str(stored.ledger_account_id), None, str(cycle))

    report = execution_service.execute_cycle(
        session, cycle, provider=probe, fence=execution_service.NO_FENCE
    )

    assert report.status is PayCycleStatus.COMPLETED, report.failure_reason
    assert probe.lock_free == [True], "the account lock was held across the provider call"
    assert probe.cycle_lock_free == [True], "the cycle lock was held across the provider call"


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
    probe = _LockProbe(
        payment_provider,
        str(stored.ledger_account_id),
        str(transfer.id),
        str(transfer.pay_cycle_id),
    )

    transfer_service.dispatch(session, transfer, provider=probe)

    assert probe.lock_free == [True], "the account lock was held across the retry's send"
    assert probe.transfer_lock_free == [True], "the transfer lock was held across the send"
    assert probe.cycle_lock_free == [True], "the cycle lock was held across the send"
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


# --------------------------------------------------------------------------
# the global lock order: cycle, transfer, collection account, wallet
# --------------------------------------------------------------------------


def _credit(session, account_id: uuid.UUID, amount_minor: int) -> None:
    """Put money back into the collection account, for a cycle that runs twice."""
    account = session.get(collection_service.CollectionAccount, account_id)
    assert account is not None
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    ledger.post_transaction(
        session,
        kind=TransactionKind.ADJUSTMENT,
        reference=f"credit:{uuid.uuid4()}",
        idempotency_key=f"credit:{uuid.uuid4()}",
        description="unrelated inflow",
        postings=[
            ledger.Posting(
                account_id=collection_service.collection_ledger_account_id(account),
                direction=EntryDirection.CREDIT,
                amount_minor=amount_minor,
                memo="unrelated inflow",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.DEBIT,
                amount_minor=amount_minor,
                memo="unrelated inflow",
            ),
        ],
    )
    session.commit()


def test_execution_takes_the_cycle_then_the_transfer_then_the_account(
    client, bvn_user, session, make_beneficiary, monkeypatch
):
    """A re-run of a cycle that already has payouts must not invert the order.

    This is the case the audit called out: execution that locks an existing transfer
    *after* the account, while a retry or a decision takes the transfer first. Here
    the cycle is run twice, so its transfers already exist, and the acquisitions are
    recorded to prove the order.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    cycle_id = _pending_cycle(session, session.get(
        collection_service.CollectionAccount, uuid.UUID(account["id"])
    ), 2_000_000, period="2026-12-05T09:00:00")

    from app.models.collection import CollectionAccount

    stored = session.get(CollectionAccount, uuid.UUID(account["id"]))
    assert stored is not None

    execution_service.execute_cycle(session, cycle_id, fence=execution_service.NO_FENCE)
    session.commit()

    session.expire_all()
    assert session.scalars(sa.select(Transfer)).all(), "the first run created the payouts"
    cycle = session.get(PayCycle, cycle_id)
    assert cycle is not None
    cycle.status = PayCycleStatus.PENDING
    session.commit()
    _credit(session, stored.id, 2_000_000)

    order: list[str] = []
    real_claim = execution_service.claim_cycle
    real_transfers_lock = transfer_service.lock_transfers_for_cycle
    real_account_lock = ledger.lock_account

    def spy_claim(db, cid):
        order.append("cycle")
        return real_claim(db, cid)

    def spy_transfers(db, cyc, keys):
        locked = real_transfers_lock(db, cyc, keys)
        if locked:
            order.append("transfer")
        return locked

    def spy_account(db, aid):
        order.append("account")
        return real_account_lock(db, aid)

    monkeypatch.setattr(execution_service, "claim_cycle", spy_claim)
    monkeypatch.setattr(transfer_service, "lock_transfers_for_cycle", spy_transfers)
    monkeypatch.setattr(ledger, "lock_account", spy_account)

    execution_service.execute_cycle(session, cycle_id, fence=execution_service.NO_FENCE)
    session.commit()

    assert order[:3] == ["cycle", "transfer", "account"], order
    # And nowhere in the run may the account be taken before a transfer.
    if "transfer" in order:
        assert order.index("transfer") < order.index("account"), order


def test_a_decision_and_an_execution_of_one_cycle_do_not_deadlock(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The pair the audit identified as a real deadlock, run at the same time.

    A decision took transfer, then account, then wrote the cycle status; execution
    took cycle, then account. With the cycle made runnable again, as recovery does,
    those two orders close a loop. Both now take the cycle first, so the loop is gone.

    What that guarantees is no deadlock, not a fixed winner. ``claim_cycle`` uses
    ``FOR UPDATE SKIP LOCKED``, so when the decision holds the cycle the scheduler
    steps aside with a documented ``Conflict`` instead of waiting. Both answers are
    accepted here; a deadlock, a lock timeout or any other error is not, because
    those are re-raised rather than converted.
    """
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
    _credit(session, stored.id, 2_000_000)

    session.expire_all()
    cycle = session.get(PayCycle, parked.pay_cycle_id)
    assert cycle is not None
    cycle.status = PayCycleStatus.PENDING
    session.commit()

    results, errors = _in_threads(
        [
            _decide_allowing_refusal(parked.id, "ceo"),
            _execute_allowing_a_busy_cycle(parked.pay_cycle_id),
        ]
    )

    # 1. Both workers finished inside the join timeout. A hung thread leaves its slot
    # empty, so this is also the "nothing waited forever on a lock" check.
    assert all(result is not None for result in results), (
        f"a worker did not finish within its timeout: {results}"
    )
    # 2 and 6. Neither worker died. The decision converts only its own documented
    # refusal, and the execution converts only the busy-cycle Conflict, so a deadlock,
    # a lock timeout or an application error still arrives here as a failure.
    assert errors == [None, None], errors
    # 3. The decision restored the commitment or was refused for lack of funds; the
    # execution ran the cycle or stepped aside because the decision held it.
    assert results[0] in {"restored", "refused"}, results
    assert results[1] == "cycle busy" or isinstance(results[1], PayCycleStatus), results

    # 5. Whatever the interleaving, the books and the transfer are in one of exactly
    # two coherent states, and never halfway between them.
    session.expire_all()
    ledger.assert_book_balanced(session)
    assert _balance(client, bvn_user) >= 0

    settled = session.get(Transfer, parked.id)
    assert settled is not None
    if results[0] == "restored":
        assert settled.status is TransferStatus.SUCCESS, settled.status
        assert settled.ledger_transaction_id is not None
        assert settled.reversal_transaction_id is None, "a restore must consume the reversal"
        resolution = (settled.reconciliation_detail or {}).get("resolution") or {}
        assert resolution.get("decision") == "commitment_restored", resolution
        assert resolution.get("reversal_transaction_id") is not None
    else:
        assert settled.status is TransferStatus.RECONCILIATION_REQUIRED, settled.status
        assert settled.ledger_transaction_id is None, "a refusal must not post a commitment"
        assert settled.reversal_transaction_id is not None, "a refusal must leave the reversal"
        assert not (settled.reconciliation_detail or {}).get("resolution")


def test_a_stale_provider_result_cannot_overwrite_a_parked_transfer(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A result fetched before the park must not erase the park.

    The copy here is loaded by a second session and never refreshed: exactly what a
    worker holds when its provider call was in flight while a late-success webhook
    parked the same transfer.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    # The copy a worker would be holding: loaded before the webhook below parks it.
    assert transfer.status is TransferStatus.PENDING
    assert transfer.reversal_transaction_id is not None
    reference = transfer.provider_reference

    payment_provider.settle(reference, TransferOutcome.FAILED)
    signed_paystack_webhook(
        client, {"event": "transfer.failed", "data": {"id": 4301, "reference": reference}}
    )
    payment_provider.settle(reference, TransferOutcome.SUCCESS)
    signed_paystack_webhook(
        client, {"event": "transfer.success", "data": {"id": 4302, "reference": reference}}
    )

    parked_row = get_session_factory()()
    try:
        parked = parked_row.get(Transfer, transfer.id)
        assert parked is not None
        assert parked.status is TransferStatus.RECONCILIATION_REQUIRED
        detail_before = dict(parked.reconciliation_detail or {})
    finally:
        parked_row.close()

    # The in-memory copy still says "pending". Applying its result must not win.
    assert transfer.status is TransferStatus.PENDING
    transfer_service.apply_result(
        session,
        transfer,
        TransferResult(
            outcome=TransferOutcome.FAILED,
            provider_reference=reference,
            message="stale failure that must not win",
        ),
    )
    session.commit()

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.status is TransferStatus.RECONCILIATION_REQUIRED
    assert after.reconciliation_detail == detail_before
    ledger.assert_book_balanced(session)


class _BlockingProvider:
    """Wraps the fake so a provider call can be held open while a second worker runs."""

    def __init__(self, inner, release: threading.Event):
        self.inner = inner
        self.release = release

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def initiate_transfer(self, **kwargs):
        self.release.wait(timeout=10)
        return self.inner.initiate_transfer(**kwargs)


def test_two_workers_cannot_both_send_the_same_payout(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The row lock is released before the network call, so the claim covers that gap.

    Both workers see the same due transfer. One wins the durable claim and its call
    is held open; the other must find the claim and send nothing.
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
    # The failed first attempt is already in the log: count only what the race adds.
    baseline = len(
        [call for call in payment_provider.initiate_calls if call["reference"] == reference]
    )

    release = threading.Event()

    def retry():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            fresh = db.get(Transfer, transfer.id)
            assert fresh is not None
            transfer_service.dispatch(
                db, fresh, provider=_BlockingProvider(payment_provider, release)
            )
            db.commit()
            return fresh.status.value
        finally:
            db.close()

    timer = threading.Timer(1.5, release.set)
    timer.start()
    try:
        results, errors = _in_threads([retry, retry])
    finally:
        timer.cancel()
        release.set()

    assert errors == [None, None], errors
    calls = [call for call in payment_provider.initiate_calls if call["reference"] == reference]
    assert len(calls) - baseline == 1, calls
    assert len(results) == 2


def test_a_transfer_under_a_live_claim_is_not_due(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The scheduler must not pick up a transfer another worker is sending."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])

    transfer.next_attempt_at = None
    transfer.dispatch_claimed_at = datetime.now(UTC)
    transfer.dispatch_claimed_by = "worker-a"
    session.commit()

    due = {row.id for row in transfer_service.due_transfers(session)}
    assert transfer.id not in due

    transfer.dispatch_claimed_at = datetime.now(UTC) - timedelta(hours=1)
    session.commit()

    due = {row.id for row in transfer_service.due_transfers(session)}
    assert transfer.id in due, "an expired claim must make the transfer dispatchable again"


def test_a_webhook_refreshes_the_cycle_while_another_worker_holds_it(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The status update is owed by the webhook, so it waits instead of being skipped.

    ``claim_cycle`` uses SKIP LOCKED: when another worker held the cycle it returned
    nothing and the refresh vanished, leaving a settled payout on a cycle that still
    read "partial".
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    payment_provider.unknown_next = 1
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="wh-hold-1")
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.status is TransferStatus.PROCESSING
    cycle_id = transfer.pay_cycle_id
    assert cycle_id is not None
    assert session.get(PayCycle, cycle_id).status is PayCycleStatus.PARTIAL

    release = threading.Event()
    holding = threading.Event()

    def hold_cycle():
        holder = get_session_factory()()
        try:
            holder.execute(
                sa.text("SELECT id FROM pay_cycles WHERE id = :id FOR UPDATE"),
                {"id": str(cycle_id)},
            )
            holding.set()
            release.wait(timeout=15)
            holder.rollback()
        finally:
            holder.close()

    holder_thread = threading.Thread(target=hold_cycle)
    holder_thread.start()
    assert holding.wait(timeout=10), "the holder never took the cycle lock"

    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)
    timer = threading.Timer(1.5, release.set)
    timer.start()
    started = time.monotonic()
    try:
        signed_paystack_webhook(
            client,
            {
                "event": "transfer.success",
                "data": {"id": 4200, "reference": transfer.provider_reference},
            },
        )
        waited = time.monotonic() - started
    finally:
        timer.cancel()
        release.set()
        holder_thread.join(timeout=15)

    # It must have waited for the cycle, not skipped it: a skipped refresh returns
    # in milliseconds and leaves the status behind.
    assert waited >= 1.0, f"the webhook did not wait for the cycle lock: {waited:.2f}s"

    session.expire_all()
    assert session.get(PayCycle, cycle_id).status is PayCycleStatus.COMPLETED
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# the dispatch claim: ownership, expiry and recovery
# --------------------------------------------------------------------------


def _claim_in_new_session(transfer_id: uuid.UUID):
    """Claim a transfer the way a worker would, and keep the token."""

    def call():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            transfer = db.get(Transfer, transfer_id)
            assert transfer is not None
            token = transfer_service._claim_dispatch(db, transfer)
            db.commit()
            return token
        finally:
            db.close()

    return call


def _take_over_claim(session, transfer_id: uuid.UUID) -> str:
    """Expire a claim and take it over as one step, under the row lock.

    Doing this as two transactions leaves a window in which the original worker's
    heartbeat renews the timestamp it still holds the token for; the takeover then
    finds a live claim and the test fails for a reason that has nothing to do with the
    behaviour under test. Holding the row lock across the expiry and the claim closes
    that window: the heartbeat's UPDATE waits for the lock, and when it runs the token
    belongs to the new worker, so it matches no row and the old worker learns it lost.
    """
    session.execute(
        sa.update(Transfer)
        .where(Transfer.id == transfer_id)
        .values(dispatch_claimed_at=datetime.now(UTC) - timedelta(hours=1))
    )
    locked = session.get(Transfer, transfer_id, with_for_update=True)
    assert locked is not None
    token = transfer_service._claim_dispatch(session, locked)
    session.commit()
    assert token is not None, "the takeover found a live claim it had just expired"
    return token


class _ObservedLease:
    """A lease factory that records every lease and signals when one loses its claim.

    Waiting on that signal is what makes a takeover test deterministic: the worker's
    own heartbeat reports the loss, instead of the test guessing how long it takes.
    """

    def __init__(self) -> None:
        self.instances: list = []
        self._real = transfer_service.DispatchLease

    def __call__(self, *args, **kwargs):
        outer = self
        real = self._real

        class _Lease(real):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                self.lost_seen = threading.Event()
                outer.instances.append(self)

            def _beat(self) -> None:
                super()._beat()
                if self.lost:
                    self.lost_seen.set()

        return _Lease(*args, **kwargs)

    def lost(self) -> threading.Event:
        assert self.instances, "no lease was ever created"
        return self.instances[0].lost_seen


def _expire_claim(session, transfer_id: uuid.UUID) -> None:
    """Age a claim past its lease, as a worker that died would."""
    session.execute(
        sa.update(Transfer)
        .where(Transfer.id == transfer_id)
        .values(dispatch_claimed_at=datetime.now(UTC) - timedelta(hours=1))
    )
    session.commit()


def test_an_expired_worker_cannot_release_another_workers_claim(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Only the token's owner may clear a claim.

    The first worker's lease runs out while it is still thinking. A second worker
    takes over. The first worker then finishes and tries to release "its" claim: it
    must not clear the claim the second worker is relying on, because that would let
    a third worker send the same payout a third time.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])

    first_token = _claim_in_new_session(transfer.id)()
    assert first_token is not None

    _expire_claim(session, transfer.id)
    second_token = _claim_in_new_session(transfer.id)()
    assert second_token is not None and second_token != first_token

    # The expired worker comes back and tries to release the claim it once held.
    released = transfer_service._release_dispatch(session, transfer, first_token)
    session.commit()
    assert released is False

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.dispatch_claim_token == second_token
    assert after.dispatch_claimed_at is not None


def test_a_provider_answer_after_claim_expiry_cannot_overwrite_a_newer_attempt(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A late answer belongs to an attempt that no longer owns the row.

    The claim expired, another worker took over and advanced the attempt. When the
    first worker's answer finally arrives it must be refused, not written over the
    newer attempt's state.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    old_attempt = transfer.attempts

    # A newer worker has taken over and moved the row on.
    session.execute(
        sa.update(Transfer)
        .where(Transfer.id == transfer.id)
        .values(attempts=old_attempt + 1, status=TransferStatus.PROCESSING)
    )
    session.commit()
    session.expire_all()
    stale = session.get(Transfer, transfer.id)
    assert stale is not None

    transfer_service.apply_result(
        session,
        stale,
        TransferResult(
            outcome=TransferOutcome.SUCCESS,
            provider_reference=stale.provider_reference,
            message="late answer from the expired attempt",
        ),
        expected_attempt=old_attempt,
    )
    session.commit()

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.attempts == old_attempt + 1
    assert after.status is TransferStatus.PROCESSING, after.status
    assert after.reversal_transaction_id is not None


def test_a_long_running_provider_request_holds_the_claim(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """While one worker's call is in flight, a second worker must not send.

    The row lock is released before the network call on purpose, so the claim is the
    only thing standing between a slow provider and a duplicate payout attempt.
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
    baseline = len([c for c in payment_provider.initiate_calls if c["reference"] == reference])
    # The provider's own record for this reference, so the retry gets an answer
    # rather than the cached failure of the first attempt.
    payment_provider.settle(reference, TransferOutcome.SUCCESS)

    entered = threading.Event()
    release = threading.Event()

    class _SlowProvider:
        """Stands in for a provider that takes its time."""

        def __init__(self, inner):
            self.inner = inner

        def initiate_transfer(self, **kwargs):
            entered.set()
            assert release.wait(timeout=20), "the test never released the provider"
            return self.inner.initiate_transfer(**kwargs)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    slow = _SlowProvider(payment_provider)

    def send():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
            row = db.get(Transfer, transfer.id)
            transfer_service.dispatch(db, row, provider=slow)
            db.commit()
            return "sent"
        finally:
            db.close()

    first = threading.Thread(target=send)
    first.start()
    assert entered.wait(timeout=20), "the first worker never reached the provider"

    # The first call is still in flight and the row lock is already released.
    second = send()
    assert second == "sent"

    release.set()
    first.join(timeout=30)

    calls = [c for c in payment_provider.initiate_calls if c["reference"] == reference]
    assert len(calls) - baseline == 1, calls

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.status is TransferStatus.SUCCESS
    assert after.dispatch_claim_token is None


def test_a_duplicate_reference_is_verified_instead_of_resent(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A duplicate-reference answer is an unknown outcome, not a failure.

    The provider refused our reference because it has seen it before. The payout may
    already have moved, so the code must keep the reservation, report the outcome as
    unknown, and settle by verifying the original rather than sending again.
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
    baseline = len([c for c in payment_provider.initiate_calls if c["reference"] == reference])

    original = payment_provider.initiate_transfer

    def duplicate(*, recipient_code, amount_minor, reference, reason):
        # What Paystack does with a reference it has already seen.
        payment_provider.initiate_calls.append(
            {"recipient_code": recipient_code, "amount_minor": amount_minor,
             "reference": reference, "reason": reason}
        )
        return TransferResult(
            outcome=TransferOutcome.UNKNOWN,
            provider_reference=reference,
            message="duplicate reference, outcome unverified: Reference already exists",
        )

    payment_provider.initiate_transfer = duplicate
    try:
        db = get_session_factory()()
        try:
            row = db.get(Transfer, transfer.id)
            transfer_service.dispatch(db, row, provider=payment_provider)
            db.commit()
        finally:
            db.close()
    finally:
        payment_provider.initiate_transfer = original

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    # Not failed, and the money is still reserved rather than returned.
    assert after.status is TransferStatus.PROCESSING, after.status
    assert after.reversal_transaction_id is None

    # The original transfer is then established by verification, not by sending again.
    payment_provider.settle(reference, TransferOutcome.SUCCESS)
    db = get_session_factory()()
    try:
        row = db.get(Transfer, transfer.id)
        transfer_service.dispatch(db, row, provider=payment_provider)
        db.commit()
    finally:
        db.close()

    session.expire_all()
    settled = session.get(Transfer, transfer.id)
    assert settled is not None
    assert settled.status is TransferStatus.SUCCESS
    assert payment_provider.verify_calls.count(reference) >= 1
    calls = [c for c in payment_provider.initiate_calls if c["reference"] == reference]
    assert len(calls) - baseline == 1, calls
    ledger.assert_book_balanced(session)


class _SleepingProvider:
    """A provider that takes longer than the lease, on purpose."""

    def __init__(self, inner, seconds: float):
        self.inner = inner
        self.seconds = seconds
        self.calls: list[str] = []
        self.entered = threading.Event()

    def initiate_transfer(self, **kwargs):
        self.calls.append(kwargs["reference"])
        self.entered.set()
        time.sleep(self.seconds)
        return self.inner.initiate_transfer(**kwargs)

    def verify_transfer(self, reference):
        return self.inner.verify_transfer(reference)


def test_a_call_longer_than_the_lease_keeps_its_claim(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """The lease must expire because a worker died, not because it was slow.

    With a one-second lease and a two-and-a-half-second call, a second worker
    arriving after the original lease would have taken over had the claim simply
    aged. The heartbeat renews it, so the second worker sends nothing.
    """
    from app.core.config import get_settings

    account = _account(client, bvn_user)
    make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": make_beneficiary(bvn_user)["id"],
          "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)

    monkeypatch.setattr(get_settings(), "transfer_dispatch_lease_seconds", 1)
    provider = _SleepingProvider(payment_provider, 2.5)

    def worker():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
            held = db.get(Transfer, transfer.id)
            transfer_service.dispatch(db, held, provider=provider)
            db.commit()
            return held.status.value
        finally:
            db.close()

    first = threading.Thread(target=worker)
    first.start()
    assert provider.entered.wait(timeout=10), "the provider call never started"

    # Past the original lease, while the first call is still in flight.
    time.sleep(1.6)
    second_status = worker()
    first.join(timeout=20)

    assert len(provider.calls) == 1, provider.calls
    assert second_status in {"pending", "processing"}, second_status

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after.status is TransferStatus.SUCCESS


def test_a_claim_taken_over_cannot_apply_its_old_answer(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The token, not the attempt number, decides ownership.

    A takeover that has not yet advanced the attempt is exactly the case the
    attempt guard cannot see, so the answer of the worker that lost its claim must
    be refused by the token alone.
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

    worker_a = get_session_factory()()
    try:
        mine = worker_a.get(Transfer, transfer.id)
        token_a = transfer_service._claim_dispatch(worker_a, mine)
        assert token_a is not None
        worker_a.commit()

        # A's lease expires and B takes the claim over. Attempts do not move.
        mine.dispatch_claimed_at = datetime.now(UTC) - timedelta(hours=1)
        worker_a.commit()

        worker_b = get_session_factory()()
        try:
            theirs = worker_b.get(Transfer, transfer.id)
            token_b = transfer_service._claim_dispatch(worker_b, theirs)
            assert token_b is not None and token_b != token_a
            worker_b.commit()
        finally:
            worker_b.close()

        # A's answer arrives late and must change nothing.
        session.expire_all()
        stale = session.get(Transfer, transfer.id)
        applied = transfer_service.apply_result(
            session,
            stale,
            TransferResult(
                outcome=TransferOutcome.SUCCESS,
                provider_reference=reference,
                message="late answer from the superseded claim",
            ),
            expected_token=token_a,
        )
        session.commit()
        assert applied.status is TransferStatus.PENDING

        session.expire_all()
        after = session.get(Transfer, transfer.id)
        assert after.status is TransferStatus.PENDING
        assert after.reversal_transaction_id is not None
        assert after.dispatch_claim_token == token_b
    finally:
        worker_a.close()


def test_a_worker_that_crashes_mid_dispatch_is_recovered(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A claim left behind by a dead worker must expire, not strand the payout."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])

    token = _claim_in_new_session(transfer.id)()
    assert token is not None
    session.expire_all()
    claimed = session.get(Transfer, transfer.id)
    assert claimed is not None
    claimed.next_attempt_at = None
    session.commit()

    # A claim that is still live keeps the transfer out of the queue.
    due = {t.id for t in transfer_service.due_transfers(session)}
    assert transfer.id not in due

    # The worker is dead: no release, no answer. The lease expires and the next
    # worker picks it up.
    _expire_claim(session, transfer.id)
    due = {t.id for t in transfer_service.due_transfers(session)}
    assert transfer.id in due

    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)
    db = get_session_factory()()
    try:
        row = db.get(Transfer, transfer.id)
        transfer_service.dispatch(db, row, provider=payment_provider)
        db.commit()
    finally:
        db.close()

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.status is TransferStatus.SUCCESS
    assert after.dispatch_claim_token is None
    assert after.dispatch_claimed_at is None
    ledger.assert_book_balanced(session)


def test_a_heartbeat_that_cannot_reach_the_database_refuses_the_answer(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """An unconfirmed lease is a lost claim, not a held one.

    The provider call outlives the lease and every renewal fails, so the worker can
    never prove it still owns the transfer. It must discard its own answer: applying
    it would write over whatever the next worker has done in the meantime.
    """
    import app.db.session as db_session
    from app.core.config import get_settings

    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)

    monkeypatch.setattr(get_settings(), "transfer_dispatch_lease_seconds", 1)

    class _NoDatabase:
        """Every renewal attempt fails, as an unreachable database would."""

        def __call__(self, *args, **kwargs):
            raise RuntimeError("database unreachable")

    monkeypatch.setattr(db_session, "get_session_factory", _NoDatabase())

    provider = _SleepingProvider(payment_provider, 2.0)
    db = get_session_factory()()
    try:
        row = db.get(Transfer, transfer.id)
        transfer_service.dispatch(db, row, provider=provider)
        db.commit()
    finally:
        db.close()

    assert len(provider.calls) == 1, provider.calls
    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    # The answer was discarded, and the reservation is untouched rather than reversed.
    assert after.status is TransferStatus.PENDING, after.status
    assert after.reversal_transaction_id is None
    ledger.assert_book_balanced(session)


def test_a_worker_that_lost_its_claim_mid_send_discards_the_answer(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """A takeover during the call makes the first worker's answer worthless."""
    from app.core.config import get_settings

    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)
    monkeypatch.setattr(get_settings(), "transfer_dispatch_lease_seconds", 1)

    entered = threading.Event()
    release = threading.Event()

    class _HeldProvider:
        def __init__(self, inner):
            self.inner = inner

        def initiate_transfer(self, **kwargs):
            entered.set()
            assert release.wait(timeout=20)
            return self.inner.initiate_transfer(**kwargs)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def worker():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
            row = db.get(Transfer, transfer.id)
            transfer_service.dispatch(db, row, provider=_HeldProvider(payment_provider))
            db.commit()
        finally:
            db.close()

    lease = _ObservedLease()
    monkeypatch.setattr(transfer_service, "DispatchLease", lease)

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(timeout=15), "the provider call never started"

    # The claim is taken over while the first call is still open, atomically.
    token_b = _take_over_claim(session, transfer.id)

    # Wait for the first worker's own heartbeat to report the loss, rather than
    # sleeping for a guessed interval, then let its call return.
    assert lease.lost().wait(timeout=15), "the first worker never noticed it lost the claim"
    release.set()
    first.join(timeout=20)

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.dispatch_claim_token == token_b
    assert after.status is not TransferStatus.SUCCESS, "the superseded answer was applied"


def test_a_superseded_worker_cannot_apply_a_verification(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """The verify branch is as strict as the send branch.

    A verification answer is a provider result like any other: if the claim was taken
    over while it was in flight, the old worker applies nothing and releases nothing.
    """
    from app.core.config import get_settings

    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    payment_provider.settle(reference, TransferOutcome.SUCCESS)

    # An unknown outcome leaves the transfer processing, so dispatch verifies.
    session.execute(
        sa.update(Transfer)
        .where(Transfer.id == transfer.id)
        .values(status=TransferStatus.PROCESSING)
    )
    session.commit()
    session.expire_all()
    monkeypatch.setattr(get_settings(), "transfer_dispatch_lease_seconds", 1)

    entered = threading.Event()
    release = threading.Event()

    class _HeldVerify:
        def __init__(self, inner):
            self.inner = inner

        def verify_transfer(self, ref):
            entered.set()
            assert release.wait(timeout=20)
            return self.inner.verify_transfer(ref)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def worker():
        db = get_session_factory()()
        try:
            db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
            row = db.get(Transfer, transfer.id)
            transfer_service.dispatch(db, row, provider=_HeldVerify(payment_provider))
            db.commit()
        finally:
            db.close()

    lease = _ObservedLease()
    monkeypatch.setattr(transfer_service, "DispatchLease", lease)

    first = threading.Thread(target=worker)
    first.start()
    assert entered.wait(timeout=15), "the verification never started"

    token_b = _take_over_claim(session, transfer.id)
    assert lease.lost().wait(timeout=15), "the first worker never noticed it lost the claim"
    release.set()
    first.join(timeout=20)

    session.expire_all()
    after = session.get(Transfer, transfer.id)
    assert after is not None
    assert after.status is TransferStatus.PROCESSING, after.status
    assert after.dispatch_claim_token == token_b, "the superseded worker cleared a live claim"
    ledger.assert_book_balanced(session)


# --------------------------------------------------------------------------
# an inconclusive verification is never a failed transfer, and never leaves
# a claim behind
# --------------------------------------------------------------------------


def _processing_transfer(client, session, provider, account_number, *, amount=2_000_000):
    """A payout the provider accepted as pending: committed, still processing."""
    provider.pending_next = 1
    fund_salary(client, account_number, amount_kobo=amount, reference="pending-1")
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.status is TransferStatus.PROCESSING
    assert transfer.ledger_transaction_id is not None
    return transfer


class _RefusingPaystack:
    """The real Paystack adapter, wired to a transport that refuses verification.

    Driving the dispatch test through the adapter rather than a stub is the point:
    the defect being guarded against lived in the adapter's classification, so a stub
    that raises on its own would prove nothing about it.
    """

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message
        self.requests: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        return httpx.Response(self.status, json={"status": False, "message": self.message})

    def provider(self) -> PaystackProvider:
        return PaystackProvider(
            secret_key="unit-tests-only-not-a-key",
            base_url="https://api.paystack.test",
            webhook_secret="unit-tests-only-not-a-key",
            client=httpx.Client(transport=httpx.MockTransport(self)),
        )

    @property
    def sends(self) -> list[tuple[str, str]]:
        """Any call that would move money."""
        return [call for call in self.requests if call[0] == "POST"]


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "Invalid key"), (429, "Rate limit exceeded")],
)
def test_an_inconclusive_verification_changes_no_money_and_releases_the_claim(
    client, bvn_user, session, make_beneficiary, payment_provider, status, message
):
    """A refused verification is a question that could not be asked.

    It must not send a second payout, must not reverse the commitment, must not mark
    the transfer failed, and must not leave the claim held by an attempt that is over.
    The transfer goes back in the queue for verification instead.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _processing_transfer(client, session, payment_provider, account["account_number"])
    reference = transfer.provider_reference
    commitment = transfer.ledger_transaction_id
    sends_before = len(
        [call for call in payment_provider.initiate_calls if call["reference"] == reference]
    )
    balance_before = _balance(client, bvn_user)

    refusing = _RefusingPaystack(status, message)
    transfer_service.dispatch(session, transfer, provider=refusing.provider())
    session.commit()
    session.refresh(transfer)

    sends_after = len(
        [call for call in payment_provider.initiate_calls if call["reference"] == reference]
    )
    assert sends_after == sends_before, "an inconclusive verification sent another payout"
    assert refusing.sends == [], "the retry path called the provider to move money"
    assert refusing.requests == [("GET", f"/transfer/verify/{reference}")], refusing.requests

    # The commitment stands: nothing reversed it and nothing was posted twice.
    assert transfer.ledger_transaction_id == commitment
    assert transfer.reversal_transaction_id is None
    assert _balance(client, bvn_user) == balance_before

    # Not failed, and the reason is on the record.
    assert transfer.status is TransferStatus.PROCESSING
    assert "verification inconclusive" in (transfer.last_error or "")
    assert message in (transfer.last_error or "")

    # The claim is free: this worker's attempt is over, and any worker may verify next.
    assert transfer.dispatch_claim_token is None
    assert transfer.dispatch_claimed_at is None
    assert transfer.dispatch_claimed_by is None

    # And the transfer comes back for verification rather than sitting idle.
    assert transfer.next_attempt_at is not None
    transfer.next_attempt_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert transfer.id in {row.id for row in transfer_service.due_transfers(session)}
    ledger.assert_book_balanced(session)


def test_a_successful_verification_releases_the_claim_it_settled(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A settled transfer must not keep a dispatch token on the row."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _processing_transfer(client, session, payment_provider, account["account_number"])
    payment_provider.settle(transfer.provider_reference, TransferOutcome.SUCCESS)

    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()
    session.refresh(transfer)

    assert transfer.status is TransferStatus.SUCCESS
    assert transfer.dispatch_claim_token is None
    assert transfer.dispatch_claimed_at is None
    assert transfer.dispatch_claimed_by is None
    ledger.assert_book_balanced(session)


def test_a_pending_verification_releases_the_claim_for_the_next_worker(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The answer arrived, so the claim has done its job even without a settlement.

    Leaving it held would stop every other worker verifying this transfer until the
    lease aged out, which is a stalled payout rather than a protected one.
    """
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _processing_transfer(client, session, payment_provider, account["account_number"])
    before = len(payment_provider.verify_calls)

    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()
    session.refresh(transfer)

    assert transfer.status is TransferStatus.PROCESSING
    assert transfer.dispatch_claim_token is None
    assert len(payment_provider.verify_calls) == before + 1

    # The proof that no stale claim is left: the next worker verifies immediately
    # instead of being turned away by a live claim it does not own.
    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()
    assert len(payment_provider.verify_calls) == before + 2


def test_a_transfer_without_a_recipient_code_keeps_no_claim(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The terminal early return must give the claim back, not abandon it."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )
    transfer = _failed_once_transfer(client, session, payment_provider, account["account_number"])
    record = session.get(Beneficiary, transfer.beneficiary_id)
    assert record is not None
    record.provider_recipient_code = None
    session.commit()
    sends_before = len(payment_provider.initiate_calls)

    transfer_service.dispatch(session, transfer, provider=payment_provider)
    session.commit()
    session.refresh(transfer)

    assert transfer.status is TransferStatus.FAILED
    assert "recipient code" in (transfer.last_error or "")
    assert len(payment_provider.initiate_calls) == sends_before
    assert transfer.dispatch_claim_token is None
    assert transfer.dispatch_claimed_at is None
    assert transfer.dispatch_claimed_by is None
