#!/usr/bin/env python3
"""Deployment preflight.

Run this where the application will run, before trusting it:

    python scripts/preflight.py

It answers one question honestly: *is this environment ready to serve?* It checks
the configuration, the database connection, the migration head and the tables the
application needs. It prints no secret values, only whether a value is present and
whether it looks like a placeholder, so the output is safe to paste into an issue
or a deployment log.

Exit code 0 means every check passed. Exit code 1 means at least one failed, and
the failing lines say what to fix. A failed preflight is not a deployment: nothing
here starts the application or contacts a provider.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

REQUIRED_ALWAYS = ("DATABASE_URL", "JWT_SECRET", "APP_ENV", "PROVIDER_MODE")

REQUIRED_IN_LIVE = (
    "PAYSTACK_SECRET_KEY",
    "PAYSTACK_WEBHOOK_SECRET",
    "DOJAH_APP_ID",
    "DOJAH_SECRET_KEY",
    "RESEND_API_KEY",
    "EMAIL_FROM",
    "INTERNAL_JOB_SECRET",
    "CORS_ORIGINS",
)

# Values that appear in examples and must never reach production.
PLACEHOLDERS = (
    "changeme",
    "change-me",
    "your-secret",
    "your_secret",
    "example",
    "placeholder",
    "xxxx",
    "sk_test_xxx",
    "todo",
)

REQUIRED_TABLES = (
    "users",
    "wallets",
    "beneficiaries",
    "collection_accounts",
    "split_rules",
    "pay_cycles",
    "transfers",
    "ledger_accounts",
    "ledger_entries",
    "ledger_transactions",
    "webhook_events",
    "jobs",
    "audit_log",
    "rate_limit_counters",
    "alembic_version",
)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def line(self) -> str:
        status = "PASS" if self.ok else "FAIL"
        suffix = f": {self.detail}" if self.detail else ""
        return f"[{status}] {self.name}{suffix}"


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return any(marker in lowered for marker in PLACEHOLDERS)


def check_environment(environ: dict[str, str] | None = None) -> list[Check]:
    """Configuration checks. Pure: takes an environment, returns verdicts."""
    env = os.environ if environ is None else environ
    checks: list[Check] = []

    for name in REQUIRED_ALWAYS:
        value = (env.get(name) or "").strip()
        if not value:
            checks.append(Check(name, False, "missing"))
        elif _looks_like_placeholder(value):
            checks.append(Check(name, False, "looks like a placeholder"))
        else:
            checks.append(Check(name, True, "set"))

    jwt_secret = (env.get("JWT_SECRET") or "").strip()
    if jwt_secret and not _looks_like_placeholder(jwt_secret):
        checks.append(
            Check(
                "JWT_SECRET strength",
                len(jwt_secret) >= 32,
                f"{len(jwt_secret)} characters" + ("" if len(jwt_secret) >= 32 else " (need 32+)"),
            )
        )

    mode = (env.get("PROVIDER_MODE") or "").strip().lower()
    if mode and mode not in {"fake", "live"}:
        checks.append(Check("PROVIDER_MODE value", False, "must be 'fake' or 'live'"))
    elif mode == "fake":
        checks.append(
            Check(
                "provider credentials",
                True,
                "skipped: PROVIDER_MODE=fake (no provider will be called)",
            )
        )
    elif mode == "live":
        missing = []
        for name in REQUIRED_IN_LIVE:
            value = (env.get(name) or "").strip()
            if not value:
                missing.append(name)
            elif _looks_like_placeholder(value):
                missing.append(f"{name} (placeholder)")
        checks.append(
            Check(
                "provider credentials",
                not missing,
                "all present" if not missing else "missing: " + ", ".join(missing),
            )
        )

    secret = (env.get("INTERNAL_JOB_SECRET") or "").strip()
    if secret and mode == "live":
        checks.append(
            Check(
                "INTERNAL_JOB_SECRET strength",
                len(secret) >= 24,
                f"{len(secret)} characters" + ("" if len(secret) >= 24 else " (need 24+)"),
            )
        )

    cors = (env.get("CORS_ORIGINS") or "").strip()
    if cors and "*" in cors and (env.get("APP_ENV") or "").lower() == "production":
        checks.append(
            Check("CORS_ORIGINS", False, "wildcard is not acceptable in production")
        )

    return checks


def check_database(url: str, *, script_location: str = "alembic") -> list[Check]:
    """Connection, migration head and required tables."""
    checks: list[Check] = []
    try:
        import sqlalchemy as sa
    except Exception as exc:  # pragma: no cover - dependency missing
        return [Check("database driver", False, f"sqlalchemy unavailable: {exc}")]

    engine = sa.create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.execute(sa.text("SELECT 1"))
            checks.append(Check("database connection", True, "connected"))
    except Exception as exc:
        return [
            Check("database connection", False, _scrub(str(exc), url)),
        ]
    finally:
        engine.dispose()

    checks.extend(_check_migration_head(url, script_location))
    checks.extend(_check_tables(url))
    return checks


def _scrub(message: str, url: str) -> str:
    """Never echo a connection string, which carries the password."""
    if url and url in message:
        message = message.replace(url, "<DATABASE_URL>")
    return message.splitlines()[0][:200] if message else "unknown error"


def _check_migration_head(url: str, script_location: str) -> list[Check]:
    """One check for the revision the database is at, one for the chain itself."""
    try:
        import sqlalchemy as sa  # noqa: F401  (imported for the engine below)

        from alembic.config import Config
        from alembic.script import ScriptDirectory
    except Exception as exc:  # pragma: no cover
        return [Check("migration head", False, f"alembic unavailable: {exc}")]

    try:
        config = Config()
        config.set_main_option("script_location", script_location)
        script = ScriptDirectory.from_config(config)
        heads = script.get_heads()
        expected = script.get_current_head()
    except Exception as exc:
        return [Check("migration head", False, f"cannot read revisions: {exc}"[:200])]

    checks: list[Check] = []
    # Two heads means the revision chain has branched. Alembic will refuse to
    # upgrade a branched chain without a merge revision, so this is a deployment
    # blocker rather than a style issue.
    checks.append(
        Check(
            "migration chain",
            len(heads) <= 1,
            "single head" if len(heads) <= 1 else f"branched: {', '.join(sorted(heads))}",
        )
    )

    engine = sa.create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            row = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).first()
    except Exception:
        return [
            *checks,
            Check(
                "migration head",
                False,
                "alembic_version is absent: run 'alembic upgrade head' "
                f"(code expects {expected})",
            ),
        ]
    finally:
        engine.dispose()

    current = row[0] if row else None
    if current == expected:
        checks.append(Check("migration head", True, str(current)))
    else:
        checks.append(
            Check(
                "migration head",
                False,
                f"database is at {current}, code expects {expected}: "
                "run 'alembic upgrade head'",
            )
        )
    return checks


def _check_tables(url: str) -> list[Check]:
    import sqlalchemy as sa

    engine = sa.create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                sa.text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public'"
                )
            ).all()
    except Exception as exc:  # pragma: no cover
        return [Check("tables", False, _scrub(str(exc), url))]
    finally:
        engine.dispose()

    present = {row[0] for row in rows}
    missing = [name for name in REQUIRED_TABLES if name not in present]
    return [
        Check(
            "tables",
            not missing,
            "all present" if not missing else "missing: " + ", ".join(missing),
        )
    ]


def run(environ: dict[str, str] | None = None) -> list[Check]:
    env = os.environ if environ is None else environ
    checks = check_environment(env)
    url = (env.get("DATABASE_URL") or "").strip()
    if url:
        checks.extend(check_database(url))
    return checks


def main(argv: list[str] | None = None) -> int:
    checks = run()
    print("PaySplit preflight")
    print("=" * 60)
    for check in checks:
        print(check.line())
    failed = [check for check in checks if not check.ok]
    print("=" * 60)
    if failed:
        print(f"{len(failed)} check(s) failed. This environment is not ready.")
        return 1
    print(f"All {len(checks)} checks passed. Configuration and database look ready.")
    print("This does not verify any provider: that needs a real sandbox request.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
