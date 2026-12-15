"""Identity verification.

The single rule this module exists to enforce: a user is never verified because
they said so. A verification flag is only set from a provider result, either a
direct API answer or a signature-verified webhook. Anything the client sends is
treated as a request to check, never as proof.

Sensitive identifiers are never stored. Only the last four digits and a keyed
hash are kept, so an operator reading the table learns that a check happened
without learning the BVN or NIN.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import NotFound, ProviderError, ValidationError
from app.models.enums import KycCheckType, KycStatus, KycTier
from app.models.kyc import KycVerification
from app.models.user import User
from app.providers.base import IdentityCheckResult, KycProvider
from app.providers.registry import get_kyc_provider
from app.services import audit, limits, notification_service

BVN_LENGTH = 11
NIN_LENGTH = 11


def _hash_identifier(value: str) -> str:
    """Keyed hash so the same BVN can be matched without being stored."""
    key = get_settings().jwt_secret.encode("utf-8")
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _last4(value: str) -> str:
    return value[-4:]


def _assert_digits(value: str, length: int, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned.isdigit() or len(cleaned) != length:
        raise ValidationError(f"{label} must be exactly {length} digits")
    return cleaned


def _new_attempt(
    session: Session, user: User, check_type: KycCheckType
) -> KycVerification:
    attempt = KycVerification(
        user_id=user.id,
        provider="dojah",
        reference_id=f"{check_type.value}_{uuid.uuid4().hex}",
        check_type=check_type,
        status=KycStatus.PENDING,
    )
    session.add(attempt)
    session.flush()
    return attempt


def _record_outcome(
    session: Session,
    user: User,
    attempt: KycVerification,
    result: IdentityCheckResult,
    *,
    check_type: KycCheckType,
    identifier: str | None,
) -> KycVerification:
    """Apply a provider result. This is the only path that sets a verified flag."""
    # The last four digits are kept whether the check passed or failed: an audit
    # of failed attempts is useless if it cannot say what was attempted.
    if identifier and check_type is KycCheckType.BVN:
        attempt.bvn_last4 = _last4(identifier)
    elif identifier and check_type is KycCheckType.NIN:
        attempt.nin_last4 = _last4(identifier)

    if result.verified:
        if check_type is KycCheckType.BVN:
            attempt.bvn_verified = True
        elif check_type is KycCheckType.NIN:
            attempt.nin_verified = True
        else:
            attempt.liveness_verified = True
        attempt.status = KycStatus.VERIFIED
        attempt.verified_at = sa.func.now()
        attempt.failure_reason = None
    else:
        attempt.status = KycStatus.FAILED
        attempt.failure_reason = (result.message or "verification failed")[:300]

    if identifier:
        attempt.identifier_hash = _hash_identifier(identifier)
    # Only non-identifying provider detail is persisted.
    attempt.provider_payload = {"provider_reference": result.reference, "matched": result.verified}
    session.flush()

    previous_tier = user.kyc_tier
    new_tier = recompute_tier(session, user)
    audit.record_audit(
        session,
        action=f"kyc.{check_type.value}.{'passed' if result.verified else 'failed'}",
        entity_type="kyc_verification",
        actor_user_id=user.id,
        entity_id=attempt.id,
        detail={
            "tier_before": previous_tier.value,
            "tier_after": new_tier.value,
            "last4": attempt.bvn_last4 or attempt.nin_last4,
        },
    )
    notification_service.enqueue(
        session,
        template="kyc_verified" if result.verified else "kyc_failed",
        recipient=user.email,
        context={"name": user.full_name, "tier": new_tier.value, "check": check_type.value},
    )
    return attempt


def _provider_call(session: Session, user: User, attempt: KycVerification, call) -> KycVerification:
    """Run a provider call and turn any failure into a recorded, non-verified state."""
    try:
        return call()
    except Exception as exc:  # provider failure must never grant access
        attempt.status = KycStatus.FAILED
        attempt.failure_reason = f"provider unavailable: {str(exc)[:200]}"
        recompute_tier(session, user)
        # Commit the failed attempt before raising: the request will roll back, and
        # an audit trail that disappears on error is not an audit trail.
        session.commit()
        raise ProviderError(
            "the identity provider could not be reached; try again shortly"
        ) from exc


def verify_bvn(
    session: Session, user: User, bvn: str, *, provider: KycProvider | None = None
) -> KycVerification:
    value = _assert_digits(bvn, BVN_LENGTH, "BVN")
    provider = provider or get_kyc_provider()
    attempt = _new_attempt(session, user, KycCheckType.BVN)
    result = _provider_call(
        session,
        user,
        attempt,
        lambda: provider.verify_bvn(value, full_name=user.full_name),
    )
    return _record_outcome(
        session, user, attempt, result, check_type=KycCheckType.BVN, identifier=value
    )


def verify_nin(
    session: Session, user: User, nin: str, *, provider: KycProvider | None = None
) -> KycVerification:
    value = _assert_digits(nin, NIN_LENGTH, "NIN")
    provider = provider or get_kyc_provider()
    attempt = _new_attempt(session, user, KycCheckType.NIN)
    result = _provider_call(
        session,
        user,
        attempt,
        lambda: provider.verify_nin(value, full_name=user.full_name),
    )
    return _record_outcome(
        session, user, attempt, result, check_type=KycCheckType.NIN, identifier=value
    )


def start_liveness(session: Session, user: User, *, provider: KycProvider | None = None) -> dict:
    """Open a hosted liveness session. The outcome arrives by webhook."""
    provider = provider or get_kyc_provider()
    attempt = _new_attempt(session, user, KycCheckType.LIVENESS)
    session_data = _provider_call(
        session,
        user,
        attempt,
        lambda: provider.liveness_session(user_id=str(user.id), reference=attempt.reference_id),
    )
    audit.record_audit(
        session,
        action="kyc.liveness.started",
        entity_type="kyc_verification",
        actor_user_id=user.id,
        entity_id=attempt.id,
    )
    return {
        "reference": attempt.reference_id,
        "widget_url": session_data.get("widget_url"),
        "status": attempt.status.value,
    }


def complete_liveness(
    session: Session, reference: str, *, passed: bool, reason: str | None = None
) -> KycVerification:
    """Apply a liveness outcome that arrived through a verified webhook."""
    attempt = session.scalar(
        sa.select(KycVerification).where(KycVerification.reference_id == reference)
    )
    if attempt is None:
        raise NotFound("verification attempt not found")
    if attempt.check_type is not KycCheckType.LIVENESS:
        raise ValidationError("this reference is not a liveness check")
    if attempt.status is KycStatus.VERIFIED and passed:
        return attempt  # idempotent: a repeated callback changes nothing
    user = session.get(User, attempt.user_id)
    if user is None:  # pragma: no cover - FK guarantees the user exists
        raise NotFound("user not found")
    result = IdentityCheckResult(
        verified=passed, reference=reference, message=reason or ("passed" if passed else "failed")
    )
    return _record_outcome(
        session, user, attempt, result, check_type=KycCheckType.LIVENESS, identifier=None
    )


def has_passed(session: Session, user: User, check_type: KycCheckType) -> bool:
    column = {
        KycCheckType.BVN: KycVerification.bvn_verified,
        KycCheckType.NIN: KycVerification.nin_verified,
        KycCheckType.LIVENESS: KycVerification.liveness_verified,
    }[check_type]
    return bool(
        session.scalar(
            sa.select(sa.func.count())
            .select_from(KycVerification)
            .where(KycVerification.user_id == user.id, column.is_(True))
        )
    )


def recompute_tier(session: Session, user: User) -> KycTier:
    """Derive the tier from recorded provider outcomes and persist it."""
    bvn = has_passed(session, user, KycCheckType.BVN)
    nin = has_passed(session, user, KycCheckType.NIN)
    liveness = has_passed(session, user, KycCheckType.LIVENESS)

    if bvn and nin and liveness:
        tier = KycTier.FULL
    elif bvn:
        tier = KycTier.BVN
    else:
        tier = KycTier.NONE

    pending = session.scalar(
        sa.select(sa.func.count())
        .select_from(KycVerification)
        .where(
            KycVerification.user_id == user.id,
            KycVerification.status == KycStatus.PENDING,
        )
    )
    failed = session.scalar(
        sa.select(KycVerification.status)
        .where(KycVerification.user_id == user.id)
        .order_by(KycVerification.created_at.desc())
        .limit(1)
    )

    if tier is not KycTier.NONE:
        status = KycStatus.VERIFIED
    elif pending:
        status = KycStatus.PENDING
    elif failed is KycStatus.FAILED:
        status = KycStatus.FAILED
    else:
        status = KycStatus.UNVERIFIED

    user.kyc_tier = tier
    user.kyc_status = status
    session.flush()
    return tier


@dataclass(frozen=True)
class KycSummary:
    tier: KycTier
    status: KycStatus
    bvn: bool
    nin: bool
    liveness: bool
    daily_limit_minor: int
    per_transaction_limit_minor: int


def summary(session: Session, user: User) -> KycSummary:
    config = limits.get_limits(session, user.kyc_tier)
    return KycSummary(
        tier=user.kyc_tier,
        status=user.kyc_status,
        bvn=has_passed(session, user, KycCheckType.BVN),
        nin=has_passed(session, user, KycCheckType.NIN),
        liveness=has_passed(session, user, KycCheckType.LIVENESS),
        daily_limit_minor=config.daily_disbursement_limit_minor,
        per_transaction_limit_minor=config.per_transaction_limit_minor,
    )


def list_attempts(session: Session, user: User, *, limit: int = 50) -> list[KycVerification]:
    return list(
        session.scalars(
            sa.select(KycVerification)
            .where(KycVerification.user_id == user.id)
            .order_by(KycVerification.created_at.desc())
            .limit(limit)
        ).all()
    )
