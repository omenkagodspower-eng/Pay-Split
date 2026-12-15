"""The deployment preflight: it must fail closed and never echo a secret."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.preflight import check_database, check_environment, run

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "preflight.py"

GOOD = {
    "DATABASE_URL": "postgresql+psycopg://user:pw@localhost:5432/paysplit",
    "JWT_SECRET": "a" * 48,
    "APP_ENV": "production",
    "PROVIDER_MODE": "fake",
}


def _by_name(checks):
    return {check.name: check for check in checks}


def test_a_complete_environment_passes():
    checks = _by_name(check_environment(GOOD))
    assert checks["DATABASE_URL"].ok
    assert checks["JWT_SECRET"].ok
    assert checks["JWT_SECRET strength"].ok
    assert checks["APP_ENV"].ok
    assert checks["PROVIDER_MODE"].ok


def test_missing_values_fail_rather_than_defaulting():
    checks = _by_name(check_environment({}))
    assert not checks["DATABASE_URL"].ok
    assert not checks["JWT_SECRET"].ok
    assert not checks["APP_ENV"].ok
    assert not checks["PROVIDER_MODE"].ok


def test_placeholders_are_rejected():
    env = dict(GOOD, JWT_SECRET="changeme-please-change-this-value-now")
    checks = _by_name(check_environment(env))
    assert not checks["JWT_SECRET"].ok
    assert "placeholder" in checks["JWT_SECRET"].detail


def test_a_placeholder_secret_does_not_also_report_a_passing_length():
    """Two verdicts on one value is noise; the placeholder verdict is the useful one."""
    env = dict(GOOD, JWT_SECRET="changeme-please-change-this-value-now")
    checks = _by_name(check_environment(env))
    assert not checks["JWT_SECRET"].ok
    assert "JWT_SECRET strength" not in checks


def test_a_short_jwt_secret_is_rejected():
    env = dict(GOOD, JWT_SECRET="short")
    checks = _by_name(check_environment(env))
    assert not checks["JWT_SECRET strength"].ok


def test_live_mode_requires_every_provider_credential():
    env = dict(GOOD, PROVIDER_MODE="live")
    checks = _by_name(check_environment(env))
    assert not checks["provider credentials"].ok
    assert "PAYSTACK_SECRET_KEY" in checks["provider credentials"].detail


def test_live_mode_passes_when_every_credential_is_present():
    env = dict(
        GOOD,
        PROVIDER_MODE="live",
        PAYSTACK_SECRET_KEY="sk_test_realkeyvalue1234567890",
        PAYSTACK_WEBHOOK_SECRET="whsec_realkeyvalue1234567890",
        DOJAH_APP_ID="app-id-value",
        DOJAH_SECRET_KEY="dojah-secret-value",
        RESEND_API_KEY="re_realkeyvalue1234567890",
        EMAIL_FROM="noreply@paysplit.test",
        INTERNAL_JOB_SECRET="i" * 32,
        CORS_ORIGINS="https://app.paysplit.test",
    )
    checks = _by_name(check_environment(env))
    assert checks["provider credentials"].ok
    assert checks["INTERNAL_JOB_SECRET strength"].ok


def test_fake_mode_does_not_demand_provider_credentials():
    checks = _by_name(check_environment(GOOD))
    assert checks["provider credentials"].ok
    assert "skipped" in checks["provider credentials"].detail


def test_a_wildcard_cors_origin_is_refused_in_production():
    env = dict(GOOD, CORS_ORIGINS="*")
    checks = _by_name(check_environment(env))
    assert not checks["CORS_ORIGINS"].ok


def test_an_unknown_provider_mode_is_refused():
    env = dict(GOOD, PROVIDER_MODE="sandbox")
    checks = _by_name(check_environment(env))
    assert not checks["PROVIDER_MODE value"].ok


@pytest.fixture(scope="module")
def empty_database_url(tmp_path_factory) -> str:
    """A real PostgreSQL database with no migrations applied.

    Built here rather than borrowed from the test database, because whether the test
    database has been migrated depends on how it was set up: CI migrates it with
    Alembic, a local run may create it from metadata. A test that asserts "unmigrated"
    must own the database it asserts about.
    """
    import re

    import pgserver

    server = pgserver.get_server(str(tmp_path_factory.mktemp("pg-empty")))
    try:
        url = re.sub(r":@", "@", server.get_uri()).replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
        yield url
    finally:
        server.cleanup()


def test_a_database_without_migrations_is_reported_as_unmigrated(empty_database_url):
    checks = _by_name(check_database(empty_database_url))
    assert checks["database connection"].ok
    assert not checks["migration head"].ok
    assert "alembic upgrade head" in checks["migration head"].detail


def test_the_tables_check_names_exactly_what_is_missing(empty_database_url):
    checks = _by_name(check_database(empty_database_url))
    assert not checks["tables"].ok
    assert "users" in checks["tables"].detail
    assert checks["tables"].detail.startswith("missing: ")


def test_the_preflight_names_the_exact_head_the_code_expects(empty_database_url):
    """It must identify every required migration, not just say "wrong"."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(REPO_ROOT / "alembic"))
    script = ScriptDirectory.from_config(config)
    expected = script.get_current_head()
    assert expected  # a chain with no head is a broken chain

    checks = _by_name(check_database(empty_database_url))
    assert expected in checks["migration head"].detail

    # Every revision on the chain is a required migration, head included.
    revisions = [rev.revision for rev in script.walk_revisions()]
    assert len(revisions) >= 3
    assert expected == revisions[0]


def test_a_database_behind_the_code_is_reported_with_both_revisions(tmp_path):
    """The realistic deploy failure: the code moved on, the database did not."""
    import os
    import re
    import subprocess

    import pgserver

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    server = pgserver.get_server(str(tmp_path / "pg-behind"))
    try:
        url = re.sub(r":@", "@", server.get_uri()).replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
        env = dict(os.environ)
        env.update({"DATABASE_URL": url, "JWT_SECRET": "x" * 40})
        config = Config()
        config.set_main_option("script_location", str(REPO_ROOT / "alembic"))
        behind = ScriptDirectory.from_config(config).walk_revisions()
        previous = [rev.revision for rev in behind][1]  # one before the head
        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", previous],
            capture_output=True,
            text=True,
            env=env,
        )
        assert migrated.returncode == 0, migrated.stderr[-800:]

        checks = _by_name(check_database(url))
        assert not checks["migration head"].ok
        assert previous in checks["migration head"].detail
        assert "alembic upgrade head" in checks["migration head"].detail
    finally:
        server.cleanup()


def test_the_migration_chain_is_a_single_line(empty_database_url):
    checks = _by_name(check_database(empty_database_url))
    assert checks["migration chain"].ok


def test_the_preflight_passes_against_a_fully_migrated_database(tmp_path):
    """End to end: create a real database, migrate it, then preflight it."""
    import os
    import re
    import subprocess

    import pgserver

    server = pgserver.get_server(str(tmp_path / "pg"))
    try:
        url = re.sub(r":@", "@", server.get_uri()).replace(
            "postgresql://", "postgresql+psycopg://", 1
        )
        env = dict(os.environ)
        env.update({"DATABASE_URL": url, "JWT_SECRET": "x" * 40})
        migrated = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert migrated.returncode == 0, migrated.stderr[-800:]

        checks = _by_name(check_database(url))
        assert checks["database connection"].ok
        assert checks["migration head"].ok, checks["migration head"].detail
        assert checks["tables"].ok, checks["tables"].detail
    finally:
        server.cleanup()


def test_an_unreachable_database_fails_without_echoing_the_password():
    url = "postgresql+psycopg://user:sup3rs3cret@127.0.0.1:1/nothing"
    checks = _by_name(check_database(url))
    assert not checks["database connection"].ok
    assert "sup3rs3cret" not in checks["database connection"].detail


def test_run_reports_every_check_and_the_cli_exits_non_zero_on_failure():
    checks = run({})
    assert len(checks) >= 4
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 1
    assert "not ready" in result.stdout
