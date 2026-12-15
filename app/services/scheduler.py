"""Pay-cycle processing.

The scheduler is a puller, not a timer: an HTTP call (from cron, or from the
keep-warm ping) asks for one tick, and the tick does whatever is due. That makes
it safe to run from anywhere, safe to run twice at once, and safe to restart.

Concurrency and recovery are database facts, not application hopes:

* a unit of work is claimed by inserting a ``jobs`` row whose ``run_key`` is
  unique, so two workers cannot both win the same claim;
* the pay cycle itself is then locked with ``FOR UPDATE SKIP LOCKED``, so even a
  duplicate claim cannot execute the same cycle twice;
* a cycle left ``executing`` by a worker that died is recognised as stale after a
  timeout and made available again.

The keep-warm ping is a convenience. It is not what makes the scheduler work:
any caller holding the internal secret can drive a tick, and a missed tick is
caught up by the next one because everything is selected from the database state.
"""

from __future__ import annotations

import socket
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus, TransferStatus
from app.models.ops import Job
from app.services import (
    execution_service,
    notification_service,
    rate_limit,
    transfer_service,
)

JOB_TICK = "tick"


def _worker_id() -> str:
    return f"{socket.gethostname()}:{uuid.uuid4().hex[:6]}"


def claim_job(session: Session, *, name: str, run_key: str, worker_id: str) -> Job | None:
    """Insert a claim. ``None`` means somebody else already holds it."""
    job = Job(
        name=name,
        run_key=run_key,
        status="running",
        locked_at=datetime.now(UTC),
        locked_by=worker_id,
        attempts=1,
    )
    try:
        with session.begin_nested():
            session.add(job)
            session.flush()
    except IntegrityError:
        return None
    return job


def _finish(job: Job | None, *, status: str, error: str | None = None) -> None:
    if job is None:
        return
    job.status = status
    job.last_error = (error or None) and error[:300]
    job.completed_at = datetime.now(UTC)


def recover_stale_cycles(session: Session) -> int:
    """Return cycles abandoned mid-execution to the queue."""
    settings = get_settings()
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.job_stale_seconds)
    stale = session.scalars(
        sa.select(PayCycle).where(
            PayCycle.status == PayCycleStatus.EXECUTING,
            sa.or_(
                PayCycle.execution_started_at.is_(None),
                PayCycle.execution_started_at < cutoff,
            ),
        )
    ).all()
    for cycle in stale:
        cycle.status = PayCycleStatus.PENDING
        cycle.failure_reason = "recovered after an interrupted execution"
    if stale:
        session.flush()
    return len(stale)


def recover_stale_jobs(session: Session) -> int:
    settings = get_settings()
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.job_stale_seconds)
    stale = session.scalars(
        sa.select(Job).where(Job.status == "running", Job.locked_at < cutoff)
    ).all()
    for job in stale:
        job.status = "abandoned"
        job.completed_at = datetime.now(UTC)
    if stale:
        session.flush()
    return len(stale)


def pending_cycles(session: Session, *, limit: int = 50) -> list[PayCycle]:
    return list(
        session.scalars(
            sa.select(PayCycle)
            .where(PayCycle.status == PayCycleStatus.PENDING)
            .order_by(PayCycle.created_at)
            .limit(limit)
        ).all()
    )


def run_tick(session: Session, *, worker_id: str | None = None, limit: int = 50) -> dict:
    """One pass of due work. Safe to call concurrently and repeatedly."""
    worker = worker_id or _worker_id()
    summary = {
        "worker": worker,
        "cycles_recovered": recover_stale_cycles(session),
        "jobs_recovered": recover_stale_jobs(session),
        "cycles_processed": 0,
        "cycles_failed": 0,
        "transfers_processed": 0,
        "transfers_reconciled": 0,
        "emails_sent": 0,
        "emails_failed": 0,
    }

    for cycle in pending_cycles(session, limit=limit):
        job = claim_job(
            session,
            name="execute-cycle",
            run_key=f"execute-cycle:{cycle.id}:{cycle.attempts}",
            worker_id=worker,
        )
        if job is None:
            continue
        try:
            report = execution_service.execute_cycle(session, cycle.id)
        except Exception as exc:
            _finish(job, status="failed", error=str(exc))
            summary["cycles_failed"] += 1
            continue
        _finish(job, status="completed" if report.status is not PayCycleStatus.FAILED else "failed")
        summary["cycles_processed"] += 1
        if report.status is PayCycleStatus.FAILED:
            summary["cycles_failed"] += 1

    for transfer in transfer_service.due_transfers(session, limit=limit):
        job = claim_job(
            session,
            name="dispatch-transfer",
            run_key=f"dispatch-transfer:{transfer.id}:{transfer.attempts}",
            worker_id=worker,
        )
        if job is None:
            continue
        try:
            transfer_service.dispatch(session, transfer)
        except Exception as exc:
            _finish(job, status="failed", error=str(exc))
            continue
        _finish(job, status="completed")
        summary["transfers_processed"] += 1

    for transfer in transfer_service.due_reconciliations(session, limit=limit):
        job = claim_job(
            session,
            name="reconcile-transfer",
            run_key=(
                f"reconcile-transfer:{transfer.id}:{transfer.reconciliation_attempts}"
            ),
            worker_id=worker,
        )
        if job is None:
            continue
        try:
            restored = transfer_service.restore_late_commitment(session, transfer)
        except Exception as exc:
            _finish(job, status="failed", error=str(exc))
            continue
        _finish(job, status="completed")
        if restored:
            summary["transfers_reconciled"] += 1
            if transfer.pay_cycle_id is not None:
                cycle = execution_service.claim_cycle(session, transfer.pay_cycle_id)
                if cycle[0] is not None:
                    execution_service.refresh_cycle_status(session, cycle[0])

    outbox = notification_service.flush_outbox(session)
    summary["emails_sent"] = outbox["sent"]
    summary["emails_failed"] = outbox["failed"]
    summary["rate_limit_rows_purged"] = rate_limit.purge_older_than(session)
    return summary


def due_counts(session: Session) -> dict:
    """Read-only view of what a tick would pick up."""
    return {
        "pending_cycles": int(
            session.scalar(
                sa.select(sa.func.count())
                .select_from(PayCycle)
                .where(PayCycle.status == PayCycleStatus.PENDING)
            )
            or 0
        ),
        "transfers_needing_reconciliation": int(
            session.scalar(
                sa.select(sa.func.count())
                .select_from(Transfer)
                .where(Transfer.status == TransferStatus.RECONCILIATION_REQUIRED)
            )
            or 0
        ),
        "open_transfers": int(
            session.scalar(
                sa.select(sa.func.count())
                .select_from(Transfer)
                .where(
                    Transfer.status.in_(
                        [TransferStatus.PENDING, TransferStatus.PROCESSING]
                    )
                )
            )
            or 0
        ),
    }
