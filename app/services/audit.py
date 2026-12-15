"""Audit trail for sensitive operations."""

from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.models.ops import AuditLog


def record_audit(
    session: Session,
    *,
    action: str,
    entity_type: str,
    actor_user_id: uuid.UUID | None = None,
    entity_id: str | uuid.UUID | None = None,
    ip_address: str | None = None,
    detail: dict | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor_user_id=actor_user_id,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        ip_address=ip_address,
        detail=detail,
    )
    session.add(entry)
    session.flush()
    return entry
