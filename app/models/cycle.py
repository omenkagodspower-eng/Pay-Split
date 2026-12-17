from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import PayCycleStatus, TransferStatus, enum_column


class PayCycle(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One salary period for one user.

    ``(user_id, period_key)`` is unique: that constraint, not application logic,
    is what makes it impossible to distribute the same salary twice.
    """

    __tablename__ = "pay_cycles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    period_key: Mapped[str] = mapped_column(sa.String(20), nullable=False)
    status: Mapped[PayCycleStatus] = mapped_column(
        enum_column(PayCycleStatus, "pay_cycle_status", 16),
        nullable=False,
        default=PayCycleStatus.PENDING,
        server_default=PayCycleStatus.PENDING.value,
    )
    collection_account_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("collection_accounts.id")
    )
    gross_in_minor: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0"
    )
    distributed_minor: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0"
    )
    rule_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    executed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # Set when a worker claims the cycle, so a crashed worker's claim can be
    # recognised as stale and recovered instead of blocking the cycle forever.
    execution_started_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default="0"
    )
    failure_reason: Mapped[str | None] = mapped_column(sa.String(300))

    __table_args__ = (
        sa.UniqueConstraint("user_id", "period_key", name="user_period"),
        sa.CheckConstraint("gross_in_minor >= 0", name="gross_non_negative"),
        sa.CheckConstraint("distributed_minor >= 0", name="distributed_non_negative"),
    )


class Transfer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An outbound payout to a beneficiary.

    ``provider_reference`` is deterministic per (cycle, rule item) and unique, so a
    retry can never become a second payment.
    """

    __tablename__ = "transfers"

    user_id: Mapped[uuid.UUID] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    pay_cycle_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("pay_cycles.id", ondelete="SET NULL")
    )
    beneficiary_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("beneficiaries.id", ondelete="SET NULL")
    )
    amount_minor: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False, default="paystack")
    provider_reference: Mapped[str] = mapped_column(
        sa.String(64), nullable=False, unique=True, index=True
    )
    provider_transfer_code: Mapped[str | None] = mapped_column(sa.String(64))
    status: Mapped[TransferStatus] = mapped_column(
        enum_column(TransferStatus, "transfer_status", 32),
        nullable=False,
        default=TransferStatus.PENDING,
        server_default=TransferStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(sa.String(300))
    ledger_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("ledger_transactions.id")
    )
    # A late success is never booked automatically: no provider call can prove a
    # single collection account still holds the money. The transfer lands here with
    # the evidence and both ledger references, and a person decides.
    reconciliation_detail: Mapped[dict | None] = mapped_column(JSONB)
    # Set when a confirmed failure returns the committed funds to the collection
    # account. Both postings stay in the ledger: the audit trail keeps the attempt.
    reversal_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("ledger_transactions.id")
    )
    # A durable claim on the next provider call. The row lock serialises two workers,
    # but the lock is released before the call; without this, the second worker would
    # take the lock and send the same payout again. The claim is written before the
    # lock is released and cleared when the answer is applied, and it expires so a
    # worker that dies mid-send does not strand the transfer.
    dispatch_claimed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    dispatch_claimed_by: Mapped[str | None] = mapped_column(sa.String(64))
    # The claim's identity. A worker may only clear or act on the claim it took: an
    # expired worker whose lease was taken over holds a token nobody accepts any
    # more, so it cannot release, or overwrite, the newer worker's claim.
    dispatch_claim_token: Mapped[str | None] = mapped_column(sa.String(64))

    __table_args__ = (
        sa.CheckConstraint("amount_minor > 0", name="transfer_amount_positive"),
        sa.CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        sa.Index("ix_transfers_status_next_attempt", "status", "next_attempt_at"),
        sa.Index("ix_transfers_dispatch_claim", "status", "dispatch_claimed_at"),
    )
