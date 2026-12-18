"""Transactional outbox for user notifications.

Messages are written in the same transaction as the change that caused them, so
a notification cannot exist for a payment that was rolled back, and a payment
cannot commit without its notification being recorded. Delivery happens
afterwards, from the scheduler, and is retried until it succeeds.
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.money import format_money
from app.models.ops import OutboxMessage
from app.providers.base import ProviderRejected, ProviderUnavailable
from app.providers.registry import get_email_provider

MAX_ATTEMPTS = 5


def _render(template: str, context: dict) -> tuple[str, str]:
    """Return (subject, html). Kept deliberately small: no template engine."""
    if template == "kyc_verified":
        subject = "Your PaySplit identity check passed"
        body = (
            f"<p>Hello {context.get('name', '')},</p>"
            "<p>Your identity check passed. Your verification level is now "
            f"<strong>{context.get('tier', '')}</strong>.</p>"
        )
    elif template == "kyc_failed":
        subject = "Your PaySplit identity check could not be completed"
        body = (
            f"<p>Hello {context.get('name', '')},</p>"
            f"<p>We could not verify your {context.get('check', 'identity')} details. "
            "You can try again from the app.</p>"
        )
    elif template == "salary_received":
        subject = "Your salary has arrived"
        body = (
            f"<p>Hello {context.get('name', '')},</p>"
            f"<p>We received {format_money(context.get('amount_minor', 0))} "
            f"for the period {context.get('period', '')}.</p>"
        )
    elif template == "split_completed":
        subject = "Your salary has been split"
        body = (
            f"<p>Hello {context.get('name', '')},</p>"
            f"<p>We distributed {format_money(context.get('distributed_minor', 0))} "
            f"out of {format_money(context.get('gross_minor', 0))}.</p>"
            f"<p>Transfers completed: {context.get('succeeded', 0)}. "
            f"Failed: {context.get('failed', 0)}.</p>"
        )
    elif template == "transfer_failed":
        subject = "A PaySplit transfer needs your attention"
        body = (
            f"<p>Hello {context.get('name', '')},</p>"
            f"<p>A transfer of {format_money(context.get('amount_minor', 0))} to "
            f"{context.get('beneficiary', 'a beneficiary')} could not be completed. "
            "The funds remain in your PaySplit account.</p>"
        )
    else:  # pragma: no cover - templates are internal constants
        subject = context.get("subject", "PaySplit update")
        body = f"<p>{context.get('message', '')}</p>"
    return subject, body


def enqueue(
    session: Session,
    *,
    template: str,
    recipient: str,
    context: dict,
    subject: str | None = None,
    dedupe_key: str | None = None,
) -> OutboxMessage | None:
    """Queue one message. With ``dedupe_key``, queue it at most once.

    The uniqueness is enforced by the database, not by a read-then-write: two workers
    recovering the same cycle would both find nothing and both insert.
    """
    rendered_subject, html = _render(template, {**context, "subject": subject})
    values = {
        "channel": "email",
        "template": template,
        "recipient": recipient,
        "subject": subject or rendered_subject,
        "context": {**context, "html": html},
    }
    if dedupe_key is None:
        message = OutboxMessage(**values)
        session.add(message)
        session.flush()
        return message

    inserted = session.execute(
        pg_insert(OutboxMessage)
        .values(dedupe_key=dedupe_key, **values)
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(OutboxMessage.id)
    ).first()
    if inserted is None:
        return None
    return session.get(OutboxMessage, inserted.id)


def flush_outbox(session: Session, *, limit: int = 50) -> dict[str, int]:
    """Deliver unsent messages. Failures are recorded and retried later."""
    sent = 0
    failed = 0
    pending = session.scalars(
        sa.select(OutboxMessage)
        .where(OutboxMessage.sent_at.is_(None), OutboxMessage.attempts < MAX_ATTEMPTS)
        .order_by(OutboxMessage.created_at)
        .limit(limit)
    ).all()
    provider = get_email_provider()
    for message in pending:
        message.attempts += 1
        try:
            provider.send(
                to=message.recipient,
                subject=message.subject,
                html=str(message.context.get("html", "")),
            )
        except (ProviderUnavailable, ProviderRejected, RuntimeError) as exc:
            failed += 1
            message.last_error = str(exc)[:300]
        else:
            sent += 1
            message.sent_at = datetime.now(UTC)
            message.last_error = None
    session.flush()
    return {"sent": sent, "failed": failed}
