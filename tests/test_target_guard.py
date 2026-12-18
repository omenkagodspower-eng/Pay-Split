"""The pre-migration guard must refuse a migration target it cannot vouch for.

Every test builds ``Settings`` directly, so nothing reads the ambient environment and
nothing connects to a database. The hosts below are synthetic: they have the shape of
Neon endpoints and no DNS entry.
"""

from __future__ import annotations

import pytest

from app.core.config import Settings
from app.db.target_guard import TargetMismatch, check_targets, neon_endpoint

STAGING_DIRECT = "ep-staging-123456.eu-central-1.aws.neon.tech"
STAGING_POOLED = "ep-staging-123456-pooler.eu-central-1.aws.neon.tech"
PROD_DIRECT = "ep-prod-987654.eu-central-1.aws.neon.tech"
PROD_POOLED = "ep-prod-987654-pooler.eu-central-1.aws.neon.tech"
PASSWORD = "s3cret-pw-should-never-surface"


def _url(host: str, *, database: str = "paysplit") -> str:
    return f"postgresql://user:{PASSWORD}@{host}/{database}"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "staging",
        "database_url": _url(STAGING_POOLED),
        "migration_database_url": _url(STAGING_DIRECT),
        "db_target_host": STAGING_DIRECT,
        "production_db_host": PROD_DIRECT,
        "jwt_secret": "x" * 40,
    }
    values.update(overrides)
    return Settings(**values)


# --- the pairing that must be refused -------------------------------------


def test_staging_app_url_with_production_migration_url_is_rejected():
    settings = _settings(migration_database_url=_url(PROD_DIRECT))
    with pytest.raises(TargetMismatch, match="production endpoint"):
        check_targets(settings)


def test_production_app_url_with_staging_migration_url_is_rejected():
    settings = _settings(database_url=_url(PROD_POOLED))
    with pytest.raises(TargetMismatch, match="production endpoint"):
        check_targets(settings)


def test_both_urls_pointing_at_production_are_rejected():
    settings = _settings(
        database_url=_url(PROD_POOLED), migration_database_url=_url(PROD_DIRECT)
    )
    with pytest.raises(TargetMismatch, match="production endpoint"):
        check_targets(settings)


def test_a_declared_target_that_is_the_production_endpoint_is_rejected():
    settings = _settings(production_db_host=STAGING_DIRECT)
    with pytest.raises(TargetMismatch, match="same Neon endpoint"):
        check_targets(settings)


# --- the pairing that must be allowed -------------------------------------


def test_both_urls_pointing_at_staging_pass():
    settings = _settings(
        database_url=_url(STAGING_DIRECT), migration_database_url=_url(STAGING_DIRECT)
    )
    check_targets(settings)


def test_a_pooled_and_direct_pair_for_one_endpoint_passes():
    settings = _settings()
    check_targets(settings)


# --- shapes the guard must not guess at -----------------------------------


def test_different_database_names_are_rejected():
    settings = _settings(migration_database_url=_url(STAGING_DIRECT, database="other"))
    with pytest.raises(TargetMismatch, match="different databases"):
        check_targets(settings)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"db_target_host": None}, "DB_TARGET_HOST is required"),
        ({"production_db_host": None}, "PRODUCTION_DB_HOST is required"),
        ({"migration_database_url": None}, "MIGRATION_DATABASE_URL is required"),
    ],
)
def test_missing_staging_settings_are_rejected(overrides, message):
    with pytest.raises(TargetMismatch, match=message):
        check_targets(_settings(**overrides))


@pytest.mark.parametrize("host", ["api.paystack.co", "localhost", "ep-.neon.tech"])
def test_unrecognised_hostnames_are_rejected_in_staging(host):
    settings = _settings(db_target_host=host)
    with pytest.raises(TargetMismatch, match="not a recognised Neon endpoint"):
        check_targets(settings)


def test_an_unrecognised_application_host_is_rejected_in_staging():
    settings = _settings(database_url=_url("db.internal.example"))
    with pytest.raises(TargetMismatch, match="not a recognised Neon endpoint"):
        check_targets(settings)


# --- nothing sensitive leaves the guard -----------------------------------


def test_a_failure_reports_no_host_no_password_and_no_url():
    settings = _settings(migration_database_url=_url(PROD_DIRECT))
    with pytest.raises(TargetMismatch) as raised:
        check_targets(settings)
    message = str(raised.value)
    assert PASSWORD not in message
    assert PROD_DIRECT not in message
    assert "postgresql://" not in message


# --- unchanged behaviour elsewhere ----------------------------------------


def test_production_with_matching_urls_still_boots():
    settings = _settings(
        app_env="production",
        database_url=_url(PROD_POOLED),
        migration_database_url=_url(PROD_DIRECT),
        db_target_host=None,
        production_db_host=None,
    )
    check_targets(settings)


def test_local_development_still_boots():
    settings = _settings(
        app_env="development",
        database_url="postgresql://user:pw@localhost/paysplit",
        migration_database_url=None,
        db_target_host=None,
        production_db_host=None,
    )
    check_targets(settings)


def test_the_endpoint_helper_ignores_the_pooler_label():
    assert neon_endpoint(STAGING_POOLED) == neon_endpoint(STAGING_DIRECT)
    assert neon_endpoint(STAGING_DIRECT) == "ep-staging-123456"
    assert neon_endpoint("api.paystack.co") is None
