"""Refuse a migration target that is not the database this process will serve.

The post-migration identity check compares tokens after ``alembic upgrade head`` has
already run, so a migration URL pointing at production changes the production schema
before anyone notices. This guard runs first and refuses the boot instead.

Nothing here logs a URL, a host or a credential. A failure reports a short digest of
the host, which is enough for an operator to tell two targets apart and useless to
anyone reading a log.
"""

from __future__ import annotations

import hashlib
import logging
from urllib.parse import urlsplit

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

#: Stripped from a pooled host to reach the endpoint it is a pooler for.
_POOLER_SUFFIX = "-pooler"


class TargetMismatch(RuntimeError):
    """The migration target and the serving target are not the same database."""


def _fingerprint(value: str) -> str:
    """A stable, non-reversible tag for a host, safe to put in a log line."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def _host_of(url: str, *, label: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        raise TargetMismatch(f"{label} does not name a host")
    return host


def neon_endpoint(host: str) -> str | None:
    """The Neon endpoint a host belongs to, or ``None`` if it is not a Neon host.

    A pooled and a direct connection to one endpoint differ only by the ``-pooler``
    label, so both normalise to the same endpoint. This is the branch-level identity:
    unlike ``current_database()`` it differs between branches, and unlike
    ``pg_control_system()`` it is not inherited from the parent branch.
    """
    if not host.endswith(".neon.tech"):
        return None
    # The pooler label sits inside the first label: ep-name-123-pooler.region...
    label = host.split(".", 1)[0]
    if label.endswith(_POOLER_SUFFIX):
        label = label[: -len(_POOLER_SUFFIX)]
    if not label.startswith("ep-") or len(label) <= 3:
        return None
    return label


def _require_neon(host: str, *, label: str) -> str:
    endpoint = neon_endpoint(host)
    if endpoint is None:
        raise TargetMismatch(
            f"{label} is not a recognised Neon endpoint "
            f"(host fingerprint {_fingerprint(host)})"
        )
    return endpoint


def _database_of(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def check_targets(settings: Settings) -> None:
    """Raise ``TargetMismatch`` unless the migration target is the intended one."""
    if not settings.database_url:
        raise TargetMismatch("DATABASE_URL is required")
    if settings.is_staging and not settings.migration_database_url:
        raise TargetMismatch("MIGRATION_DATABASE_URL is required when APP_ENV=staging")

    # Read through the property so the pooled-fallback refusal still applies.
    migration_url = settings.migration_url
    app_host = _host(settings.database_url)
    migration_host = _host(migration_url)

    if settings.is_staging:
        if not settings.db_target_host:
            raise TargetMismatch("DB_TARGET_HOST is required when APP_ENV=staging")
        if not settings.production_db_host:
            raise TargetMismatch("PRODUCTION_DB_HOST is required when APP_ENV=staging")

        target = _require_neon(
            settings.db_target_host.strip().lower(), label="DB_TARGET_HOST"
        )
        production = _require_neon(
            settings.production_db_host.strip().lower(), label="PRODUCTION_DB_HOST"
        )
        if target == production:
            raise TargetMismatch(
                "DB_TARGET_HOST and PRODUCTION_DB_HOST name the same Neon endpoint"
            )

        for label, host in (
            ("DATABASE_URL", app_host),
            ("MIGRATION_DATABASE_URL", migration_host),
        ):
            if not host:
                raise TargetMismatch(f"{label} does not name a host")
            endpoint = _require_neon(host, label=label)
            if endpoint == production:
                raise TargetMismatch(
                    f"{label} resolves to the production endpoint "
                    f"(host fingerprint {_fingerprint(host)})"
                )
            if endpoint != target:
                raise TargetMismatch(
                    f"{label} does not resolve to DB_TARGET_HOST "
                    f"(host fingerprint {_fingerprint(host)})"
                )
    else:
        # Outside staging only a Neon target is worth guarding. A local, container or
        # temporary database has nothing pooled in front of it and nothing to confuse,
        # and production already proves agreement through the identity check.
        app_endpoint = neon_endpoint(app_host)
        migration_endpoint = neon_endpoint(migration_host)
        if app_endpoint is None and migration_endpoint is None:
            return
        if app_endpoint != migration_endpoint:
            raise TargetMismatch(
                "DATABASE_URL and MIGRATION_DATABASE_URL name different Neon endpoints"
            )

    if _database_of(settings.database_url) != _database_of(migration_url):
        raise TargetMismatch(
            "DATABASE_URL and MIGRATION_DATABASE_URL name different databases"
        )


def main() -> int:
    """Entry point for the startup script. Returns a shell exit code."""
    try:
        check_targets(get_settings())
    except TargetMismatch as exc:
        logger.error("database target check failed: %s", exc)
        return 2
    logger.info("database target verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
