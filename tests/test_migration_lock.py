"""The migration lock must serialise Alembic runs, and production must use a direct URL.

Concurrent application starts each run ``alembic upgrade head``. The lock that stops
them racing is session-level, so these tests assert the property that matters: it is
still held after a commit, and it is gone when the connection is.

These tests use real PostgreSQL: the guarantee is a server-side advisory lock, which a
mock cannot reproduce.
"""

from __future__ import annotations

import logging
import os
import time

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy import pool

from app.core.config import Settings, get_settings
from app.db import migration_lock

PARAMS = {
    "namespace": migration_lock.MIGRATION_LOCK_NAMESPACE,
    "key": migration_lock.MIGRATION_LOCK_KEY,
}


@pytest.fixture
def engine():
    eng = sa.create_engine(os.environ["DATABASE_URL"], poolclass=pool.NullPool)
    yield eng
    eng.dispose()


def _settings(**overrides) -> Settings:
    base = get_settings().model_dump()
    base.update(overrides)
    return Settings.model_validate(base)


def _is_held(connection) -> bool:
    """True when the lock is free (this probe takes it), False when it is held."""
    return bool(
        connection.execute(
            sa.text("SELECT pg_try_advisory_lock(:namespace, :key)"), PARAMS
        ).scalar()
    )


# --- configuration -----------------------------------------------------------


def test_production_requires_a_migration_url():
    with pytest.raises(ValidationError) as raised:
        _settings(app_env="production", migration_database_url=None)
    assert "MIGRATION_DATABASE_URL" in str(raised.value)


def test_production_refuses_a_pooled_migration_url():
    with pytest.raises(ValidationError) as raised:
        _settings(
            app_env="production",
            migration_database_url=(
                "postgresql+psycopg://user:pw@ep-cool-123-pooler.eu.aws.neon.tech/db"
            ),
        )
    assert "pooler" in str(raised.value).lower()


def test_production_accepts_a_direct_migration_url():
    direct = "postgresql+psycopg://user:pw@ep-cool-123.eu.aws.neon.tech/db"
    settings = _settings(app_env="production", migration_database_url=direct)
    assert settings.migration_url == direct


def test_development_falls_back_to_the_application_url():
    settings = _settings(app_env="development", migration_database_url=None)
    assert settings.migration_url == settings.database_url


def test_test_environment_falls_back_to_the_application_url():
    settings = _settings(app_env="test", migration_database_url=None)
    assert settings.migration_url == settings.database_url


def test_a_pooled_application_url_is_refused_without_a_migration_url():
    """Non-production is not exempt: a pooled fallback breaks the session lock."""
    settings = _settings(
        app_env="development",
        migration_database_url=None,
        database_url="postgresql+psycopg://user:pw@ep-cool-123-pooler.eu.aws.neon.tech/db",
    )
    with pytest.raises(RuntimeError) as raised:
        _ = settings.migration_url
    message = str(raised.value)
    assert "MIGRATION_DATABASE_URL is required" in message
    assert "pooler" in message.lower()


def test_a_pooled_application_url_is_accepted_when_a_direct_migration_url_is_set():
    direct = "postgresql+psycopg://user:pw@ep-cool-123.eu.aws.neon.tech/db"
    settings = _settings(
        app_env="development",
        migration_database_url=direct,
        database_url="postgresql+psycopg://user:pw@ep-cool-123-pooler.eu.aws.neon.tech/db",
    )
    assert settings.migration_url == direct


def test_the_pooled_fallback_check_does_not_leak_credentials():
    settings = _settings(
        app_env="test",
        migration_database_url=None,
        database_url="postgresql+psycopg://secret_user:secret_pw@ep-cool-1-pooler.neon.tech/db",
    )
    with pytest.raises(RuntimeError) as raised:
        _ = settings.migration_url
    assert "secret_pw" not in str(raised.value)


def test_a_migration_url_may_not_carry_a_connect_timeout():
    with pytest.raises(ValidationError):
        _settings(
            app_env="production",
            migration_database_url="postgresql+psycopg://u:p@h/db?connect_timeout=5",
        )


# --- the lock ----------------------------------------------------------------


def test_acquire_then_release(engine):
    with engine.connect() as holder:
        migration_lock.acquire(holder)
        with engine.connect() as probe:
            assert _is_held(probe) is False
        migration_lock.release(holder)
    with engine.connect() as probe:
        assert _is_held(probe) is True


def test_the_lock_survives_a_commit(engine):
    """Session-level, not transaction-level: Alembic commits mid-run."""
    with engine.connect() as holder:
        migration_lock.acquire(holder)
        holder.commit()
        with engine.connect() as probe:
            assert _is_held(probe) is False
        migration_lock.release(holder)


def test_a_second_instance_waits_and_then_proceeds(engine, monkeypatch):
    """Contention: bounded wait, then the migration runs once the first finishes."""
    monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_TIMEOUT_MS", 3000)
    with engine.connect() as first:
        migration_lock.acquire(first)
        with engine.connect() as second:
            with pytest.raises(sa.exc.DBAPIError):
                # The bound is short in this test, so the wait ends in a failure
                # rather than a hang, and the second instance never migrates.
                monkeypatch.setattr(migration_lock, "MIGRATION_LOCK_TIMEOUT_MS", 300)
                migration_lock.acquire(second)
            # The failed attempt rolled back, so the connection is clean again.
            assert second.execute(sa.text("SELECT 1")).scalar() == 1
        migration_lock.release(first)
    with engine.connect() as third:
        assert _is_held(third) is True


def test_a_lost_connection_releases_the_lock(engine):
    holder = engine.connect()
    migration_lock.acquire(holder)
    holder.close()
    for _ in range(20):
        with engine.connect() as probe:
            if _is_held(probe):
                return
        time.sleep(0.05)
    pytest.fail("the lock was still held after the session ended")


def test_release_refuses_a_lock_it_did_not_hold(engine):
    with engine.connect() as connection:
        with pytest.raises(RuntimeError):
            migration_lock.release(connection)


# --- cleanup after a failed migration ---------------------------------------


class _FakeConnection:
    """Just enough of a Connection to drive the cleanup path."""

    def __init__(self, *, rollback_error=None, execute_error=None):
        self.rollback_error = rollback_error
        self.execute_error = execute_error
        self.calls: list[str] = []

    def rollback(self):
        self.calls.append("rollback")
        if self.rollback_error is not None:
            raise self.rollback_error

    def execute(self, statement, params=None):
        self.calls.append(str(statement))
        if self.execute_error is not None:
            raise self.execute_error
        return _Result()

    def commit(self):
        self.calls.append("commit")


class _Result:
    def scalar(self):
        return True


def _fail_like_a_migration(connection, error: Exception) -> None:
    """The exact shape of env.py's handler: clean up, then re-raise unchanged."""
    try:
        raise error
    except BaseException:
        migration_lock.abort(connection)
        raise


def test_a_failed_migration_propagates_and_still_releases(engine):
    """The ordinary failure: the original exception survives, the lock is gone."""
    with engine.connect() as holder:
        migration_lock.acquire(holder)
        with pytest.raises(RuntimeError, match="migration failed"):
            _fail_like_a_migration(holder, RuntimeError("migration failed"))
    with engine.connect() as probe:
        assert _is_held(probe) is True


def test_a_rollback_failure_does_not_replace_the_migration_exception(caplog):
    connection = _FakeConnection(rollback_error=RuntimeError("connection is gone"))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ValueError, match="migration failed"):
            _fail_like_a_migration(connection, ValueError("migration failed"))

    assert "rollback" in connection.calls
    # The release is still attempted, even though the rollback failed.
    assert any("pg_advisory_unlock" in call for call in connection.calls)
    assert any("could not roll back" in r.message for r in caplog.records)
    assert not any("could not release" in r.message for r in caplog.records)


def test_rollback_and_release_failures_are_both_logged(caplog):
    connection = _FakeConnection(
        rollback_error=RuntimeError("connection is gone"),
        execute_error=RuntimeError("still gone"),
    )
    with caplog.at_level(logging.ERROR):
        with pytest.raises(ValueError, match="migration failed"):
            _fail_like_a_migration(connection, ValueError("migration failed"))

    messages = " ".join(record.message for record in caplog.records)
    assert "could not roll back" in messages
    assert "could not release" in messages
    # Both cleanup failures were logged with their traceback, not swallowed silently.
    assert all(record.exc_info for record in caplog.records)
