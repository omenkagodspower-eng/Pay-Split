from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import KycCheckType, KycStatus, KycTier, enum_column


class KycVerification(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One identity check attempt against a provider."""

    __tablename__ = "kyc_verifications"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="dojah")
    reference_id: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True)
    check_type: Mapped[KycCheckType] = mapped_column(
        enum_column(KycCheckType, "kyc_check_type", 16), nullable=False
    )
    bvn_verified: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    nin_verified: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    liveness_verified: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    status: Mapped[KycStatus] = mapped_column(
        enum_column(KycStatus, "kyc_verification_status", 32),
        nullable=False,
        default=KycStatus.PENDING,
        server_default=KycStatus.PENDING.value,
    )
    # Never store a full BVN/NIN: only the last four digits plus a hash for matching.
    bvn_last4: Mapped[str | None] = mapped_column(sa.String(4))
    nin_last4: Mapped[str | None] = mapped_column(sa.String(4))
    identifier_hash: Mapped[str | None] = mapped_column(sa.String(64), index=True)
    provider_payload: Mapped[dict | None] = mapped_column(JSONB)
    failure_reason: Mapped[str | None] = mapped_column(sa.String(300))
    verified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.Index("ix_kyc_verifications_user_created", "user_id", "created_at"),
    )


class LimitsConfig(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Assessment defaults for verification-based limits.

    Provisional, not regulatory. Rows are editable without a code change so the
    limits can follow the brief when it specifies real values.
    """

    __tablename__ = "limits_config"

    tier: Mapped[KycTier] = mapped_column(
        enum_column(KycTier, "limits_tier", 32),
        nullable=False,
        unique=True,
    )
    daily_disbursement_limit_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    per_transaction_limit_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    notes: Mapped[str | None] = mapped_column(sa.String(300))

    __table_args__ = (
        sa.CheckConstraint(
            "daily_disbursement_limit_minor >= 0", name="daily_limit_non_negative"
        ),
        sa.CheckConstraint(
            "per_transaction_limit_minor >= 0", name="per_txn_limit_non_negative"
        ),
    )
