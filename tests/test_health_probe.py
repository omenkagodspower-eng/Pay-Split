"""The two health endpoints, and the bounds on the readiness probe.

``/health`` is liveness: the process is up, nothing else is claimed, and it must not
touch the database. ``/health/ready`` is the database check, and it answers 503 when the
database does not, because a health check that reports 200 while every request fails is
worse than none.

The probe is bounded at every stage it can be. Acquisition is eliminated (``NullPool``),
connecting is bounded by libpq, and the statement is bounded by ``statement_timeout``.
The tests below pin each of those, plus the two configuration rules: a URL that carries
its own ``connect_timeout`` is refused, and a multi-host URL is reported as
misconfigured rather than given a multiplied deadline.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy.engine import make_url

from app.db import probe
from app.db.session import get_engine


def test_liveness_reports_no_database_verdict(client):
    """/health answers for the process, and says nothing it did not check."""
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] is None, "liveness must not claim a database round-trip"


def test_liveness_never_touches_the_database(client, monkeypatch):
    """Proven, not just documented: the app engine cannot even be built."""
    import app.db.session as db_session

    def refuse(*_args, **_kwargs):
        raise AssertionError("/health must not use the database")

    monkeypatch.setattr(db_session, "get_session_factory", refuse)
    monkeypatch.setattr(db_session, "get_engine", refuse)
    monkeypatch.setattr(probe, "get_probe_engine", refuse)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["database"] is None


def test_readiness_answers_200_when_the_database_answers(client):
    response = client.get("/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == probe.REACHABLE


def test_readiness_answers_503_when_the_database_is_unreachable(client, monkeypatch):
    """The failure the endpoint exists for: 503, and a body that says why."""
    engine = probe.get_probe_engine()

    def refuse(*_args, **_kwargs):
        raise psycopg.OperationalError("could not connect to server")

    monkeypatch.setattr(engine, "connect", refuse)

    response = client.get("/health/ready")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"] == probe.UNREACHABLE
    assert body["provider_mode"] == "fake"


def test_readiness_answers_503_when_the_statement_times_out(client, monkeypatch):
    """A database that accepts the connection and then hangs is still unhealthy."""
    engine = probe.get_probe_engine()
    real_begin = engine.begin

    class SlowConnection:
        def execute(self, statement, *args, **kwargs):
            if "SELECT 1" in str(statement):
                raise psycopg.errors.QueryCanceled("canceling statement due to timeout")
            return real_begin().__enter__().execute(statement, *args, **kwargs)

    def begin():
        return _Closing(SlowConnection())

    class _Closing:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self._inner

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(engine, "begin", begin)

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["database"] == probe.UNREACHABLE


def test_readiness_bounds_the_statement_before_it_queries(client, monkeypatch):
    """The timeout is set on the probe's own transaction, before the query."""
    engine = probe.get_probe_engine()
    seen: list[str] = []
    real_begin = engine.begin

    class Recording:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, statement, *args, **kwargs):
            seen.append(str(statement))
            return self._inner.execute(statement, *args, **kwargs)

    class Context:
        def __init__(self):
            self._ctx = real_begin()

        def __enter__(self):
            return Recording(self._ctx.__enter__())

        def __exit__(self, *exc):
            return self._ctx.__exit__(*exc)

    monkeypatch.setattr(engine, "begin", lambda: Context())

    response = client.get("/health/ready")

    assert response.status_code == 200
    assert len(seen) == 2, seen
    assert "statement_timeout" in seen[0], seen
    assert "SELECT 1" in seen[1], seen


def test_readiness_does_not_wait_on_the_application_pool(client, monkeypatch):
    """The probe has its own engine, so a busy application pool cannot delay it."""
    import app.db.session as db_session

    def refuse(*_args, **_kwargs):
        raise RuntimeError("application pool exhausted")

    monkeypatch.setattr(db_session, "get_session_factory", refuse)
    monkeypatch.setattr(db_session, "get_engine", refuse)

    started = time.monotonic()
    response = client.get("/health/ready")
    elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    assert elapsed < 5, f"readiness took {elapsed:.1f}s"


def test_readiness_reports_a_multi_host_url_as_misconfigured(client, monkeypatch):
    """Two hosts would double the connect bound, so the probe refuses to run."""
    settings = SimpleNamespace(
        database_url="postgresql+psycopg://u:p@one.example,two.example/db",
        health_connect_timeout_s=2,
        health_probe_timeout_ms=1500,
    )
    monkeypatch.setattr(probe, "get_settings", lambda: settings)

    def must_not_connect():
        raise AssertionError("the probe connected with a multi-host URL")

    monkeypatch.setattr(probe, "get_probe_engine", must_not_connect)

    response = client.get("/health/ready")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "degraded"
    assert body["database"] == probe.MISCONFIGURED


def test_the_probe_engine_is_reused_and_can_be_disposed():
    """One engine per process, dropped explicitly rather than left behind."""
    first = probe.get_probe_engine()
    assert probe.get_probe_engine() is first, "a new engine was built per call"

    probe.dispose_probe_engine()
    second = probe.get_probe_engine()

    assert second is not first, "dispose did not clear the engine"
    assert second.url.render_as_string() == first.url.render_as_string()


def test_the_probe_engine_uses_the_configured_url(monkeypatch):
    """No second connection string: a drift here would probe the wrong database."""
    from app.core.config import get_settings

    engine = probe.get_probe_engine()

    # Compared as URLs, not as strings: rendering percent-encodes the socket path that
    # the test database uses, which would fail for a reason that has nothing to do with
    # the probe.
    assert engine.url == make_url(get_settings().database_url)


def test_a_url_with_its_own_connect_timeout_is_refused():
    """psycopg would merge the two, and neither bound could be trusted."""
    from app.core.config import Settings

    with pytest.raises(ValueError, match="connect_timeout"):
        Settings(
            database_url="postgresql+psycopg://u:p@db.example/app?connect_timeout=10",
            jwt_secret="x" * 40,
        )


def test_the_probe_engine_is_disposed_with_the_application_engine():
    """A test that swaps the URL must not leave a probe bound to the old one."""
    from app.db.session import reset_engine

    before = probe.get_probe_engine()
    reset_engine()
    after = probe.get_probe_engine()

    assert after is not before
    assert get_engine() is not None
