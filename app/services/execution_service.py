"""Split execution.

This is the part of PaySplit that moves money, so it is written to be boring and
auditable:

* one cycle is claimed by one worker, using a row lock that skips cycles another
  worker already holds;
* the rule is snapshotted before anything moves, so an edit during execution
  cannot change what is being paid;
* limits are checked *before* the first posting, so an unverified user's salary is
  never half-distributed;
* every movement is a balanced ledger transaction with an idempotency key derived
  from the cycle and the rule item, so a repeat cannot post twice;
* the cycle ends with a reconciliation that compares the collection account
  balance to what the cycle says it distributed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import Conflict, InsufficientFunds, LimitExceeded, ValidationError
from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    PayCycleStatus,
    SplitTargetType,
    TransactionKind,
    TransferStatus,
)
from app.models.ledger import LedgerTransaction, Wallet
from app.models.user import User
from app.providers.base import PaymentProvider
from app.services import (
    audit,
    collection_service,
    ledger,
    limits,
    notification_service,
    split_engine,
    split_rule_service,
    transfer_service,
)


class Fence(Protocol):
    """Proof that the caller still owns the work it is about to do.

    ``execute_cycle`` requires one, with no default, so a caller cannot forget it.
    """

    def check(self, session: Session) -> None: ...


class _NoFence:
    """The scheduler owns cycles through ``claim_cycle``, not a webhook claim."""

    def check(self, session: Session) -> None:
        return None


NO_FENCE = _NoFence()


@dataclass
class ExecutionReport:
    cycle_id: uuid.UUID
    status: PayCycleStatus
    gross_minor: int = 0
    distributed_minor: int = 0
    unallocated_minor: int = 0
    wallet_moves: list[dict] = field(default_factory=list)
    transfers: list[dict] = field(default_factory=list)
    already_processed: bool = False
    reason: str | None = None

    def as_dict(self) -> dict:
        return {
            "cycle_id": str(self.cycle_id),
            "status": self.status.value,
            "gross_minor": self.gross_minor,
            "distributed_minor": self.distributed_minor,
            "unallocated_minor": self.unallocated_minor,
            "wallet_moves": self.wallet_moves,
            "transfers": self.transfers,
            "already_processed": self.already_processed,
            "reason": self.reason,
        }


def claim_cycle(session: Session, cycle_id: uuid.UUID) -> tuple[PayCycle | None, bool]:
    """Take exclusive ownership of a cycle, or report that it is not claimable.

    ``FOR UPDATE SKIP LOCKED`` means a second worker does not wait and does not
    proceed: it sees no row and moves on. A cycle left ``executing`` by a worker
    that died is reclaimed once its claim is older than the stale window.
    """
    settings = get_settings()
    cycle = session.scalar(
        sa.select(PayCycle)
        .where(PayCycle.id == cycle_id)
        .with_for_update(skip_locked=True)
    )
    if cycle is None:
        return None, False

    if cycle.status in (PayCycleStatus.COMPLETED, PayCycleStatus.PARTIAL):
        return cycle, False
    if cycle.status is PayCycleStatus.EXECUTING:
        started = cycle.execution_started_at
        if started is not None:
            age = datetime.now(UTC) - started
            if age < timedelta(seconds=settings.job_stale_seconds):
                return cycle, False
        # Stale claim from a worker that never came back: take it over.
    cycle.status = PayCycleStatus.EXECUTING
    cycle.execution_started_at = datetime.now(UTC)
    cycle.attempts += 1
    session.flush()
    return cycle, True


def _snapshot(rule) -> dict:
    return {
        "rule_id": str(rule.id),
        "name": rule.name,
        "mode": rule.mode.value,
        "version": rule.version,
        "items": [
            {
                "position": item.position,
                "target_type": item.target_type.value,
                "beneficiary_id": str(item.beneficiary_id) if item.beneficiary_id else None,
                "wallet_id": str(item.wallet_id) if item.wallet_id else None,
                "fixed_amount_minor": item.fixed_amount_minor,
                "percentage_bp": item.percentage_bp,
            }
            for item in sorted(rule.items, key=lambda row: row.position)
        ],
    }


def _move_to_wallet(
    session: Session,
    cycle: PayCycle,
    account: CollectionAccount,
    wallet: Wallet,
    amount_minor: int,
    key: str,
) -> None:
    """Internal move: collection account to the user's own wallet."""
    transaction = ledger.post_transaction(
        session,
        kind=TransactionKind.WALLET_TRANSFER,
        reference=f"wallet:{cycle.id}:{key}"[:80],
        idempotency_key=f"cycle:{cycle.id}:wallet:{key}"[:120],
        description="split to wallet",
        postings=[
            ledger.Posting(
                account_id=collection_service.collection_ledger_account_id(account),
                direction=EntryDirection.DEBIT,
                amount_minor=amount_minor,
                memo="split to wallet",
            ),
            ledger.Posting(
                account_id=wallet.ledger_account_id,
                direction=EntryDirection.CREDIT,
                amount_minor=amount_minor,
                memo="salary split",
            ),
        ],
    )
    del transaction
    locked = ledger.lock_wallet(session, wallet.id)
    ledger.sync_wallet_balance(session, locked)


def execute_cycle(
    session: Session,
    cycle_id: uuid.UUID,
    *,
    fence: Fence,
    provider: PaymentProvider | None = None,
) -> ExecutionReport:
    """Distribute one pay cycle. Safe to call repeatedly for the same cycle."""
    cycle, claimed = claim_cycle(session, cycle_id)
    if cycle is None:
        raise Conflict("pay cycle is being processed by another worker")
    if not claimed:
        return ExecutionReport(
            cycle_id=cycle.id,
            status=cycle.status,
            gross_minor=cycle.gross_in_minor,
            distributed_minor=cycle.distributed_minor,
            already_processed=True,
        )

    report = ExecutionReport(cycle_id=cycle.id, status=PayCycleStatus.EXECUTING)
    user = session.get(User, cycle.user_id)
    assert user is not None
    report.gross_minor = cycle.gross_in_minor

    account = session.get(CollectionAccount, cycle.collection_account_id)
    if account is None:  # pragma: no cover - FK guarantees it
        raise Conflict("pay cycle has no collection account")

    threshold = get_settings().max_split_amount_minor
    if cycle.gross_in_minor > threshold:
        # A single inflow this large is far outside the expected range; hold it
        # for a human instead of distributing it automatically.
        return _fail(
            session,
            cycle,
            report,
            f"amount exceeds the automatic split threshold of {threshold} kobo",
        )

    rule = split_rule_service.get_active_rule(session, user)
    if rule is None:
        return _fail(session, cycle, report, "no active split rule")

    cycle.rule_snapshot = _snapshot(rule)
    session.flush()

    try:
        plan = split_engine.calculate(
            cycle.gross_in_minor, rule.mode, split_rule_service.to_split_items(rule)
        )
    except InsufficientFunds as exc:
        return _fail(session, cycle, report, str(exc))

    report.unallocated_minor = plan.unallocated_minor

    wallet_allocations = [
        allocation
        for allocation in plan.allocations
        if allocation.target_type is SplitTargetType.WALLET
    ]
    beneficiary_allocations = [
        allocation
        for allocation in plan.allocations
        if allocation.target_type is SplitTargetType.BENEFICIARY
    ]

    # Global lock order: cycle (claimed above), transfer, collection account, wallet.
    # A payout row this cycle already has is locked *before* the account is touched,
    # so execution never waits for a transfer row while holding the account. A retry
    # and a decision take the transfer first and the account second; holding them in
    # the other order here is the inversion those two deadlock against.
    existing = transfer_service.lock_transfers_for_cycle(
        session, cycle, [allocation.key for allocation in beneficiary_allocations]
    )

    # Funds next, and before any movement: nothing is posted against money that is
    # not there. The account is locked before the balance is read, so a competing
    # execution or a reconciliation decision on the same account cannot read the
    # same balance and spend it twice. Wallets are locked after it, never before.
    account_id = collection_service.collection_ledger_account_id(account)
    ledger.lock_account(session, account_id)
    available = ledger.account_balance(session, account_id)
    # A cycle recovered after a partial run has already moved part of its money out of
    # this account, so what it still needs is what it has not yet distributed. Without
    # this a wallet-only cycle taken over after its commit would look unfunded and be
    # failed, even though every kobo is already in the right wallet.
    already_distributed = _distributed_minor(session, cycle)
    if available + already_distributed < plan.allocated_minor:
        return _fail(
            session,
            cycle,
            report,
            f"available funds {available} are less than the planned {plan.allocated_minor}",
        )

    # Limits next, and before any movement: an unverified user must not have half
    # a salary paid out and half stranded.
    beneficiary_total = sum(
        allocation.amount_minor
        for allocation in plan.allocations
        if allocation.target_type is SplitTargetType.BENEFICIARY
    )
    if beneficiary_total:
        try:
            limits.check_disbursement_allowed(session, user, beneficiary_total)
        except LimitExceeded as exc:
            audit.record_audit(
                session,
                action="split.blocked",
                entity_type="pay_cycle",
                actor_user_id=user.id,
                entity_id=cycle.id,
                detail={"reason": exc.code, "amount_minor": beneficiary_total},
            )
            return _fail(session, cycle, report, f"disbursement blocked: {exc.message}")

    for allocation in wallet_allocations:
        wallet = session.get(Wallet, allocation.target_id)
        if wallet is None:
            raise ValidationError("wallet in rule no longer exists")
        _move_to_wallet(
            session, cycle, account, wallet, allocation.amount_minor, allocation.key
        )
        report.wallet_moves.append(
            {
                "wallet_id": str(wallet.id),
                "label": wallet.label,
                "amount_minor": allocation.amount_minor,
            }
        )

    reserved: list = []
    for allocation in beneficiary_allocations:
        transfer = existing.get(
            transfer_service.reference_for(cycle.id, allocation.key)
        ) or transfer_service.create_transfer(
            session,
            cycle=cycle,
            beneficiary_id=allocation.target_id,
            amount_minor=allocation.amount_minor,
            item_key=allocation.key,
        )
        reserved.append(transfer_service.reserve_commitment(session, transfer, cycle))

    # Commit while still holding the account lock, then let it go. A provider call
    # can take seconds and its webhook needs this same account to reverse a failure,
    # so the lock is released before any network work starts. The money is already
    # reserved by then, which is what stops a second worker spending it.
    session.commit()

    # F3': the commit above released every row lock, so ownership may have changed
    # while this transaction was publishing. Prove it again before any provider call,
    # and renew the cycle claim so a live execution is not treated as stale.
    fence.check(session)
    cycle.execution_started_at = datetime.now(UTC)
    session.commit()

    # From here a provider call may be made. A webhook claim that survives a failure
    # past this point is the only one worth keeping: an external outcome may land.
    for transfer in reserved:
        # Marked immediately before the first provider call, so a wallet-only cycle
        # never claims that an external operation was in flight.
        if hasattr(fence, "external"):
            fence.external = True
        transfer = transfer_service.dispatch(session, transfer, provider=provider, cycle=cycle)
        report.transfers.append(
            {
                "transfer_id": str(transfer.id),
                "beneficiary_id": str(transfer.beneficiary_id),
                "amount_minor": transfer.amount_minor,
                "status": transfer.status.value,
                "reference": transfer.provider_reference,
            }
        )

    _finalise(session, cycle, user, report, beneficiary_allocations)
    return report


def _fail(
    session: Session, cycle: PayCycle, report: ExecutionReport, reason: str
) -> ExecutionReport:
    cycle.status = PayCycleStatus.FAILED
    cycle.failure_reason = reason[:300]
    cycle.executed_at = datetime.now(UTC)
    session.flush()
    report.status = PayCycleStatus.FAILED
    report.reason = reason
    return report


def _distributed_minor(session: Session, cycle: PayCycle) -> int:
    """What this cycle has moved out of the collection account, from the ledger."""
    wallet_total = int(
        session.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(LedgerTransaction.amount_minor), 0)).where(
                LedgerTransaction.reference.like(f"wallet:{cycle.id}:%")
            )
        )
        or 0
    )
    transfers = session.scalars(
        sa.select(Transfer).where(Transfer.pay_cycle_id == cycle.id)
    ).all()
    committed = sum(
        transfer.amount_minor
        for transfer in transfers
        if transfer.ledger_transaction_id is not None
        and transfer.reversal_transaction_id is None
    )
    return wallet_total + committed


def refresh_cycle_status(session: Session, cycle: PayCycle) -> PayCycleStatus:
    """Recompute status and totals from the transfers, after they settle."""
    transfers = list(
        session.scalars(sa.select(Transfer).where(Transfer.pay_cycle_id == cycle.id)).all()
    )
    cycle.distributed_minor = _distributed_minor(session, cycle)

    if not transfers:
        if cycle.status not in (PayCycleStatus.FAILED,):
            cycle.status = PayCycleStatus.COMPLETED
        session.flush()
        return cycle.status

    # "Completed" means every payout settled. Anything else is outstanding work,
    # and saying so is the point: a cycle awaiting confirmation is not finished.
    succeeded = [t for t in transfers if t.status is TransferStatus.SUCCESS]
    failed = [t for t in transfers if t.status is TransferStatus.FAILED]
    open_ = [
        t
        for t in transfers
        if t.status in (TransferStatus.PENDING, TransferStatus.PROCESSING)
    ]
    needs_review = [
        t for t in transfers if t.status is TransferStatus.RECONCILIATION_REQUIRED
    ]
    if len(succeeded) == len(transfers):
        cycle.status = PayCycleStatus.COMPLETED
        cycle.failure_reason = None
    elif succeeded or open_ or needs_review:
        cycle.status = PayCycleStatus.PARTIAL
        if needs_review:
            cycle.failure_reason = (
                f"{len(needs_review)} payout(s) need reconciliation"
            )
        elif failed:
            cycle.failure_reason = f"{len(failed)} transfer(s) could not be completed"
        else:
            cycle.failure_reason = "payouts in progress"
    else:
        cycle.status = PayCycleStatus.FAILED
        cycle.failure_reason = f"{len(failed)} transfer(s) could not be completed"
    session.flush()
    return cycle.status


def _finalise(
    session: Session,
    cycle: PayCycle,
    user: User,
    report: ExecutionReport,
    beneficiary_allocations,
) -> None:
    del beneficiary_allocations
    transfers = list(
        session.scalars(sa.select(Transfer).where(Transfer.pay_cycle_id == cycle.id)).all()
    )
    refresh_cycle_status(session, cycle)
    cycle.executed_at = datetime.now(UTC)
    session.flush()

    report.status = cycle.status
    report.distributed_minor = cycle.distributed_minor
    failed = [t for t in transfers if t.status is TransferStatus.FAILED]

    audit.record_audit(
        session,
        action="split.executed",
        entity_type="pay_cycle",
        actor_user_id=user.id,
        entity_id=cycle.id,
        detail={
            "gross_minor": cycle.gross_in_minor,
            "distributed_minor": cycle.distributed_minor,
            "unallocated_minor": report.unallocated_minor,
            "wallet_moves": len(report.wallet_moves),
            "transfers": len(transfers),
            "failed": len(failed),
            "status": cycle.status.value,
        },
    )
    notification_service.enqueue(
        session,
        template="split_completed",
        dedupe_key=f"split_completed:{cycle.id}",
        recipient=user.email,
        context={
            "name": user.full_name,
            "gross_minor": cycle.gross_in_minor,
            "distributed_minor": cycle.distributed_minor,
            "succeeded": len([t for t in transfers if t.status is TransferStatus.SUCCESS]),
            "failed": len(failed),
        },
    )
    for transfer in failed:
        notification_service.enqueue(
            session,
            template="transfer_failed",
            recipient=user.email,
            context={
                "name": user.full_name,
                "amount_minor": transfer.amount_minor,
                "beneficiary": str(transfer.beneficiary_id),
            },
        )


def reconcile(session: Session, cycle: PayCycle) -> dict:
    """Compare the collection account to what the cycle says it distributed."""
    account = session.get(CollectionAccount, cycle.collection_account_id)
    assert account is not None
    balance = collection_service.collection_balance(session, account)
    expected = cycle.gross_in_minor - cycle.distributed_minor
    return {
        "cycle_id": str(cycle.id),
        "gross_minor": cycle.gross_in_minor,
        "distributed_minor": cycle.distributed_minor,
        "collection_balance_minor": balance,
        "expected_collection_balance_minor": expected,
        "balanced": balance == expected,
    }


def assert_reconciled(session: Session, cycle: PayCycle) -> None:
    result = reconcile(session, cycle)
    if not result["balanced"]:
        raise ValidationError("pay cycle does not reconcile", **result)
