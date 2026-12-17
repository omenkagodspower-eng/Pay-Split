"""A database probe for the readiness check, bounded at every stage.

The application engine is the wrong instrument for a health check. Checking out of its
pool can wait up to ``pool_timeout`` (thirty seconds by default), and a probe that waits
there borrows a connection the application needs while it does it.

This probe has an engine of its own, and none of the waits that matter are left to a
default:

* **Acquisition** is eliminated rather than bounded. ``NullPool`` has no pool to wait
  for, so there is no stage in which the probe can queue behind anything.
* **Connecting** is bounded by libpq's ``connect_timeout``, which covers TCP and the TLS
  handshake to Neon.
* **Executing** is bounded by ``statement_timeout``, set on the probe's own transaction
  and therefore scoped to it.

What is *not* bounded is name resolution, which happens before ``connect_timeout`` starts
counting. It is normally cached and fast, and pinning an address with ``hostaddr`` would
trade that rare latency for a certificate and rotation problem, so it is documented in
``docs/DEPLOYMENT.md`` rather than worked around here.

The engine is created once per process and disposed on shutdown: a probe that built an
engine per request would pay a full connect every time and could leak engines on reload.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# The three answers readiness can give about the database.
REACHABLE = "reachable"
UNREACHABLE = "unreachable"
MISCONFIGURED = "misconfigured"

_probe_engine: sa.Engine | None = None


def host_count(url: str) -> int:
    """How many hosts libpq is being asked to try.

    ``connect_timeout`` applies to each host in turn, so a multi-host string multiplies
    the worst case. Neon's pooled string names one host; anything else is treated as a
    configuration error rather than silently given a longer deadline.
    """
    authority = urlsplit(url).netloc.rsplit("@", 1)[-1]
    if not authority:
        return 1
    return len([part for part in authority.split(",") if part.strip()]) or 1


def get_probe_engine() -> sa.Engine:
    """The process's probe engine, created on first use and reused afterwards."""
    global _probe_engine
    if _probe_engine is None:
        settings = get_settings()
        _probe_engine = create_engine(
            settings.database_url,
            poolclass=NullPool,
            connect_args={"connect_timeout": settings.health_connect_timeout_s},
            future=True,
        )
    return _probe_engine


def dispose_probe_engine() -> None:
    """Drop the probe engine. Called on shutdown and between tests."""
    global _probe_engine
    if _probe_engine is not None:
        _probe_engine.dispose()
    _probe_engine = None


def database_state() -> str:
    """Ask the database whether it answers, within the configured bounds."""
    settings = get_settings()

    hosts = host_count(settings.database_url)
    if hosts > 1:
        # Refused before connecting: the configured bound would not hold for each host
        # in turn, and a health check that overruns its deadline is a failed one.
        logger.error(
            "readiness probe cannot run: DATABASE_URL names %d hosts, and "
            "connect_timeout applies to each of them",
            hosts,
            extra={"extra_fields": {"check": "database", "hosts": hosts}},
        )
        return MISCONFIGURED

    try:
        engine = get_probe_engine()
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    f"SET LOCAL statement_timeout = "
                    f"'{int(settings.health_probe_timeout_ms)}ms'"
                )
            )
            connection.execute(sa.text("SELECT 1"))
    except Exception as error:  # noqa: BLE001 - readiness reports, it does not raise
        # The reason is logged without a traceback: an unreachable database is an
        # expected answer here, not a defect in this code, and a stack per probe would
        # bury the useful line.
        logger.error(
            "readiness check failed: %s: %s",
            type(error).__name__,
            error,
            extra={"extra_fields": {"check": "database"}},
        )
        return UNREACHABLE
    return REACHABLE
