from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class CollectionAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A dedicated account that receives the user's salary.

    Salary is collected here and the split engine distributes from here; the
    user's external bank account is never debited.
    """

    __tablename__ = "collection_accounts"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="paystack")
    provider_account_id: Mapped[str | None] = mapped_column(sa.String(64), unique=True)
    provider_customer_code: Mapped[str | None] = mapped_column(sa.String(64))
    account_number: Mapped[str | None] = mapped_column(sa.String(32), unique=True)
    bank_name: Mapped[str | None] = mapped_column(sa.String(120))
    account_name: Mapped[str | None] = mapped_column(sa.String(200))
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="NGN")
    is_active: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )
    ledger_account_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("ledger_accounts.id")
    )

    __table_args__ = (
        sa.UniqueConstraint("user_id", name="one_collection_account_per_user"),
    )
