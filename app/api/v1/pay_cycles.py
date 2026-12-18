from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.errors import Conflict, NotFound
from app.db.session import get_db
from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle, Transfer
from app.models.enums import EntryDirection, PayCycleStatus, TransactionKind
from app.models.ledger import LedgerAccount, LedgerEntry, LedgerTransaction
from app.models.user import User
from app.schemas.cycle import (
    PayCycleOut,
    ReceiptOut,
    ReconciliationOut,
    TransactionOut,
    TransactionPage,
    TransferOut,
)
from app.services import execution_service, transfer_service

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


def _has_posted_inflow(session: Session, cycle: PayCycle) -> bool:
    """True when a posted salary-inflow credit backs this cycle exactly.

    The endpoint never posts money. It only accepts a cycle that an inbound
    payment already funded: a SALARY_INFLOW transaction, posted, crediting the
    cycle's own collection ledger account, for exactly the cycle's gross amount.
    """
    if cycle.collection_account_id is None or cycle.gross_in_minor <= 0:
        return False
    account = session.get(CollectionAccount, cycle.collection_account_id)
    if account is None or account.ledger_account_id is None:
        return False
    if account.user_id != cycle.user_id:
        return False
    entry = session.scalar(
        sa.select(LedgerEntry.id)
        .join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
        .where(
            LedgerEntry.account_id == account.ledger_account_id,
            LedgerEntry.direction == EntryDirection.CREDIT,
            LedgerEntry.amount_minor == cycle.gross_in_minor,
            LedgerTransaction.kind == TransactionKind.SALARY_INFLOW,
            LedgerTransaction.posted_at.is_not(None),
        )
    )
    return entry is not None


@router.post("/pay-cycles/{cycle_id}/execute", response_model=PayCycleOut)
def execute_existing_cycle(
    cycle_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> PayCycleOut:
    """Distribute a pay cycle that a verified inbound payment already created.

    No amount is accepted, so this route cannot create money. The cycle must be
    the caller's own, still pending, and backed by a posted salary-inflow credit
    matching its collection account and gross amount. Distribution is delegated
    to ``execution_service.execute_cycle``, preserving its claim, locking,
    idempotency and ledger behaviour.
    """
    cycle = session.scalar(
        sa.select(PayCycle).where(PayCycle.id == cycle_id, PayCycle.user_id == user.id)
    )
    if cycle is None:
        raise NotFound("pay cycle not found")

    if not _has_posted_inflow(session, cycle):
        raise Conflict("pay cycle has no verified salary inflow")

    if cycle.status != PayCycleStatus.PENDING:
        raise Conflict("pay cycle is not pending")

    execution_service.execute_cycle(session, cycle.id, fence=execution_service.NO_FENCE)

    refreshed = session.get(PayCycle, cycle.id)
    assert refreshed is not None
    return _cycle_out(session, refreshed)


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


def _transaction_out(
    entry: LedgerEntry, txn: LedgerTransaction, account: LedgerAccount
) -> TransactionOut:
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
