from __future__ import annotations

import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.errors import NotFound
from app.db.session import get_db
from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle, Transfer
from app.models.ledger import LedgerAccount, LedgerEntry, LedgerTransaction
from app.models.user import User
from app.schemas.cycle import (
    ManualCycleIn,
    PayCycleOut,
    ReceiptOut,
    ReconciliationOut,
    TransactionOut,
    TransactionPage,
    TransferOut,
)
from app.services import collection_service, execution_service, transfer_service

router = APIRouter(tags=["pay cycles"])


def _transfer_out(transfer: Transfer) -> TransferOut:
    return TransferOut(
        id=str(transfer.id),
        beneficiary_id=str(transfer.beneficiary_id) if transfer.beneficiary_id else None,
        amount_minor=transfer.amount_minor,
        status=transfer.status,
        provider_reference=transfer.provider_reference,
        provider_transfer_code=transfer.provider_transfer_code,
        attempts=transfer.attempts,
        last_error=transfer.last_error,
        created_at=transfer.created_at,
    )


def _cycle_out(session: Session, cycle: PayCycle) -> PayCycleOut:
    transfers = session.scalars(
        sa.select(Transfer)
        .where(Transfer.pay_cycle_id == cycle.id)
        .order_by(Transfer.created_at)
    ).all()
    # "Unallocated" is what the rule did not assign: a fixed rule can leave a
    # remainder in the collection account, a percentage rule cannot.
    snapshot = cycle.rule_snapshot or {}
    if snapshot.get("mode") == "fixed":
        allocated = sum(
            item.get("fixed_amount_minor") or 0 for item in snapshot.get("items", [])
        )
        unallocated = max(cycle.gross_in_minor - allocated, 0)
    else:
        unallocated = 0
    return PayCycleOut(
        id=str(cycle.id),
        period_key=cycle.period_key,
        status=cycle.status,
        gross_in_minor=cycle.gross_in_minor,
        distributed_minor=cycle.distributed_minor,
        unallocated_minor=unallocated,
        attempts=cycle.attempts,
        failure_reason=cycle.failure_reason,
        executed_at=cycle.executed_at,
        created_at=cycle.created_at,
        transfers=[_transfer_out(transfer) for transfer in transfers],
    )


@router.get("/pay-cycles", response_model=list[PayCycleOut])
def list_cycles(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    cycles = session.scalars(
        sa.select(PayCycle)
        .where(PayCycle.user_id == user.id)
        .order_by(PayCycle.created_at.desc())
    ).all()
    return [_cycle_out(session, cycle) for cycle in cycles]


@router.get("/pay-cycles/{cycle_id}", response_model=PayCycleOut)
def get_cycle(
    cycle_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    cycle = session.scalar(
        sa.select(PayCycle).where(PayCycle.id == cycle_id, PayCycle.user_id == user.id)
    )
    if cycle is None:
        raise NotFound("pay cycle not found")
    return _cycle_out(session, cycle)


@router.get("/pay-cycles/{cycle_id}/reconciliation", response_model=ReconciliationOut)
def reconcile_cycle(
    cycle_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    """Prove the collection account matches what the cycle says it distributed."""
    cycle = session.scalar(
        sa.select(PayCycle).where(PayCycle.id == cycle_id, PayCycle.user_id == user.id)
    )
    if cycle is None:
        raise NotFound("pay cycle not found")
    return ReconciliationOut(**execution_service.reconcile(session, cycle))


@router.get("/transfers", response_model=list[TransferOut])
def list_transfers(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    return [_transfer_out(item) for item in transfer_service.list_transfers(session, user.id)]


# ---------------------------------------------------------------------------
# Manual salary distribution
# ---------------------------------------------------------------------------


@router.post("/pay-cycles", response_model=PayCycleOut, status_code=201)
def create_manual_cycle(
    payload: ManualCycleIn,
    x_idempotency_key: str = Header(alias="X-Idempotency-Key", min_length=1, max_length=100),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> PayCycleOut:
    """Record a manual salary run and distribute it with the existing engine.

    Reuses ``collection_service.record_inflow``, which owns the one-cycle-per-period
    constraint and the inflow ledger posting, and ``execution_service.execute_cycle``,
    which is the only distribution engine. A second run in the same period, or a
    retry with the same key, returns the existing cycle rather than a new one.
    """
    account = session.scalar(
        sa.select(CollectionAccount).where(CollectionAccount.user_id == user.id)
    )
    if account is None:
        raise NotFound("no collection account is set up for this user")

    result = collection_service.record_inflow(
        session,
        account=account,
        amount_minor=payload.amount_minor,
        provider_reference=f"manual:{x_idempotency_key}",
        paid_at=datetime.now(timezone.utc),
    )
    if result.created:
        execution_service.execute_cycle(
            session, result.cycle.id, fence=execution_service.NO_FENCE
        )

    cycle = session.get(PayCycle, result.cycle.id)
    assert cycle is not None
    return _cycle_out(session, cycle)


# ---------------------------------------------------------------------------
# Transaction history and receipts
# ---------------------------------------------------------------------------


def _owned_entries(user: User, extra=None):
    stmt = (
        sa.select(LedgerEntry, LedgerTransaction, LedgerAccount)
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerAccount.owner_user_id == user.id)
    )
    return stmt if extra is None else stmt.where(extra)


def _value(enum_value) -> str:
    return str(getattr(enum_value, "value", enum_value))


def _transaction_out(entry: LedgerEntry, txn: LedgerTransaction, account: LedgerAccount) -> TransactionOut:
    return TransactionOut(
        id=str(entry.id),
        transaction_id=str(txn.id),
        reference=txn.reference,
        description=txn.description,
        kind=_value(txn.kind),
        status=_value(txn.status),
        direction=_value(entry.direction),
        amount_minor=entry.amount_minor,
        currency=txn.currency,
        account_code=account.code,
        posted_at=txn.posted_at,
        created_at=entry.created_at,
    )


@router.get("/transactions", response_model=TransactionPage)
def list_transactions(
    limit: int = 20,
    offset: int = 0,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> TransactionPage:
    """Paginated ledger entries belonging to the caller's own accounts."""
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    total = session.scalar(
        sa.select(sa.func.count())
        .select_from(LedgerEntry)
        .join(LedgerAccount, LedgerAccount.id == LedgerEntry.account_id)
        .where(LedgerAccount.owner_user_id == user.id)
    ) or 0
    rows = session.execute(
        _owned_entries(user)
        .order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return TransactionPage(
        items=[_transaction_out(*row) for row in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.get("/transactions/{entry_id}/receipt", response_model=ReceiptOut)
def get_transaction_receipt(
    entry_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> ReceiptOut:
    """A receipt for one of the caller's own ledger entries."""
    row = session.execute(_owned_entries(user, LedgerEntry.id == entry_id)).first()
    if row is None:
        raise NotFound("transaction not found")
    entry, txn, account = row
    postings = session.scalars(
        sa.select(LedgerEntry)
        .where(LedgerEntry.transaction_id == txn.id)
        .order_by(LedgerEntry.created_at)
    ).all()
    debit = sum(p.amount_minor for p in postings if _value(p.direction) == "debit")
    credit = sum(p.amount_minor for p in postings if _value(p.direction) == "credit")
    return ReceiptOut(
        entry=_transaction_out(entry, txn, account),
        receipt_reference=f"receipt:{txn.reference}",
        postings=[
            {
                "account_id": str(p.account_id),
                "direction": _value(p.direction),
                "amount_minor": p.amount_minor,
            }
            for p in postings
        ],
        balanced=debit == credit,
    )
