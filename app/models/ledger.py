from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransactionStatus,
    WalletKind,
    WalletStatus,
    enum_column,
)


class LedgerAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A node in the chart of accounts. Balances are derived from entries."""

    __tablename__ = "ledger_accounts"

    code: Mapped[str] = mapped_column(sa.String(120), nullable=False, unique=True)
    kind: Mapped[LedgerAccountKind] = mapped_column(
        enum_column(LedgerAccountKind, "ledger_account_kind", 32),
        nullable=False,
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")
    )
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="NGN")

    entries: Mapped[list[LedgerEntry]] = relationship(back_populates="account")


class LedgerTransaction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A balanced set of entries. The unit of audit."""

    __tablename__ = "ledger_transactions"

    kind: Mapped[TransactionKind] = mapped_column(
        enum_column(TransactionKind, "transaction_kind", 32),
        nullable=False,
    )
    status: Mapped[TransactionStatus] = mapped_column(
        enum_column(TransactionStatus, "transaction_status", 32),
        nullable=False,
        default=TransactionStatus.POSTED,
        server_default=TransactionStatus.POSTED.value,
    )
    reference: Mapped[str] = mapped_column(sa.String(80), nullable=False, unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(sa.String(120), unique=True)
    description: Mapped[str | None] = mapped_column(sa.String(300))
    amount_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="NGN")
    posted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    external_ref: Mapped[str | None] = mapped_column(sa.String(120), index=True)

    entries: Mapped[list[LedgerEntry]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )

    __table_args__ = (
        sa.CheckConstraint("amount_minor > 0", name="amount_positive"),
    )


class LedgerEntry(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ledger_entries"

    transaction_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True),
        sa.ForeignKey("ledger_transactions.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("ledger_accounts.id"), nullable=False
    )
    direction: Mapped[EntryDirection] = mapped_column(
        enum_column(EntryDirection, "entry_direction", 16),
        nullable=False,
    )
    amount_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    memo: Mapped[str | None] = mapped_column(sa.String(300))

    transaction: Mapped[LedgerTransaction] = relationship(back_populates="entries")
    account: Mapped[LedgerAccount] = relationship(back_populates="entries")

    __table_args__ = (
        sa.CheckConstraint("amount_minor > 0", name="entry_amount_positive"),
        sa.Index("ix_ledger_entries_account_created", "account_id", "created_at"),
    )


class Wallet(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A user-facing wallet backed by exactly one ledger account."""

    __tablename__ = "wallets"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    ledger_account_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("ledger_accounts.id"), nullable=False, unique=True
    )
    kind: Mapped[WalletKind] = mapped_column(
        enum_column(WalletKind, "wallet_kind", 16),
        nullable=False,
        default=WalletKind.MAIN,
    )
    label: Mapped[str] = mapped_column(sa.String(80), nullable=False, default="Wallet")
    status: Mapped[WalletStatus] = mapped_column(
        enum_column(WalletStatus, "wallet_status", 16),
        nullable=False,
        default=WalletStatus.ACTIVE,
        server_default=WalletStatus.ACTIVE.value,
    )
    currency: Mapped[str] = mapped_column(sa.String(3), nullable=False, default="NGN")
    # Cached projection of the ledger. Never authoritative; reconciliation asserts it.
    balance_minor: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0"
    )
    version: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")

    user: Mapped[User] = relationship(back_populates="wallets")  # noqa: F821

    __table_args__ = (
        sa.CheckConstraint("balance_minor >= 0", name="balance_non_negative"),
        sa.Index("ix_wallets_user_kind", "user_id", "kind"),
    )
