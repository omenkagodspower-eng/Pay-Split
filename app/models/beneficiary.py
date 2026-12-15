from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import BeneficiaryStatus, enum_column


class Beneficiary(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "beneficiaries"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    bank_code: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    bank_name: Mapped[str] = mapped_column(sa.String(120), nullable=False)
    account_number: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    # Name returned by the provider's account resolution, not what the user typed.
    resolved_account_name: Mapped[str | None] = mapped_column(sa.String(200))
    status: Mapped[BeneficiaryStatus] = mapped_column(
        enum_column(BeneficiaryStatus, "beneficiary_status", 16),
        nullable=False,
        default=BeneficiaryStatus.PENDING,
        server_default=BeneficiaryStatus.PENDING.value,
    )
    provider_recipient_code: Mapped[str | None] = mapped_column(sa.String(64))
    is_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )

    user: Mapped[User] = relationship(back_populates="beneficiaries")  # noqa: F821

    __table_args__ = (
        sa.UniqueConstraint(
            "user_id", "bank_code", "account_number", name="user_bank_account"
        ),
        sa.CheckConstraint("length(account_number) >= 6", name="account_number_length"),
    )
