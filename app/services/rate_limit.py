"""Fixed-window rate limiting, backed by the database.

Counters live in a table rather than in process memory for one reason: a deploy, a
crash or a second worker must not hand an attacker a fresh budget. The increment is a
single atomic upsert, so two concurrent requests cannot both read the same count.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import RateLimited
from app.db.session import get_session_factory
from app.models.ops import RateLimitCounter


def _window_start(now: datetime, window_seconds: int) -> datetime:
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - (epoch % window_seconds), tz=UTC)


def enforce(
    *,
    key: str,
    limit: int,
    window_seconds: int | None = None,
) -> int:
    """Count one hit and raise ``RateLimited`` once the budget is spent.

    The count is committed in its own short transaction, deliberately. Sharing the
    request's transaction would roll the count back whenever the request failed,
    which is precisely the case worth counting: a rejected login attempt would
    never consume budget and the throttle would never fire.

    Returns the count within the current window. A ``limit`` of zero or less
    disables the check, which is how the test environment runs.
    """
    settings = get_settings()
    if not settings.rate_limit_enabled or limit <= 0:
        return 0

    window = window_seconds or settings.rate_limit_window_seconds
    now = datetime.now(UTC)
    start = _window_start(now, window)
    counter_key = key[:160]

    statement = (
        pg_insert(RateLimitCounter)
        .values(key=counter_key, window_start=start, count=1)
        .on_conflict_do_update(
            index_elements=[RateLimitCounter.key, RateLimitCounter.window_start],
            set_={"count": RateLimitCounter.count + 1},
        )
        .returning(RateLimitCounter.count)
    )

    session = get_session_factory()()
    try:
        count = int(session.scalar(statement) or 1)
        session.commit()
    except Exception:  # noqa: BLE001 - never block a request on the counter
        session.rollback()
        return 0
    finally:
        session.close()

    if count > limit:
        retry_after = int((start + timedelta(seconds=window) - now).total_seconds())
        raise RateLimited(
            "too many requests; try again later",
            retry_after_seconds=max(retry_after, 1),
        )
    return count


def purge_older_than(session: Session, *, hours: int = 24) -> int:
    """Drop counters that can no longer be relevant. Called by the scheduler tick."""
    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    result = session.execute(
        sa.delete(RateLimitCounter).where(RateLimitCounter.window_start < cutoff)
    )
    session.flush()
    return int(result.rowcount or 0)
