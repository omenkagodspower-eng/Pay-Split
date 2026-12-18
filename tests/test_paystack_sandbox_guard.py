"""PAYSTACK_SANDBOX_ONLY must refuse a live key before the adapter is built.

Paystack serves test and live from one hostname, so the key prefix is the only thing
that decides whether money moves. This guard is off by default and only speaks when
an operator has asked to be protected.
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.providers import registry


@pytest.fixture
def build(monkeypatch):
    def _build(**env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return get_settings()

    yield _build
    get_settings.cache_clear()


def test_a_disabled_guard_leaves_a_live_key_alone(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="false",
        PAYSTACK_SECRET_KEY="sk_live_placeholder",
    )
    settings.require_sandbox_paystack()


def test_an_enabled_guard_accepts_a_test_key(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_test_placeholder",
    )
    settings.require_sandbox_paystack()


def test_an_enabled_guard_refuses_a_live_key(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_live_placeholder",
    )
    with pytest.raises(RuntimeError, match="refuses a live Paystack key"):
        settings.require_sandbox_paystack()


def test_an_enabled_guard_refuses_a_missing_key(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="",
    )
    with pytest.raises(RuntimeError, match="requires PAYSTACK_SECRET_KEY"):
        settings.require_sandbox_paystack()


def test_an_enabled_guard_refuses_an_unknown_key_format(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="pk_test_placeholder",
    )
    with pytest.raises(RuntimeError, match="unrecognised format"):
        settings.require_sandbox_paystack()


def test_the_error_never_repeats_the_key(build):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_live_placeholder",
    )
    with pytest.raises(RuntimeError) as raised:
        settings.require_sandbox_paystack()
    assert "placeholder" not in str(raised.value)


def test_the_real_adapter_is_never_built_from_a_live_key(build, monkeypatch):
    settings = build(
        PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_live_placeholder",
    )
    monkeypatch.setattr(registry, "get_settings", lambda: settings)
    with pytest.raises(RuntimeError, match="refuses a live Paystack key"):
        registry.get_payment_provider()


def test_fake_mode_is_unchanged_by_the_guard(build, monkeypatch):
    settings = build(
        PROVIDER_MODE="fake",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_live_placeholder",
    )
    monkeypatch.setattr(registry, "get_settings", lambda: settings)
    assert type(registry.get_payment_provider()).__name__ == "FakePaymentProvider"


def _start(monkeypatch, settings):
    """Run the real lifespan with these settings, returning or raising."""
    import asyncio

    from app.main import app, lifespan

    monkeypatch.setattr('app.main.get_settings', lambda: settings)

    async def _go():
        async with lifespan(app):
            pass

    asyncio.run(_go())


def test_startup_fails_when_sandbox_only_meets_a_live_key(build, monkeypatch):
    settings = build(
        PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_live_abc123',
        PAYSTACK_WEBHOOK_SECRET='whsec_x',
        DOJAH_APP_ID='app_x',
        DOJAH_SECRET_KEY='key_x',
        RESEND_API_KEY='re_x',
        INTERNAL_JOB_SECRET='internal_x',
        RECONCILIATION_OPERATORS='ops:aaaaaaaaaaaaaaaaaaaaaaaa',
    )
    with pytest.raises(RuntimeError) as raised:
        _start(monkeypatch, settings)
    assert 'live Paystack key' in str(raised.value)
    assert 'sk_live_abc123' not in str(raised.value)


def test_startup_succeeds_in_fake_mode_with_sandbox_only(build, monkeypatch):
    settings = build(
        PROVIDER_MODE='fake',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_live_abc123',
    )
    _start(monkeypatch, settings)
