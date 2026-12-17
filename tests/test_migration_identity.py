"""The startup identity check must prove both connections reach the same database.

A direct URL and a pooled URL can name the same database and reach different ones, so
the check reads a marker written by the migration through both and compares. These
tests use real PostgreSQL and real connections; the failure modes are the point.
"""

from __future__ import annotations

import os
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest
import sqlalchemy as sa
from sqlalchemy import pool

from app.db import migration_identity

APP_URL = os.environ["DATABASE_URL"]

_CREATE = """
CREATE TABLE IF NOT EXISTS migration_identity (
    id smallint PRIMARY KEY CHECK (id = 1),
    token uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
)
"""

_INSERT = (
    "INSERT INTO migration_identity (id, token) VALUES (1, :token) " "ON CONFLICT (id) DO NOTHING"
)


def _engine(url: str):
    return sa.create_engine(url, poolclass=pool.NullPool)


def _write_marker(url: str, token: uuid.UUID | None = None) -> uuid.UUID:
    """Create the marker table and its one row, as migration 0006 does."""
    token = token or uuid.uuid4()
    engine = _engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(_CREATE))
            connection.execute(sa.text(_INSERT), {"token": token})
            stored = connection.execute(
                sa.text("SELECT token FROM migration_identity WHERE id = 1")
            ).scalar()
    finally:
        engine.dispose()
    return stored


@pytest.fixture
def marker() -> uuid.UUID:
    return _write_marker(APP_URL)


@pytest.fixture
def other_database() -> str:
    """A second database on the same server, with its own marker."""
    # Replace only the path: the URL carries its host through a query parameter, so
    # splitting on "/" would drop it and silently point at the default socket.
    name = "identity_other"
    # CREATE DATABASE cannot run inside a transaction, and needs a database that
    # exists: the application's own is the one connection known to work.
    admin = sa.create_engine(APP_URL, isolation_level="AUTOCOMMIT", poolclass=pool.NullPool)
    try:
        with admin.connect() as connection:
            exists = connection.execute(
                sa.text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
            ).scalar()
            if not exists:
                connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
    except sa.exc.DBAPIError as exc:  # pragma: no cover - depends on the role
        pytest.skip(f"cannot create a second database here: {type(exc).__name__}")
    finally:
        admin.dispose()
    url = urlunsplit(urlsplit(APP_URL)._replace(path="/" + name))
    _write_marker(url)
    return url


def test_matching_connections_pass(marker):
    assert migration_identity.verify(APP_URL, APP_URL) == marker


def test_a_different_database_fails(marker, other_database):
    with pytest.raises(RuntimeError, match="different databases"):
        migration_identity.verify(APP_URL, other_database)


def test_a_missing_marker_fails(marker):
    engine = _engine(APP_URL)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("DELETE FROM migration_identity WHERE id = 1"))
    finally:
        engine.dispose()
    with pytest.raises(RuntimeError, match="no identity marker"):
        migration_identity.verify(APP_URL, APP_URL)


def test_a_connection_failure_fails_closed():
    unreachable = "postgresql+psycopg://user:pw@127.0.0.1:1/nothing"
    with pytest.raises(RuntimeError, match="could not read the database identity"):
        migration_identity.verify(unreachable, APP_URL)


def test_the_failure_does_not_leak_the_connection_url():
    unreachable = "postgresql+psycopg://secret_user:secret_password@127.0.0.1:1/nothing"
    with pytest.raises(RuntimeError) as raised:
        migration_identity.verify(unreachable, APP_URL)
    message = str(raised.value)
    assert "secret_password" not in message
    assert "127.0.0.1" not in message


def test_the_marker_is_written_once(marker):
    """ON CONFLICT DO NOTHING: a re-run cannot replace an existing token."""
    again = _write_marker(APP_URL)
    assert again == marker
