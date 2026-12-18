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
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

#: Stripped from the endpoint label of a pooled host.
_POOLER_SUFFIX = "-pooler"

#: The endpoint label: ``ep-`` followed by at least one hyphen-separated segment.
_ENDPOINT_LABEL = re.compile(r"^ep-[a-z0-9]+(?:-[a-z0-9]+)*$")

#: A Neon region, e.g. ``eu-central-1``.
_REGION_LABEL = re.compile(r"^[a-z]{2}-[a-z]+-\d+$")

#: An optional cell label, e.g. ``c-2``, between the endpoint and the region.
_CELL_LABEL = re.compile(r"^c-\d+$")

#: Every Neon host ends with this, and nothing may follow it.
_DOMAIN_TAIL = ("aws", "neon", "tech")

#: Schemes a database URL may legitimately carry.
_POSTGRES_SCHEMES = frozenset({"postgres", "postgresql"})


class TargetMismatch(RuntimeError):
    """The migration target and the serving target are not the same database."""


@dataclass(frozen=True)
class _Target:
    """The parts of a connection URL this guard is willing to reason about."""

    host: str
    database: str


def _fingerprint(value: str) -> str:
    """A stable, non-reversible tag for a host, safe to put in a log line."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def neon_endpoint(host: str) -> str | None:
    """The Neon endpoint a host belongs to, or ``None`` if it is not a Neon host.

    The whole hostname is validated, not just its ending: an endpoint label, an
    optional pooler suffix on that label, an optional cell label, a region and the
    ``aws.neon.tech`` tail, with nothing before or after. A hostname that merely
    ends in ``.neon.tech`` is not accepted.

    A pooled and a direct connection to one endpoint differ only by the pooler
    suffix, so both normalise to the same endpoint. This is branch-level identity:
    unlike ``current_database()`` it differs between branches, and unlike
    ``pg_control_system()`` it is not inherited from the parent branch.
    """
    labels = host.split(".")
    # ep-<label>[.c-N].<region>.aws.neon.tech is five labels at minimum.
    if len(labels) < 5:
        return None
    if tuple(labels[-3:]) != _DOMAIN_TAIL:
        return None

    endpoint = labels[0]
    if endpoint.endswith(_POOLER_SUFFIX):
        endpoint = endpoint[: -len(_POOLER_SUFFIX)]
        # Exactly one pooler label is legal; a second one means the name was mangled.
        if endpoint.endswith(_POOLER_SUFFIX):
            return None
    if not _ENDPOINT_LABEL.match(endpoint):
        return None

    middle = labels[1:-3]
    if len(middle) == 1:
        return endpoint if _REGION_LABEL.match(middle[0]) else None
    if len(middle) == 2 and _CELL_LABEL.match(middle[0]):
        return endpoint if _REGION_LABEL.match(middle[1]) else None
    return None


def _require_neon(host: str, *, label: str) -> str:
    endpoint = neon_endpoint(host)
    if endpoint is None:
        raise TargetMismatch(
            f"{label} is not a recognised Neon endpoint "
            f"(host fingerprint {_fingerprint(host)})"
        )
    return endpoint


def _parse(url: str, *, label: str) -> _Target:
    """Validate one connection URL, reporting nothing that came from it.

    ``urlsplit`` and ``port`` raise ``ValueError`` on malformed input. The exception
    type is named and its message discarded, because a parser message can quote the
    URL it was given.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018 - access validates a malformed port
    except ValueError as exc:
        raise TargetMismatch(
            f"{label} is not a valid URL ({type(exc).__name__})"
        ) from None

    if parts.scheme.lower().split("+", 1)[0] not in _POSTGRES_SCHEMES:
        raise TargetMismatch(f"{label} is not a PostgreSQL connection URL")
    return _Target(host=host, database=parts.path.lstrip("/"))


def check_targets(settings: Settings) -> None:
    """Raise ``TargetMismatch`` unless the migration target is the intended one."""
    if not settings.database_url:
        raise TargetMismatch("DATABASE_URL is required")
    if settings.is_staging and not settings.migration_database_url:
        raise TargetMismatch("MIGRATION_DATABASE_URL is required when APP_ENV=staging")

    # Read through the property so the pooled-fallback refusal still applies.
    migration_url = settings.migration_url
    app = _parse(settings.database_url, label="DATABASE_URL")
    migration = _parse(migration_url, label="MIGRATION_DATABASE_URL")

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
            ("DATABASE_URL", app.host),
            ("MIGRATION_DATABASE_URL", migration.host),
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
        app_endpoint = neon_endpoint(app.host)
        migration_endpoint = neon_endpoint(migration.host)
        if app_endpoint is None and migration_endpoint is None:
            return
        if app_endpoint != migration_endpoint:
            raise TargetMismatch(
                "DATABASE_URL and MIGRATION_DATABASE_URL name different Neon endpoints"
            )

    if app.database != migration.database:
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
