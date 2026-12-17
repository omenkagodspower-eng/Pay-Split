"""Every PostgreSQL URL must reach Psycopg 3, never psycopg2.

Render failed to boot with ``ModuleNotFoundError: No module named 'psycopg2'`` on a
bare ``postgresql://`` connection string from Neon: SQLAlchemy reads that scheme as
the psycopg2 dialect, and psycopg2 is not installed. The test suite never caught it
because ``tests/conftest.py`` rewrites the scheme before the application sees it.

These tests use the URLs Neon actually hands out, so the gap stays closed.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.core.config import get_settings
from app.db.urls import to_psycopg3

POOLED = (
    "postgresql://paysplit:secret@ep-cool-123-pooler.eu.aws.neon.tech:5432/paysplit"
    "?sslmode=require"
)
DIRECT = (
    "postgresql://paysplit:secret@ep-cool-123.eu.aws.neon.tech:5432/paysplit"
    "?sslmode=require"
)


# --- the normaliser ----------------------------------------------------------


def test_a_bare_postgresql_url_resolves_to_psycopg3():
    """The exact production failure: this used to raise ModuleNotFoundError."""
    engine = sa.create_engine(to_psycopg3(POOLED))
    assert engine.dialect.driver == "psycopg"


def test_normalisation_preserves_host_credentials_database_and_query():
    assert to_psycopg3(POOLED) == POOLED.replace(
        "postgresql://", "postgresql+psycopg://", 1
    )


def test_normalisation_is_idempotent():
    once = to_psycopg3(POOLED)
    assert to_psycopg3(once) == once


def test_the_postgres_alias_is_rewritten():
    assert to_psycopg3("postgres://u:p@h:5432/db") == "postgresql+psycopg://u:p@h:5432/db"


def test_an_explicit_psycopg2_url_is_rewritten_too():
    """psycopg2 is not installed, so no other choice can work."""
    assert to_psycopg3("postgresql+psycopg2://u:p@h/db") == "postgresql+psycopg://u:p@h/db"


def test_a_url_without_a_scheme_is_left_alone():
    assert to_psycopg3("not-a-url") == "not-a-url"


def test_a_non_postgres_url_is_left_alone():
    assert to_psycopg3("sqlite:///local.db") == "sqlite:///local.db"


# --- settings, which every engine reads --------------------------------------


@pytest.fixture
def neon_settings(monkeypatch):
    """Settings built from raw Neon URLs, with the cache cleared either side."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DATABASE_URL", POOLED)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", DIRECT)
    get_settings.cache_clear()
    try:
        yield get_settings()
    finally:
        get_settings.cache_clear()


def test_the_application_url_is_normalised(neon_settings):
    assert neon_settings.database_url.startswith("postgresql+psycopg://")


def test_the_migration_url_is_normalised(neon_settings):
    assert neon_settings.migration_url.startswith("postgresql+psycopg://")


def test_the_pooled_and_direct_hosts_survive_normalisation(neon_settings):
    """Pooling is a host property, not a scheme property: it must be untouched."""
    assert "-pooler" in neon_settings.database_url
    assert "-pooler" not in neon_settings.migration_url


def test_the_migration_engine_url_resolves_to_psycopg3(neon_settings):
    """The URL alembic/env.py hands to engine_from_config."""
    assert sa.create_engine(neon_settings.migration_url).dialect.driver == "psycopg"


# --- the live engines and the identity check ---------------------------------


def test_the_application_engine_uses_psycopg3():
    from app.db.session import get_engine

    assert get_engine().url.drivername == "postgresql+psycopg"


def test_the_probe_engine_uses_psycopg3():
    from app.db.probe import dispose_probe_engine, get_probe_engine

    try:
        assert get_probe_engine().url.drivername == "postgresql+psycopg"
    finally:
        dispose_probe_engine()


def test_the_identity_check_normalises_before_creating_an_engine(monkeypatch):
    """migration_identity takes a raw URL, so it normalises on its own boundary."""
    from app.db import migration_identity

    captured: dict[str, str] = {}

    def fake_create_engine(url, **kwargs):
        captured["url"] = url
        raise RuntimeError("stop before connecting")

    monkeypatch.setattr(migration_identity.sa, "create_engine", fake_create_engine)
    with pytest.raises(RuntimeError):
        migration_identity.read_token(POOLED, label="database")
    assert captured["url"].startswith("postgresql+psycopg://")
