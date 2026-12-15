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
from app.core.errors import Conflict, NotFound
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransferStatus,
)
from app.providers.base import PaymentProvider, TransferOutcome, TransferResult
from app.providers.registry import get_payment_provider
from app.services import audit, ledger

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


def _collection_account_id(session: Session, cycle: PayCycle) -> uuid.UUID:
    from app.models.collection import CollectionAccount

    account = session.get(CollectionAccount, cycle.collection_account_id)
    if account is None or account.ledger_account_id is None:  # pragma: no cover
        raise Conflict("pay cycle has no collection account")
    return account.ledger_account_id


def _post_commitment(session: Session, transfer: Transfer, cycle: PayCycle) -> None:
    """Record that the funds have left the collection account."""
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    transaction = ledger.post_transaction(
        session,
        kind=TransactionKind.SPLIT_DISBURSEMENT,
        reference=f"payout:{transfer.provider_reference}"[:80],
        idempotency_key=f"payout:{transfer.provider_reference}"[:120],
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
        reference=f"reversal:{transfer.provider_reference}"[:80],
        idempotency_key=f"reversal:{transfer.provider_reference}"[:120],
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


def _recommit(session: Session, transfer: Transfer, cycle: PayCycle) -> None:
    """Restore a commitment that a reversal had returned.

    This is what a success arriving after a failure means: the provider is the
    authority on whether money moved, so the ledger follows the provider. The
    reversal is left in place and a new transaction is posted, because editing
    history would hide that the money once came back.

    Without this the transfer would read ``success`` while the funds sat in the
    collection account: the beneficiary unpaid, and nothing left to retry.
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
                memo="external payout",
            ),
        ],
    )
    transfer.ledger_transaction_id = transaction.id
    transfer.reversal_transaction_id = None
    session.flush()
    audit.record_audit(
        session,
        action="transfer.reversal_conflict",
        entity_type="transfer",
        actor_user_id=transfer.user_id,
        entity_id=transfer.id,
        detail={
            "resolution": "success after reversal, commitment restored",
            "reversal_transaction_id": str(previous_reversal),
            "recommit_transaction_id": str(transaction.id),
            "amount_minor": transfer.amount_minor,
        },
    )


def apply_result(
    session: Session,
    transfer: Transfer,
    result: TransferResult,
    *,
    cycle: PayCycle | None = None,
) -> Transfer:
    """Apply a provider answer to a transfer and its ledger commitment."""
    cycle = cycle or session.get(PayCycle, transfer.pay_cycle_id)
    assert cycle is not None

    if result.provider_transfer_code:
        transfer.provider_transfer_code = result.provider_transfer_code

    if result.outcome is TransferOutcome.SUCCESS:
        if transfer.reversal_transaction_id is not None:
            _recommit(session, transfer, cycle)
        elif transfer.ledger_transaction_id is None:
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

    # A settled or written-off transfer is never sent again, whatever calls this.
    if transfer.status in (
        TransferStatus.SUCCESS,
        TransferStatus.FAILED,
        TransferStatus.REVERSED,
    ):
        return transfer

    from app.models.beneficiary import Beneficiary

    beneficiary = session.get(Beneficiary, transfer.beneficiary_id)
    if beneficiary is None or not beneficiary.provider_recipient_code:
        transfer.status = TransferStatus.FAILED
        transfer.last_error = "beneficiary has no provider recipient code"
        session.flush()
        return transfer

    if transfer.status is TransferStatus.PROCESSING:
        try:
            verification = provider.verify_transfer(transfer.provider_reference)
        except Exception as exc:
            transfer.next_attempt_at = _backoff(transfer.attempts)
            transfer.last_error = f"verification unavailable: {str(exc)[:200]}"
            session.flush()
            return transfer
        if verification.outcome is not TransferOutcome.FAILED:
            return apply_result(session, transfer, verification, cycle=cycle)
        # The provider has no record of it, so sending again cannot double-pay.
        transfer.status = TransferStatus.PENDING

    transfer.attempts += 1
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
    transfer = session.scalar(
        sa.select(Transfer).where(Transfer.provider_reference == reference)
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
