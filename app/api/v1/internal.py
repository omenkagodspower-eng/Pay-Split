"""Internal operations: the scheduler tick and reconciliation decisions.

Two different authorities, deliberately:

* the **scheduler** is authenticated with ``X-Internal-Secret``. It may run due
  work and it may retry a payout under the same reference. It may **not** decide
  that money moved.
* a **reconciliation operator** is authenticated with a bearer token from
  ``RECONCILIATION_OPERATORS``, and the operator name is resolved from that token
  rather than taken from the request body. Booking a payout after the fact is a
  financial decision with a person's name on it, so it needs a credential that
  identifies the person, not a shared job secret and not a typed name.

Neither route is a user route, and both are kept out of the public OpenAPI
schema: an operational surface should not be discoverable from the docs a
client reads.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AuthenticationError, NotFound, PermissionDenied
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


def require_reconciliation_operator(
    authorization: str | None = Header(default=None),
) -> str:
    """Authenticate a reconciliation operator and return their identity.

    The name comes from the token, never from the request, so a decision cannot be
    attributed to somebody who did not make it. Every configured token is compared
    in constant time, including after a match, so the response time does not say
    which part of a token was right.
    """
    operators = get_settings().reconciliation_operator_tokens
    if not operators:
        raise PermissionDenied(
            "reconciliation is not configured on this deployment: set "
            "RECONCILIATION_OPERATORS"
        )
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError("a reconciliation operator token is required")

    presented = token.strip()
    matched: str | None = None
    for name, expected in operators.items():
        if hmac.compare_digest(expected, presented) and matched is None:
            matched = name
    if matched is None:
        raise PermissionDenied("invalid reconciliation operator token")
    return matched


@router.post("/jobs/tick", response_model=TickOut, dependencies=[Depends(_require_internal_secret)])
def tick(session: Session = Depends(get_db)) -> TickOut:
    """Run one pass of due work: recover, execute cycles, retry transfers, email."""
    return TickOut(**scheduler.run_tick(session))


@router.get("/jobs/status", dependencies=[Depends(_require_internal_secret)])
def status_view(session: Session = Depends(get_db)) -> dict:
    return scheduler.due_counts(session)


@router.get(
    "/reconciliations",
    dependencies=[Depends(require_reconciliation_operator)],
    include_in_schema=False,
)
def open_reconciliations(session: Session = Depends(get_db)) -> list[dict]:
    """Every transfer waiting for a person. Read-only."""
    return transfer_service.list_reconciliations(session)


@router.post(
    "/reconciliations/{transfer_id}",
    response_model=TransferReconciliationOut,
    include_in_schema=False,
)
def decide_reconciliation(
    transfer_id: str,
    decision: TransferReconciliationIn,
    operator: str = Depends(require_reconciliation_operator),
    session: Session = Depends(get_db),
) -> TransferReconciliationOut:
    """Record a person's decision about a parked payout.

    ``restore_commitment`` books the payout the provider reported, and is refused
    when the transfer's own collection account cannot cover it. The balance check
    and the posting hold a lock on that account, so two decisions cannot spend the
    same money.
    ``leave_unresolved`` records the review and changes nothing.

    The operator identity is the one the token authenticates, and it is what the
    audit trail records. Repeating a decision on a settled transfer returns it
    unchanged: this endpoint cannot post a second commitment.
    """
    transfer = transfer_service.get_transfer(session, transfer_id)
    if transfer is None:
        raise NotFound("transfer not found")
    before = transfer.status
    transfer = transfer_service.resolve_reconciliation(
        session,
        transfer,
        decision=decision.decision,
        operator=operator,
        note=decision.note,
    )
    # The session dependency commits once this handler returns, which is what
    # releases the account lock: the decision and its lock end together.
    session.flush()
    session.refresh(transfer)
    return TransferReconciliationOut(
        transfer_id=str(transfer.id),
        status=transfer.status,
        amount_minor=transfer.amount_minor,
        provider_reference=transfer.provider_reference,
        detail=transfer.reconciliation_detail,
        changed=transfer.status is not before,
    )
