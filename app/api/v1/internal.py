"""Internal operations: the scheduler tick.

Guarded by a shared secret supplied in the environment. This endpoint is what a
cron job (or the keep-warm ping) calls; it is not a user route.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, Header
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import PermissionDenied
from app.db.session import get_db
from app.schemas.cycle import TickOut
from app.services import scheduler

router = APIRouter(prefix="/internal", tags=["internal"])


def _require_internal_secret(x_internal_secret: str | None = Header(default=None)) -> None:
    expected = get_settings().internal_job_secret
    if not expected:
        raise PermissionDenied("internal jobs are not configured on this deployment")
    if not x_internal_secret or not hmac.compare_digest(expected, x_internal_secret):
        raise PermissionDenied("invalid internal job secret")


@router.post("/jobs/tick", response_model=TickOut, dependencies=[Depends(_require_internal_secret)])
def tick(session: Session = Depends(get_db)) -> TickOut:
    """Run one pass of due work: recover, execute cycles, retry transfers, email."""
    return TickOut(**scheduler.run_tick(session))


@router.get("/jobs/status", dependencies=[Depends(_require_internal_secret)])
def status_view(session: Session = Depends(get_db)) -> dict:
    return scheduler.due_counts(session)
