"""Outbound payouts.

The three rules that keep money safe here:

1. **One logical transfer, one reference.** The reference is derived from the pay
   cycle and the rule item, so every retry reuses it. The provider treats a repeat
   as the same transfer, and the unique constraint on the column makes a second
   row impossible.
2. **Sent is not settled.** ``processing`` means the provider has the instruction
   and has not confirmed. It is not success, and it is not retried blindly.
3. **Uncertain is not failed.** A timeout leaves the outcome unknown, so the next
   step is to verify under the same reference, never to send again.
"""

from __future__ import annotations

import os
import socket
import threading
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db_errors import is_lock_contention
from app.core.errors import Conflict, NotFound, ValidationError
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransferStatus,
)
from app.providers.base import PaymentProvider, TransferOutcome, TransferResult
from app.providers.registry import get_transfer_provider
from app.services import audit, collection_service, ledger

# Namespace for deterministic provider references.
TRANSFER_NAMESPACE = uuid.UUID("6f0d1f2e-0f3a-4c1e-9f3e-1b2c3d4e5f60")


def reference_for(cycle_id: uuid.UUID, item_key: str) -> str:
    """Deterministic reference: the same cycle item always yields the same value."""
    return f"pst_{uuid.uuid5(TRANSFER_NAMESPACE, f'{cycle_id}:{item_key}').hex}"[:64]


def create_transfer(
    session: Session,
    *,
    cycle: PayCycle,
    beneficiary_id: uuid.UUID,
    amount_minor: int,
    item_key: str,
) -> Transfer:
    reference = reference_for(cycle.id, item_key)
    existing = session.scalar(
        sa.select(Transfer).where(Transfer.provider_reference == reference)
    )
    if existing is not None:
        return existing
    transfer = Transfer(
        user_id=cycle.user_id,
        pay_cycle_id=cycle.id,
        beneficiary_id=beneficiary_id,
        amount_minor=amount_minor,
        provider_reference=reference,
        status=TransferStatus.PENDING,
    )
    session.add(transfer)
    session.flush()
    return transfer


def _collection_account(session: Session, cycle: PayCycle):
    from app.models.collection import CollectionAccount

    account = session.get(CollectionAccount, cycle.collection_account_id)
    if account is None or account.ledger_account_id is None:  # pragma: no cover
        raise Conflict("pay cycle has no collection account")
    return account


def _collection_account_id(session: Session, cycle: PayCycle) -> uuid.UUID:
    return _collection_account(session, cycle).ledger_account_id


# Why a transfer is parked. Stored on the transfer so an operator knows what to
# look at without replaying the logs.
LATE_SUCCESS_REQUIRES_REVIEW = "late_success_requires_review"
LOCAL_FUNDS_INSUFFICIENT = "insufficient_local_funds"


# A transfer in one of these states is finished with: no attempt may be sent, and a
# stale copy of it must never be able to move it back into a sendable state.
SETTLED_STATUSES = frozenset(
    {
        TransferStatus.SUCCESS,
        TransferStatus.FAILED,
        TransferStatus.REVERSED,
        TransferStatus.RECONCILIATION_REQUIRED,
    }
)


def lock_cycle(session: Session, cycle_id: uuid.UUID) -> PayCycle | None:
    """Lock one pay cycle row, waiting for it rather than skipping it.

    The cycle is first in the global lock order: cycle, transfer, collection
    account, wallet. Every path that touches a transfer *and* its cycle takes the
    cycle first, so no two of them can hold each other's next lock.

    This is deliberately a blocking lock, not ``SKIP LOCKED``: a webhook that
    skipped the cycle would silently drop the status refresh it owes.
    """
    return session.scalar(
        sa.select(PayCycle).where(PayCycle.id == cycle_id).with_for_update()
    )


def lock_transfers_for_cycle(
    session: Session, cycle: PayCycle, item_keys: list[str]
) -> dict[str, Transfer]:
    """Lock every transfer this cycle already has, before the account is touched.

    Execution locks the cycle, then the transfers it already owns, then the
    collection account, then wallets. Locking an existing transfer *after* taking
    the account would invert the order against a retry or a decision, which take
    the transfer first and the account second, and two such transactions deadlock.
    Transfers created by this run are inserted afterwards and are invisible to
    other transactions, so they need no lock of their own.
    """
    if not item_keys:
        return {}
    references = [reference_for(cycle.id, key) for key in item_keys]
    rows = session.scalars(
        sa.select(Transfer)
        .where(Transfer.provider_reference.in_(references))
        .order_by(Transfer.provider_reference)
        .with_for_update()
    ).all()
    return {row.provider_reference: row for row in rows}


def lock_transfer(session: Session, transfer: Transfer) -> Transfer:
    """Take the transfer row lock, second in the documented lock order.

    Every money path takes locks in the order cycle, transfer, collection account,
    wallet. Callers must already hold the cycle when they take a transfer, so this
    is the second acquisition, never the first. Among the rows a retry and a decision
    can both want, the transfer is the one they take before the account: a retry
    that locked the account before its own transfer row would invert the order
    against a reconciliation decision, and two such transactions could deadlock.

    Pending changes are flushed first, because a refresh would otherwise discard
    them rather than lock against the row as it will be written.
    """
    session.flush()
    session.refresh(transfer, with_for_update=True)
    return transfer


def _is_sendable(transfer: Transfer) -> bool:
    return transfer.status in (TransferStatus.PENDING, TransferStatus.PROCESSING)


def _attempt_suffix(transfer: Transfer) -> str:
    """Distinguish the postings of one attempt from the next.

    A retry re-takes the funds it returned, so its commitment needs its own
    idempotency key. Without the suffix the second posting would collide with the
    first and silently return the original, already-reversed transaction: the money
    would be sent unreserved. The first attempt keeps the bare reference, so
    nothing about the normal path changes.
    """
    return f":{transfer.attempts}" if transfer.attempts else ""


def _post_commitment(session: Session, transfer: Transfer, cycle: PayCycle) -> None:
    """Record that the funds have left the collection account."""
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    transaction = ledger.post_transaction(
        session,
        kind=TransactionKind.SPLIT_DISBURSEMENT,
        reference=f"payout:{transfer.provider_reference}{_attempt_suffix(transfer)}"[:80],
        idempotency_key=f"payout:{transfer.provider_reference}{_attempt_suffix(transfer)}"[:120],
        description="beneficiary payout",
        postings=[
            ledger.Posting(
                account_id=_collection_account_id(session, cycle),
                direction=EntryDirection.DEBIT,
                amount_minor=transfer.amount_minor,
                memo="payout to beneficiary",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.CREDIT,
                amount_minor=transfer.amount_minor,
                memo="external payout",
            ),
        ],
    )
    transfer.ledger_transaction_id = transaction.id
    session.flush()


def _reverse_commitment(session: Session, transfer: Transfer, cycle: PayCycle) -> None:
    """Return committed funds to the collection account after a confirmed failure.

    Both postings stay in the ledger. The reversal is a second, auditable
    transaction rather than an edit of the first, so the attempt remains visible.
    """
    if transfer.ledger_transaction_id is None:
        return
    if transfer.reversal_transaction_id is not None:
        return
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    transaction = ledger.post_transaction(
        session,
        kind=TransactionKind.ADJUSTMENT,
        reference=f"reversal:{transfer.provider_reference}{_attempt_suffix(transfer)}"[:80],
        idempotency_key=f"reversal:{transfer.provider_reference}{_attempt_suffix(transfer)}"[:120],
        description="payout failed, funds returned",
        postings=[
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.DEBIT,
                amount_minor=transfer.amount_minor,
                memo="reverse external payout",
            ),
            ledger.Posting(
                account_id=_collection_account_id(session, cycle),
                direction=EntryDirection.CREDIT,
                amount_minor=transfer.amount_minor,
                memo="funds returned to collection account",
            ),
        ],
    )
    transfer.reversal_transaction_id = transaction.id
    session.flush()


def _recommit(
    session: Session,
    transfer: Transfer,
    cycle: PayCycle,
    *,
    operator: str,
    note: str,
) -> None:
    """Restore a commitment that a reversal had returned.

    This is what a late success means: the provider is the authority on whether
    money moved, so the ledger follows the provider. The reversal is left in place
    and a new transaction is posted, because editing history would hide that the
    money once came back.

    Only an explicit reconciliation decision reaches this function. Nothing
    automatic calls it, because no automatic process can establish that the
    specific collection account still holds the funds.

    The reconciliation evidence is kept, not cleared: the record of the conflict
    is the audit trail, and a resolution is appended to it rather than replacing
    it.
    """
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    previous_reversal = transfer.reversal_transaction_id
    transaction = ledger.post_transaction(
        session,
        kind=TransactionKind.SPLIT_DISBURSEMENT,
        reference=f"recommit:{transfer.provider_reference}"[:80],
        idempotency_key=f"recommit:{transfer.provider_reference}"[:120],
        description="payout confirmed after the funds were returned",
        postings=[
            ledger.Posting(
                account_id=_collection_account_id(session, cycle),
                direction=EntryDirection.DEBIT,
                amount_minor=transfer.amount_minor,
                memo="payout confirmed late",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.CREDIT,
                amount_minor=transfer.amount_minor,
                memo="external payout confirmed late",
            ),
        ],
    )
    transfer.ledger_transaction_id = transaction.id
    transfer.reversal_transaction_id = None
    transfer.status = TransferStatus.SUCCESS
    transfer.next_attempt_at = None
    transfer.last_error = None
    detail = dict(transfer.reconciliation_detail or {})
    detail["resolution"] = {
        "decision": "commitment_restored",
        "operator": operator,
        "note": note,
        "recommit_transaction_id": str(transaction.id),
        "reversal_transaction_id": (
            str(previous_reversal) if previous_reversal is not None else None
        ),
        "resolved_at": datetime.now(UTC).isoformat(),
    }
    transfer.reconciliation_detail = detail
    session.flush()

    audit.record_audit(
        session,
        action="transfer.reversal_conflict",
        entity_type="transfer",
        actor_user_id=transfer.user_id,
        entity_id=transfer.id,
        detail={
            "resolution": "success after reversal, commitment restored",
            "operator": operator,
            "note": note,
            "reversal_transaction_id": (
                str(previous_reversal) if previous_reversal is not None else None
            ),
            "recommit_transaction_id": str(transaction.id),
            "amount_minor": transfer.amount_minor,
        },
    )


def reserve_commitment(session: Session, transfer: Transfer, cycle: PayCycle) -> Transfer:
    """Take the money out of the collection account before the provider is called.

    The commitment used to be posted only when the provider answered, which left a
    window: two cycles could each check the same balance, both send real payouts, and
    only then post the debits. Reserving first closes it, because the debit is
    posted while the account is locked and committed before any network call.

    Posting this is a reservation, not a payment: a failure reverses it, an unknown
    outcome keeps it, and ``dispatch`` never posts it a second time.
    """
    if transfer.ledger_transaction_id is None:
        _post_commitment(session, transfer, cycle)
    return transfer


def _flag_for_reconciliation(
    session: Session,
    transfer: Transfer,
    *,
    reason: str,
    available_local: int | None,
    provider_error: str | None = None,
) -> None:
    """Park a late success that cannot be booked safely.

    Nothing is posted and nothing is sent. The transfer records the contradiction,
    both ledger references and the position of its own collection account, so the
    decision is made by a person with the evidence in front of them rather than by
    a retry loop.

    ``available_local`` comes from an unlocked read, so it is stored with
    ``collection_account_balance_basis`` set to ``"unlocked_snapshot"``: a snapshot
    for a person to read, not an authoritative balance and not something any code
    decides on. ``resolve_reconciliation`` locks the account and reads the balance
    again before it posts.
    """
    transfer.status = TransferStatus.RECONCILIATION_REQUIRED
    transfer.next_attempt_at = None
    transfer.last_error = f"reconciliation required: {reason}"[:300]
    transfer.reconciliation_detail = {
        "reason": reason,
        "amount_minor": transfer.amount_minor,
        "collection_account_balance_minor": available_local,
        "collection_account_balance_basis": "unlocked_snapshot",
        "provider_error": provider_error,
        "provider_reference": transfer.provider_reference,
        "provider_transfer_code": transfer.provider_transfer_code,
        "commitment_transaction_id": (
            str(transfer.ledger_transaction_id)
            if transfer.ledger_transaction_id is not None
            else None
        ),
        "reversal_transaction_id": (
            str(transfer.reversal_transaction_id)
            if transfer.reversal_transaction_id is not None
            else None
        ),
        "conflicting_event": "success after reversal",
        "flagged_at": datetime.now(UTC).isoformat(),
        "resolution": None,
    }
    session.flush()

    audit.record_audit(
        session,
        action="transfer.reconciliation_required",
        entity_type="transfer",
        actor_user_id=transfer.user_id,
        entity_id=transfer.id,
        detail={
            "reason": reason,
            "amount_minor": transfer.amount_minor,
            "collection_account_balance_minor": available_local,
            "collection_account_balance_basis": "unlocked_snapshot",
            "provider_reference": transfer.provider_reference,
            "commitment_transaction_id": transfer.reconciliation_detail[
                "commitment_transaction_id"
            ],
            "reversal_transaction_id": transfer.reconciliation_detail[
                "reversal_transaction_id"
            ],
        },
    )


def park_late_commitment(session: Session, transfer: Transfer) -> Transfer:
    """Handle a payout the provider says succeeded after we returned the funds.

    It is always parked. Paystack reports a merchant-wide balance, not a balance
    per dedicated account, so no provider call can prove that *this customer's*
    collection account still holds the money: a healthy merchant balance may be
    another customer's. Establishing the position from the merchant total would be
    guessing with someone else's funds, so this refuses to guess.

    The ledger balance of the transfer's own collection account is recorded as
    evidence, and it is what an operator reviews, but it is not sufficient on its
    own either: it is our record, and the whole point of the conflict is that the
    provider and our record disagree. A person decides, via
    ``resolve_reconciliation``.

    That reading is deliberately **unlocked**, and the record says so
    (``collection_account_balance_basis: "unlocked_snapshot"``). It is evidence for a
    person, never a decision input. Taking the account lock here would lengthen a hold
    inside the webhook transaction for a number that is out of date the moment it is
    written, and a locked read could not stay true until an operator reviews the case
    hours later anyway. The decision path takes the account lock and reads the balance
    again before it posts, which is where the guarantee lives.

    No provider instruction is ever sent from here, so this cannot cause a second
    payout.
    """
    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    if cycle is None:  # pragma: no cover - transfers always belong to a cycle
        return transfer

    account = _collection_account(session, cycle)
    available_local = collection_service.collection_balance(session, account)
    _flag_for_reconciliation(
        session,
        transfer,
        reason=LATE_SUCCESS_REQUIRES_REVIEW,
        available_local=available_local,
    )
    return transfer


def resolve_reconciliation(
    session: Session,
    transfer: Transfer,
    *,
    decision: str,
    operator: str,
    note: str,
) -> Transfer:
    """The explicit reconciliation step. Only a person reaches this.

    ``decision="restore_commitment"`` books the payout the provider reported, which
    debits the transfer's collection account. It is refused when that account
    cannot cover the amount, because a debit the funds cannot support is exactly
    the overdraw this whole path exists to prevent.

    ``decision="leave_unresolved"`` records that the case was reviewed and is still
    open. Nothing is posted.

    Idempotent: resolving a transfer that is already settled changes nothing and
    returns it unchanged, so a repeated call cannot post a second commitment.
    """
    if decision not in {"restore_commitment", "leave_unresolved"}:
        raise ValidationError(
            "decision must be 'restore_commitment' or 'leave_unresolved'"
        )
    if not operator.strip():
        raise ValidationError("an operator must be named")

    # Global lock order: cycle, then transfer, then account. The cycle is taken
    # first because this decision also writes the cycle's status at the end; taking
    # it last would let a decision hold the account while waiting for a cycle an
    # execution is holding, which is a deadlock, not a delay.
    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    if cycle is None:  # pragma: no cover - FK guarantees it
        raise NotFound("pay cycle not found")
    lock_cycle(session, cycle.id)
    # Then the transfer, so a second decision on the same transfer sees the first
    # one's committed status instead of acting on a stale copy.
    session.refresh(transfer, with_for_update=True)
    if transfer.status is not TransferStatus.RECONCILIATION_REQUIRED:
        # Already settled or already reviewed: report, change nothing.
        return transfer

    if decision == "leave_unresolved":
        detail = dict(transfer.reconciliation_detail or {})
        detail["review"] = {
            "decision": "left_unresolved",
            "operator": operator,
            "note": note,
            "reviewed_at": datetime.now(UTC).isoformat(),
        }
        transfer.reconciliation_detail = detail
        session.flush()
        audit.record_audit(
            session,
            action="transfer.reconciliation_reviewed",
            entity_type="transfer",
            actor_user_id=transfer.user_id,
            entity_id=transfer.id,
            detail={"decision": "left_unresolved", "operator": operator, "note": note},
        )
        return transfer

    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    if cycle is None:  # pragma: no cover
        raise NotFound("pay cycle not found")
    account = _collection_account(session, cycle)
    # Lock the account before reading its balance, so the check and the posting are
    # one serialised unit of work. Without this, two decisions on the same account
    # both read the same balance, both pass, and the account overdraws.
    account_id = collection_service.collection_ledger_account_id(account)
    ledger.lock_account(session, account_id)
    available_local = ledger.account_balance(session, account_id)
    if available_local < transfer.amount_minor:
        raise Conflict(
            "the collection account cannot cover this commitment: "
            f"holds {available_local} minor units, needs {transfer.amount_minor}"
        )

    _recommit(session, transfer, cycle, operator=operator, note=note)
    # The cycle's totals and status were computed while this payout was parked.
    from app.services import execution_service  # local import: avoids a cycle

    execution_service.refresh_cycle_status(session, cycle)
    return transfer


def apply_result(
    session: Session,
    transfer: Transfer,
    result: TransferResult,
    *,
    cycle: PayCycle | None = None,
    from_verification: bool = False,
    expected_attempt: int | None = None,
    expected_token: str | None = None,
) -> Transfer:
    """Apply a provider answer to a transfer and its ledger commitment.

    ``from_verification`` marks an answer that was fetched without a lock held. The
    transfer is re-read under its row lock first, and an answer gathered from a
    stale read never overwrites a row another transaction has since settled or
    parked: that is how a verification in flight would otherwise undo a
    reconciliation flag.
    """
    cycle = cycle or session.get(PayCycle, transfer.pay_cycle_id)
    assert cycle is not None
    # Every application of a provider answer re-reads the row under its lock first.
    # The answer may have been fetched seconds ago, and another transaction may have
    # parked or settled the transfer since: writing the stale answer over that would
    # erase the only record of a payout nobody has accounted for.
    lock_transfer(session, transfer)
    if transfer.status is TransferStatus.RECONCILIATION_REQUIRED:
        # Parked means a person must decide. No provider answer moves it, in either
        # direction, until that decision is recorded.
        return transfer
    if expected_token is not None and transfer.dispatch_claim_token != expected_token:
        # Another worker owns this transfer now: this answer belongs to a claim that
        # was taken over, and writing it would overwrite that worker's attempt.
        return transfer
    if expected_attempt is not None and transfer.attempts != expected_attempt:
        # This answer belongs to an attempt that no longer owns the row: the claim
        # expired, another worker took over, and it has already moved on. Applying a
        # late answer here would let an older attempt overwrite a newer one.
        return transfer
    if from_verification and transfer.status in SETTLED_STATUSES:
        # A verification is an answer to a question asked before the lock was taken.
        # It may not overwrite anything another transaction has already settled.
        return transfer

    if result.provider_transfer_code:
        transfer.provider_transfer_code = result.provider_transfer_code

    if result.outcome is TransferOutcome.SUCCESS:
        if transfer.reversal_transaction_id is not None:
            # The funds were returned. Booking this payout again debits a
            # collection account that no provider call can prove holds the money,
            # so it is parked for an explicit decision instead.
            return park_late_commitment(session, transfer)
        if transfer.ledger_transaction_id is None:
            _post_commitment(session, transfer, cycle)
        transfer.status = TransferStatus.SUCCESS
        transfer.next_attempt_at = None
        transfer.last_error = None
    elif result.outcome is TransferOutcome.PENDING:
        if transfer.ledger_transaction_id is None:
            _post_commitment(session, transfer, cycle)
        transfer.status = TransferStatus.PROCESSING
        transfer.next_attempt_at = _backoff(transfer.attempts)
        transfer.last_error = None
    elif result.outcome is TransferOutcome.UNKNOWN:
        # The money may have moved. Commit it and verify before touching it again.
        if transfer.ledger_transaction_id is None:
            _post_commitment(session, transfer, cycle)
        transfer.status = TransferStatus.PROCESSING
        transfer.next_attempt_at = _backoff(transfer.attempts)
        transfer.last_error = (result.message or "provider response was uncertain")[:300]
    else:  # FAILED
        _reverse_commitment(session, transfer, cycle)
        settings = get_settings()
        if transfer.attempts < settings.transfer_max_attempts:
            transfer.status = TransferStatus.PENDING
            transfer.next_attempt_at = _backoff(transfer.attempts)
        else:
            transfer.status = TransferStatus.FAILED
            transfer.next_attempt_at = None
        transfer.last_error = (result.message or "transfer failed")[:300]

    session.flush()
    return transfer


def _backoff(attempts: int) -> datetime:
    settings = get_settings()
    delay = settings.transfer_retry_backoff_seconds * max(attempts, 1)
    return datetime.now(UTC) + timedelta(seconds=delay)


# How long one heartbeat will wait for the cycle before skipping a beat. Short on
# purpose: the beat exists to keep a live claim from expiring, not to queue behind
# another transaction.
HEARTBEAT_LOCK_TIMEOUT_MS = 2_000


class DispatchLease:
    """Keep one worker's dispatch claim alive while its provider call runs.

    The claim is what stops a second worker sending the same payout, and it expires
    so a worker that dies is recovered. A provider call can outlast the lease, and
    when it does the expiry is a lie: the worker is alive and its request is still
    in flight. This renews the claim from its own connection every third of the
    lease, so an expired claim means the worker is gone rather than merely slow.

    It renews only its own token. If the row no longer carries that token the claim
    was taken over, and the heartbeat stops: a worker must not keep pretending to
    own an attempt it has lost. ``lost`` then tells the caller its answer is stale.
    """

    def __init__(
        self,
        transfer_id: uuid.UUID,
        token: str,
        *,
        lease_seconds: float,
        lock_timeout_ms: int = HEARTBEAT_LOCK_TIMEOUT_MS,
    ) -> None:
        self.transfer_id = transfer_id
        self.token = token
        self.interval = max(lease_seconds / 3.0, 0.05)
        self.lock_timeout_ms = lock_timeout_ms
        self.lost = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> DispatchLease:
        self._thread = threading.Thread(target=self._beat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval * 2, 1.0))

    def _beat(self) -> None:
        from app.db.session import get_session_factory

        while not self._stop.wait(self.interval):
            # Opening the connection is part of the attempt, not a precondition: a
            # factory that cannot produce a session is a beat that failed, and a beat
            # that failed must be reported as lost rather than escape the thread.
            session = None
            try:
                session = get_session_factory()()
                # The claim lives on the transfer row, but that row is also what a
                # webhook waits for while it holds the cycle. Renewing it from a bare
                # UPDATE would put this heartbeat on the wrong side of the global
                # order and let it deadlock with a webhook, so it takes the cycle
                # first like every other writer of these two tables.
                cycle_id = session.scalar(
                    sa.select(Transfer.pay_cycle_id).where(Transfer.id == self.transfer_id)
                )
                if cycle_id is not None:
                    # A held cycle must make this beat skip, not stall: the beat is
                    # an optimisation on top of the claim, and waiting for a cycle
                    # would hold the connection while telling us nothing new.
                    session.execute(
                        sa.text(f"SET LOCAL lock_timeout = '{int(self.lock_timeout_ms)}ms'")
                    )
                    lock_cycle(session, cycle_id)
                renewed = session.execute(
                    sa.update(Transfer)
                    .where(
                        Transfer.id == self.transfer_id,
                        Transfer.dispatch_claim_token == self.token,
                    )
                    .values(dispatch_claimed_at=datetime.now(UTC))
                )
                session.commit()
                if renewed.rowcount != 1:
                    self.lost = True
                    return
            except Exception as exc:  # noqa: BLE001 - see the two cases below
                if session is not None:
                    session.rollback()
                if is_lock_contention(exc):
                    # The cycle was held for longer than the beat would wait, or this
                    # beat lost a lock race. Neither says anything about ownership,
                    # so it is skipped rather than surrendered: the next beat renews
                    # the claim, and a real takeover still shows up as a zero-row
                    # update. Only a beat that reached the row and found another
                    # token may conclude the claim is gone.
                    continue
                # A beat that cannot reach the database confirms nothing. Treating an
                # unconfirmed lease as still owned is how a stale provider answer gets
                # written over a newer attempt, so the conservative reading is that
                # ownership is gone: stop beating and report it. The reservation is
                # untouched, and the next worker recovers the transfer when the lease
                # expires.
                self.lost = True
                return
            finally:
                if session is not None:
                    session.close()


def _claim_dispatch(session: Session, transfer: Transfer) -> str | None:
    """Take the durable right to call the provider for this attempt.

    The row lock alone is not enough: it is released before the network call, on
    purpose, so a second worker could take it and send the same payout while the
    first call is still in flight. This claim is written while the lock is held and
    survives that release, so only one worker at a time may call the provider.

    One atomic UPDATE decides it, so two workers cannot both win. A claim older than
    the lease is ignored, which is how a worker that died mid-send is recovered.

    Returns the claim's token, or ``None`` when another worker holds a live claim.
    The token is the worker's proof of ownership: releasing, or applying an answer,
    requires it, so a worker whose lease expired cannot disturb its successor.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    stale_before = now - timedelta(seconds=settings.transfer_dispatch_lease_seconds)
    token = uuid.uuid4().hex
    claimed = session.execute(
        sa.update(Transfer)
        .where(
            Transfer.id == transfer.id,
            Transfer.status.in_([TransferStatus.PENDING, TransferStatus.PROCESSING]),
            sa.or_(
                Transfer.dispatch_claimed_at.is_(None),
                Transfer.dispatch_claimed_at < stale_before,
            ),
        )
        .values(
            dispatch_claimed_at=now,
            dispatch_claimed_by=_worker_label(),
            dispatch_claim_token=token,
        )
        .returning(Transfer.id)
    ).first()
    session.flush()
    if claimed is None:
        return None
    session.refresh(transfer)
    return token


def _release_dispatch(session: Session, transfer: Transfer, token: str | None) -> bool:
    """Give up the claim once the answer has been applied, if it is still ours.

    The UPDATE is conditional on the token, so a worker whose lease expired and was
    taken over cannot clear the claim its successor is using. It returns whether the
    claim was ours, which is also the honest answer to "may this answer be applied".
    """
    if token is None:
        return False
    result = session.execute(
        sa.update(Transfer)
        .where(Transfer.id == transfer.id, Transfer.dispatch_claim_token == token)
        .values(dispatch_claimed_at=None, dispatch_claimed_by=None, dispatch_claim_token=None)
    )
    session.flush()
    released = result.rowcount == 1
    if released:
        session.refresh(transfer)
    return released


def _worker_label() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:64]


def _reserve_for_retry(
    session: Session, transfer: Transfer, cycle: PayCycle
) -> str:
    """Re-take funds a previous attempt returned, before sending again.

    Returns ``"already"`` when the funds are still reserved from the first attempt,
    ``"reserved"`` when they were taken again, ``"unfunded"`` when the account
    cannot cover the payout and ``"ineligible"`` when another transaction settled
    or parked the transfer while this one was getting ready. Only ``"already"`` and
    ``"reserved"`` allow a send.

    The transfer row is locked before the account, never after it: that is the
    documented order, and taking them the other way round is what a reconciliation
    decision does in reverse.
    """
    lock_transfer(session, transfer)
    if transfer.status in SETTLED_STATUSES:
        return "ineligible"
    if transfer.reversal_transaction_id is None:
        # Still reserved from the first attempt: nothing to take back.
        return "already"

    account_id = _collection_account_id(session, cycle)
    ledger.lock_account(session, account_id)
    available = ledger.account_balance(session, account_id)
    if available < transfer.amount_minor:
        transfer.next_attempt_at = _backoff(transfer.attempts)
        transfer.last_error = (
            f"funds for a retry are not available: {available} < {transfer.amount_minor}"
        )[:300]
        session.flush()
        return "unfunded"

    previous_reversal = transfer.reversal_transaction_id
    transfer.reversal_transaction_id = None
    _post_commitment(session, transfer, cycle)
    audit.record_audit(
        session,
        action="transfer.reserved_again",
        entity_type="transfer",
        actor_user_id=transfer.user_id,
        entity_id=transfer.id,
        detail={
            "attempt": transfer.attempts,
            "amount_minor": transfer.amount_minor,
            "previous_reversal_transaction_id": str(previous_reversal),
            "ledger_transaction_id": str(transfer.ledger_transaction_id),
        },
    )
    session.flush()
    return "reserved"


def dispatch(
    session: Session,
    transfer: Transfer,
    *,
    provider: PaymentProvider | None = None,
    cycle: PayCycle | None = None,
) -> Transfer:
    """Send, or verify, one transfer.

    A transfer that is already ``processing`` is *verified* first. Only a provider
    that clearly has no record of the reference (``failed`` on verify) allows the
    instruction to be sent again, and even then under the same reference.
    """
    provider = provider or get_transfer_provider()
    cycle = cycle or session.get(PayCycle, transfer.pay_cycle_id)
    assert cycle is not None

    # Global lock order: cycle, then transfer. The cycle is taken first so a webhook
    # (which needs both to refresh the cycle status) and a retry can never hold each
    # other's next lock.
    lock_cycle(session, cycle.id)

    # The copy this was called with may already be out of date: a webhook can have
    # parked or settled the transfer since it was loaded. Lock the row and decide
    # from what is committed, never from the caller's snapshot.
    lock_transfer(session, transfer)
    if transfer.status in SETTLED_STATUSES:
        return transfer
    claim_token = _claim_dispatch(session, transfer)
    if claim_token is None:
        # Another worker holds a live claim on this attempt. Its provider call is in
        # flight or about to be; sending as well would be a second payout attempt for
        # the same money.
        return transfer

    from app.models.beneficiary import Beneficiary

    beneficiary = session.get(Beneficiary, transfer.beneficiary_id)
    if beneficiary is None or not beneficiary.provider_recipient_code:
        transfer.status = TransferStatus.FAILED
        transfer.last_error = "beneficiary has no provider recipient code"
        session.flush()
        # No provider call was made and this transfer is terminal, so the claim has
        # nothing left to protect. Leaving it set would hold the row until the lease
        # aged out for no reason, and put a token on a transfer nobody will send again.
        _release_dispatch(session, transfer, claim_token)
        return transfer

    if transfer.status is TransferStatus.PROCESSING:
        # Verifying is a read. Release the transfer lock before the network call, so
        # a webhook arriving for this transfer is not made to wait behind it, and
        # re-check the state under the lock afterwards instead of assuming it held.
        reference = transfer.provider_reference
        session.commit()
        lease_lost = False
        try:
            with DispatchLease(
                transfer.id,
                claim_token,
                lease_seconds=get_settings().transfer_dispatch_lease_seconds,
            ) as lease:
                verification = provider.verify_transfer(reference)
            lease_lost = lease.lost
        except Exception as exc:
            lock_transfer(session, transfer)
            # The verification never produced an answer, so the claim has done its
            # job: give it back, if it is still ours, instead of leaving it to age.
            _release_dispatch(session, transfer, claim_token)
            if transfer.status in SETTLED_STATUSES:
                return transfer
            transfer.next_attempt_at = _backoff(transfer.attempts)
            # Inconclusive covers both shapes: a call that never got an answer and an
            # API-level rejection such as 401 or 429. Neither says whether the payout
            # happened, so the transfer keeps its commitment and is verified again.
            transfer.last_error = f"verification inconclusive: {str(exc)[:200]}"
            session.flush()
            return transfer
        if lease_lost:
            # Ownership could not be confirmed while the verification was in flight:
            # another worker may own this transfer now. Apply nothing and release
            # nothing; the answer stays readable through the provider's own record.
            return transfer
        if verification.outcome is not TransferOutcome.FAILED:
            applied = apply_result(
                session,
                transfer,
                verification,
                cycle=cycle,
                from_verification=True,
                expected_token=claim_token,
            )
            # The answer is in, so this worker's attempt is over whether the transfer
            # settled or is still processing. A claim left behind would block every
            # other worker from verifying it again until the lease aged out, and on a
            # settled transfer it would leave a token on a row nobody will dispatch.
            # The release is conditional on the token, so a worker that lost the claim
            # to a successor cannot clear the successor's.
            _release_dispatch(session, applied, claim_token)
            return applied
        # The provider has no record of it, so sending again cannot double-pay.
        lock_transfer(session, transfer)
        if transfer.status in SETTLED_STATUSES:
            # A webhook settled it while the verification was in flight. Nothing more
            # to send, and the claim is no longer protecting anything.
            _release_dispatch(session, transfer, claim_token)
            return transfer
        transfer.status = TransferStatus.PENDING

    transfer.attempts += 1

    # A retry sends money again, so it must hold the funds again first. The previous
    # attempt returned them on failure; taking them back happens under the same
    # account lock the execution path uses, and if the money is no longer there the
    # attempt is not sent at all rather than sent unreserved.
    reservation = _reserve_for_retry(session, transfer, cycle)
    if reservation in {"ineligible", "unfunded"}:
        _release_dispatch(session, transfer, claim_token)
        return transfer

    # Release every lock before the network call, always: the transfer row and the
    # collection account. A provider that takes seconds would otherwise block this
    # transfer's webhook, including the reversal or late success for the very
    # transfer being sent. The reservation is committed, so nothing can spend those
    # funds while the call is in flight.
    session.commit()
    # Committing released the locks, so the state can have moved: another
    # transaction may have parked the transfer while the reservation was being
    # written. Read it again and refuse to send if it is no longer sendable. The
    # send also reuses the same provider reference, so even a change that lands
    # between this check and the call cannot pay the beneficiary twice: a provider
    # returns its first answer for a repeated reference.
    session.refresh(transfer)
    if not _is_sendable(transfer):
        _release_dispatch(session, transfer, claim_token)
        return transfer

    lease_lost = False
    try:
        with DispatchLease(
            transfer.id,
            claim_token,
            lease_seconds=get_settings().transfer_dispatch_lease_seconds,
        ) as lease:
            result = provider.initiate_transfer(
                recipient_code=beneficiary.provider_recipient_code,
                amount_minor=transfer.amount_minor,
                reference=transfer.provider_reference,
                reason=f"PaySplit payout {cycle.period_key}",
            )
        lease_lost = lease.lost
    except Exception as exc:
        # Transport failure: outcome unknown, so record it and verify later.
        result = TransferResult(
            outcome=TransferOutcome.UNKNOWN,
            provider_reference=transfer.provider_reference,
            message=f"provider call failed: {str(exc)[:200]}",
        )
    if lease_lost:
        # The claim was taken over while this call was in flight: another worker owns
        # the attempt now, so this answer is not applied. It stays in the provider's
        # record and the next verification reads it from there.
        return transfer

    # The attempt this answer belongs to. If the claim expires while the provider is
    # still thinking, another worker may take over and advance the transfer; this
    # number is what stops the late answer from being written over that work.
    attempt = transfer.attempts
    applied = apply_result(
        session,
        transfer,
        result,
        cycle=cycle,
        expected_attempt=attempt,
        expected_token=claim_token,
    )
    _release_dispatch(session, applied, claim_token)
    return applied


def settle_by_reference(
    session: Session, reference: str, outcome: TransferOutcome, *, message: str | None = None
) -> Transfer:
    """Apply a provider webhook to the transfer it refers to."""
    # Global lock order: cycle, then transfer. The cycle has to be found without a
    # lock first, because the transfer row is what says which cycle it belongs to;
    # both rows are then re-read under their locks before anything is decided.
    cycle_id = session.scalar(
        sa.select(Transfer.pay_cycle_id).where(Transfer.provider_reference == reference)
    )
    if cycle_id is None and not session.scalar(
        sa.select(sa.func.count()).select_from(Transfer).where(
            Transfer.provider_reference == reference
        )
    ):
        raise NotFound("transfer not found")
    if cycle_id is not None:
        lock_cycle(session, cycle_id)
    transfer = session.scalar(
        sa.select(Transfer)
        .where(Transfer.provider_reference == reference)
        .with_for_update()
    )
    if transfer is None:
        raise NotFound("transfer not found")
    if transfer.status is TransferStatus.SUCCESS and outcome is TransferOutcome.SUCCESS:
        return transfer  # idempotent
    result = TransferResult(
        outcome=outcome, provider_reference=reference, message=message
    )
    return apply_result(session, transfer, result)


def due_transfers(session: Session, *, limit: int = 50) -> list[Transfer]:
    now = datetime.now(UTC)
    stale_before = now - timedelta(
        seconds=get_settings().transfer_dispatch_lease_seconds
    )
    return list(
        session.scalars(
            sa.select(Transfer)
            .where(
                Transfer.status.in_([TransferStatus.PENDING, TransferStatus.PROCESSING]),
                sa.or_(Transfer.next_attempt_at.is_(None), Transfer.next_attempt_at <= now),
                # A transfer whose dispatch is in flight is not due: another worker
                # owns the call, and picking it up would be a second payout attempt.
                sa.or_(
                    Transfer.dispatch_claimed_at.is_(None),
                    Transfer.dispatch_claimed_at < stale_before,
                ),
            )
            .order_by(Transfer.created_at)
            .limit(limit)
        ).all()
    )


def list_transfers(session: Session, user_id: uuid.UUID, *, limit: int = 100) -> list[Transfer]:
    return list(
        session.scalars(
            sa.select(Transfer)
            .where(Transfer.user_id == user_id)
            .order_by(Transfer.created_at.desc())
            .limit(limit)
        ).all()
    )


def get_transfer(session: Session, transfer_id: str) -> Transfer | None:
    """Look a transfer up by id, refusing anything that is not a uuid."""
    try:
        identifier = uuid.UUID(str(transfer_id))
    except (ValueError, AttributeError):
        return None
    return session.get(Transfer, identifier)


def list_reconciliations(session: Session) -> list[dict]:
    """Every parked transfer with the evidence an operator needs to decide."""
    transfers = session.scalars(
        sa.select(Transfer)
        .where(Transfer.status == TransferStatus.RECONCILIATION_REQUIRED)
        .order_by(Transfer.created_at)
    ).all()
    return [
        {
            "transfer_id": str(transfer.id),
            "amount_minor": transfer.amount_minor,
            "provider_reference": transfer.provider_reference,
            "provider_transfer_code": transfer.provider_transfer_code,
            "pay_cycle_id": str(transfer.pay_cycle_id),
            "last_error": transfer.last_error,
            "detail": transfer.reconciliation_detail,
        }
        for transfer in transfers
    ]
