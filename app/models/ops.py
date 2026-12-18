from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import WebhookStatus, enum_column


class WebhookEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Every provider event is stored once, keyed by the provider's own id."""

    __tablename__ = "webhook_events"

    provider: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(sa.String(128), nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    signature_verified: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=False)
    status: Mapped[WebhookStatus] = mapped_column(
        enum_column(WebhookStatus, "webhook_status", 16),
        nullable=False,
        default=WebhookStatus.RECEIVED,
        server_default=WebhookStatus.RECEIVED.value,
    )
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(sa.String(300))
    # Ownership of an in-flight delivery. Not yet read by any code: the fencing
    # release adds that, and existing rows stay NULL, which reads as "available".
    claim_token: Mapped[uuid.UUID | None] = mapped_column(sa.Uuid(), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        sa.Index("ix_webhook_events_status_created", "status", "created_at"),
        sa.CheckConstraint(
            "(claim_token IS NULL) = (claimed_at IS NULL)",
            name="ck_webhook_events_claim_pair",
        ),
    )


class Job(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Single-flight job bookkeeping.

    ``run_key`` is unique: two schedulers cannot claim the same unit of work.
    """

    __tablename__ = "jobs"

    name: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    run_key: Mapped[str] = mapped_column(sa.String(160), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(sa.String(24), nullable=False, default="pending")
    locked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(sa.String(80))
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(sa.String(300))
    payload: Mapped[dict | None] = mapped_column(JSONB)
    completed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))

    __table_args__ = (
        sa.Index("ix_jobs_status_created", "status", "created_at"),
    )


class OutboxMessage(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Transactional outbox for notifications."""

    __tablename__ = "outbox_messages"

    channel: Mapped[str] = mapped_column(sa.String(16), nullable=False, default="email")
    template: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    recipient: Mapped[str] = mapped_column(sa.String(320), nullable=False)
    subject: Mapped[str] = mapped_column(sa.String(200), nullable=False)
    context: Mapped[dict] = mapped_column(JSONB, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(sa.String(300))
    # A message that must exist at most once, such as one split completion per cycle.
    # The unique index is what makes that true under concurrency: two workers racing
    # to recover the same cycle cannot both enqueue it.
    dedupe_key: Mapped[str | None] = mapped_column(sa.String(200))

    __table_args__ = (
        sa.Index("ix_outbox_unsent", "sent_at", "created_at"),
        sa.Index("ux_outbox_messages_dedupe", "dedupe_key", unique=True),
    )


class AuditLog(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "audit_log"

    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.Uuid(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(sa.String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(sa.String(64))
    ip_address: Mapped[str | None] = mapped_column(sa.String(64))
    detail: Mapped[dict | None] = mapped_column(JSONB)

    __table_args__ = (
        sa.Index("ix_audit_log_actor_created", "actor_user_id", "created_at"),
    )


class RateLimitCounter(Base):
    """Fixed-window counter for rate limiting.

    Deliberately in the database rather than in memory: a restart, a redeploy or a
    second worker must not reset a brute-force attempt back to zero.
    """

    __tablename__ = "rate_limit_counters"

    key: Mapped[str] = mapped_column(sa.String(160), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), primary_key=True
    )
    count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
