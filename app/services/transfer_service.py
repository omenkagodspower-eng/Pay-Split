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

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import Conflict, NotFound, ValidationError
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransferStatus,
)
from app.providers.base import PaymentProvider, TransferOutcome, TransferResult
from app.providers.registry import get_payment_provider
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


def lock_transfer(session: Session, transfer: Transfer) -> Transfer:
    """Take the transfer row lock, first in the documented lock order.

    Every money path takes locks in the order cycle, transfer, collection account,
    wallet. The transfer is always first among the rows a retry and a decision can
    both want, because the account lock is what they compete for second: a retry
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
    """
    transfer.status = TransferStatus.RECONCILIATION_REQUIRED
    transfer.next_attempt_at = None
    transfer.last_error = f"reconciliation required: {reason}"[:300]
    transfer.reconciliation_detail = {
        "reason": reason,
        "amount_minor": transfer.amount_minor,
        "collection_account_balance_minor": available_local,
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

    # Lock the transfer row first, then the account. Always in that order, so two
    # decisions can never deadlock, and a second decision on the same transfer sees
    # the first one's committed status instead of acting on a stale copy.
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
    if from_verification:
        lock_transfer(session, transfer)
        if transfer.status in SETTLED_STATUSES:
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
    provider = provider or get_payment_provider()
    cycle = cycle or session.get(PayCycle, transfer.pay_cycle_id)
    assert cycle is not None

    # The copy this was called with may already be out of date: a webhook can have
    # parked or settled the transfer since it was loaded. Lock the row and decide
    # from what is committed, never from the caller's snapshot.
    lock_transfer(session, transfer)
    if transfer.status in SETTLED_STATUSES:
        return transfer

    from app.models.beneficiary import Beneficiary

    beneficiary = session.get(Beneficiary, transfer.beneficiary_id)
    if beneficiary is None or not beneficiary.provider_recipient_code:
        transfer.status = TransferStatus.FAILED
        transfer.last_error = "beneficiary has no provider recipient code"
        session.flush()
        return transfer

    if transfer.status is TransferStatus.PROCESSING:
        # Verifying is a read. Release the transfer lock before the network call, so
        # a webhook arriving for this transfer is not made to wait behind it, and
        # re-check the state under the lock afterwards instead of assuming it held.
        reference = transfer.provider_reference
        session.commit()
        try:
            verification = provider.verify_transfer(reference)
        except Exception as exc:
            lock_transfer(session, transfer)
            if transfer.status in SETTLED_STATUSES:
                return transfer
            transfer.next_attempt_at = _backoff(transfer.attempts)
            transfer.last_error = f"verification unavailable: {str(exc)[:200]}"
            session.flush()
            return transfer
        if verification.outcome is not TransferOutcome.FAILED:
            return apply_result(
                session, transfer, verification, cycle=cycle, from_verification=True
            )
        # The provider has no record of it, so sending again cannot double-pay.
        lock_transfer(session, transfer)
        if transfer.status in SETTLED_STATUSES:
            return transfer
        transfer.status = TransferStatus.PENDING

    transfer.attempts += 1

    # A retry sends money again, so it must hold the funds again first. The previous
    # attempt returned them on failure; taking them back happens under the same
    # account lock the execution path uses, and if the money is no longer there the
    # attempt is not sent at all rather than sent unreserved.
    reservation = _reserve_for_retry(session, transfer, cycle)
    if reservation in {"ineligible", "unfunded"}:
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
        return transfer

    try:
        result = provider.initiate_transfer(
            recipient_code=beneficiary.provider_recipient_code,
            amount_minor=transfer.amount_minor,
            reference=transfer.provider_reference,
            reason=f"PaySplit payout {cycle.period_key}",
        )
    except Exception as exc:
        # Transport failure: outcome unknown, so record it and verify later.
        result = TransferResult(
            outcome=TransferOutcome.UNKNOWN,
            provider_reference=transfer.provider_reference,
            message=f"provider call failed: {str(exc)[:200]}",
        )
    return apply_result(session, transfer, result, cycle=cycle)


def settle_by_reference(
    session: Session, reference: str, outcome: TransferOutcome, *, message: str | None = None
) -> Transfer:
    """Apply a provider webhook to the transfer it refers to."""
    # Lock the transfer before anything else it touches, so a webhook and a retry
    # cannot each act on their own stale copy of the same transfer row.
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
    return list(
        session.scalars(
            sa.select(Transfer)
            .where(
                Transfer.status.in_([TransferStatus.PENDING, TransferStatus.PROCESSING]),
                sa.or_(Transfer.next_attempt_at.is_(None), Transfer.next_attempt_at <= now),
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
