"""Internal operations: the scheduler tick and reconciliation decisions.

Guarded by a shared secret supplied in the environment. This endpoint is what a
cron job (or the keep-warm ping) calls; it is not a user route.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import NotFound, PermissionDenied
from app.db.session import get_db
from app.schemas.cycle import TickOut, TransferReconciliationIn, TransferReconciliationOut
from app.services import scheduler, transfer_service

router = APIRouter(prefix="/internal", tags=["internal"])


def _require_internal_secret(x_internal_secret: str | None = Header(default=None)) -> None:
    expected = get_settings().internal_job_secret
    if not expected:
        raise PermissionDenied("internal jobs are not configured on this deployment")
    if not x_internal_secret or not hmac.compare_digest(expected, x_internal_secret):
        raise PermissionDenied("invalid internal job secret")


@router.post("/jobs/tick", response_model=TickOut, dependencies=[Depends(_require_internal_secret)])
def tick(session: Session = Depends(get_db)) -> TickOut:
    """Run one pass of due work: recover, execute cycles, retry transfers, email."""
    return TickOut(**scheduler.run_tick(session))


@router.get("/jobs/status", dependencies=[Depends(_require_internal_secret)])
def status_view(session: Session = Depends(get_db)) -> dict:
    return scheduler.due_counts(session)


@router.get(
    "/reconciliations",
    dependencies=[Depends(_require_internal_secret)],
)
def open_reconciliations(session: Session = Depends(get_db)) -> list[dict]:
    """Every transfer waiting for a person. Read-only."""
    return transfer_service.list_reconciliations(session)


@router.post(
    "/reconciliations/{transfer_id}",
    response_model=TransferReconciliationOut,
    dependencies=[Depends(_require_internal_secret)],
)
def decide_reconciliation(
    transfer_id: str,
    decision: TransferReconciliationIn,
    session: Session = Depends(get_db),
) -> TransferReconciliationOut:
    """Record a person's decision about a parked payout.

    ``restore_commitment`` books the payout the provider reported, and is refused
    when the transfer's own collection account cannot cover it.
    ``leave_unresolved`` records the review and changes nothing.

    Repeating a decision on a settled transfer returns it unchanged: this endpoint
    cannot post a second commitment.
    """
    transfer = transfer_service.get_transfer(session, transfer_id)
    if transfer is None:
        raise NotFound("transfer not found")
    before = transfer.status
    transfer = transfer_service.resolve_reconciliation(
        session,
        transfer,
        decision=decision.decision,
        operator=decision.operator,
        note=decision.note,
    )
    session.commit()
    session.refresh(transfer)
    return TransferReconciliationOut(
        transfer_id=str(transfer.id),
        status=transfer.status,
        amount_minor=transfer.amount_minor,
        provider_reference=transfer.provider_reference,
        detail=transfer.reconciliation_detail,
        changed=transfer.status is not before,
    )
