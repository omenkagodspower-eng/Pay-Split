"""Verification-based disbursement limits.

The values are provisional assessment defaults, held in a table rather than in
code so they can be changed without a deployment. They are not regulatory limits
and the brief did not specify any.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.errors import LimitExceeded
from app.models.enums import KycTier
from app.models.kyc import LimitsConfig
from app.models.user import User

# Provisional assessment defaults (NGN -> kobo).
DEFAULT_LIMITS: dict[KycTier, tuple[int, int]] = {
    KycTier.NONE: (0, 0),
    KycTier.BVN: (50_000_00, 50_000_00),
    KycTier.FULL: (5_000_000_00, 2_000_000_00),
}


@dataclass(frozen=True)
class LimitCheck:
    tier: KycTier
    daily_limit_minor: int
    per_transaction_limit_minor: int
    disbursed_today_minor: int

    @property
    def remaining_today_minor(self) -> int:
        return max(self.daily_limit_minor - self.disbursed_today_minor, 0)


def ensure_default_limits(session: Session) -> None:
    existing = {
        row.tier
        for row in session.scalars(sa.select(LimitsConfig)).all()
    }
    for tier, (daily, per_txn) in DEFAULT_LIMITS.items():
        if tier in existing:
            continue
        session.add(
            LimitsConfig(
                tier=tier,
                daily_disbursement_limit_minor=daily,
                per_transaction_limit_minor=per_txn,
                notes="provisional assessment default",
            )
        )
    session.flush()


def get_limits(session: Session, tier: KycTier) -> LimitsConfig:
    row = session.scalar(sa.select(LimitsConfig).where(LimitsConfig.tier == tier))
    if row is None:
        ensure_default_limits(session)
        row = session.scalar(sa.select(LimitsConfig).where(LimitsConfig.tier == tier))
    assert row is not None
    return row


def disbursed_today(session: Session, user_id) -> int:
    """Sum of transfers created in the last 24 hours that were not failures.

    A transfer parked for reconciliation counts, because its money may well have
    left. Counting it is the conservative direction: if it turns out nothing
    moved, the limit was briefly stricter than necessary, which is recoverable,
    where an over-limit disbursement is not.
    """
    from app.models.cycle import Transfer
    from app.models.enums import TransferStatus

    since = datetime.now(UTC) - timedelta(hours=24)
    stmt = sa.select(sa.func.coalesce(sa.func.sum(Transfer.amount_minor), 0)).where(
        Transfer.user_id == user_id,
        Transfer.created_at >= since,
        Transfer.status.in_(
            [
                TransferStatus.PENDING,
                TransferStatus.PROCESSING,
                TransferStatus.SUCCESS,
                TransferStatus.RECONCILIATION_REQUIRED,
            ]
        ),
    )
    return int(session.scalar(stmt) or 0)


def check_disbursement_allowed(
    session: Session, user: User, amount_minor: int
) -> LimitCheck:
    """Raise unless the user's tier permits this disbursement right now."""
    limits = get_limits(session, user.kyc_tier)
    used = disbursed_today(session, user.id)
    check = LimitCheck(
        tier=user.kyc_tier,
        daily_limit_minor=limits.daily_disbursement_limit_minor,
        per_transaction_limit_minor=limits.per_transaction_limit_minor,
        disbursed_today_minor=used,
    )
    if limits.daily_disbursement_limit_minor == 0:
        raise LimitExceeded(
            "disbursements require identity verification",
            tier=user.kyc_tier.value,
        )
    if amount_minor > limits.per_transaction_limit_minor:
        raise LimitExceeded(
            "amount exceeds the per-transaction limit for this verification tier",
            tier=user.kyc_tier.value,
            limit_minor=limits.per_transaction_limit_minor,
        )
    if used + amount_minor > limits.daily_disbursement_limit_minor:
        raise LimitExceeded(
            "amount exceeds the remaining daily limit for this verification tier",
            tier=user.kyc_tier.value,
            remaining_minor=check.remaining_today_minor,
        )
    return check
