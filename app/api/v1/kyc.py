from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, limit_by_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.kyc import (
    BvnRequest,
    KycAttemptOut,
    KycStatusOut,
    LivenessSessionOut,
    NinRequest,
)
from app.services import kyc_service

router = APIRouter(prefix="/kyc", tags=["kyc"])


def _attempt_out(attempt) -> KycAttemptOut:
    return KycAttemptOut(
        id=str(attempt.id),
        check_type=attempt.check_type,
        status=attempt.status,
        bvn_last4=attempt.bvn_last4,
        nin_last4=attempt.nin_last4,
        failure_reason=attempt.failure_reason,
        verified_at=attempt.verified_at,
        created_at=attempt.created_at,
    )


@router.get("/status", response_model=KycStatusOut)
def kyc_status(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
) -> KycStatusOut:
    """Verification level and the limits it unlocks. No identifiers are returned."""
    summary = kyc_service.summary(session, user)
    return KycStatusOut(
        tier=summary.tier,
        status=summary.status,
        checks={"bvn": summary.bvn, "nin": summary.nin, "liveness": summary.liveness},
        daily_limit_minor=summary.daily_limit_minor,
        per_transaction_limit_minor=summary.per_transaction_limit_minor,
        can_disburse=summary.daily_limit_minor > 0,
    )


@router.post(
    "/verifications/bvn",
    response_model=KycAttemptOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_by_user("kyc", limit_setting="rate_limit_kyc_per_window"))],
)
def verify_bvn(
    payload: BvnRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    """Check a BVN with the provider.

    The submitted number is a request to check, never proof: the tier only moves
    if the provider confirms the record.
    """
    return _attempt_out(kyc_service.verify_bvn(session, user, payload.bvn))


@router.post(
    "/verifications/nin",
    response_model=KycAttemptOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_by_user("kyc", limit_setting="rate_limit_kyc_per_window"))],
)
def verify_nin(
    payload: NinRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return _attempt_out(kyc_service.verify_nin(session, user, payload.nin))


@router.post(
    "/verifications/liveness",
    response_model=LivenessSessionOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_by_user("kyc", limit_setting="rate_limit_kyc_per_window"))],
)
def start_liveness(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    """Open a liveness session. The result arrives by signed webhook."""
    data = kyc_service.start_liveness(session, user)
    return LivenessSessionOut(
        reference=data["reference"],
        widget_url=data.get("widget_url"),
        status=user.kyc_status,
    )


@router.get("/verifications", response_model=list[KycAttemptOut])
def list_verifications(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    return [_attempt_out(item) for item in kyc_service.list_attempts(session, user)]
