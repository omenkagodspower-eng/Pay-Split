from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.errors import NotFound
from app.db.session import get_db
from app.models.cycle import PayCycle, Transfer
from app.models.user import User
from app.schemas.cycle import PayCycleOut, ReconciliationOut, TransferOut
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
