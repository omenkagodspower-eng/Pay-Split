"""Independent provider modes: each one inherits PROVIDER_MODE until overridden."""

from __future__ import annotations

import asyncio

import pytest

from app.core.config import get_settings
from app.main import app, lifespan
from app.providers import registry


@pytest.fixture
def build(monkeypatch):
    def _build(**env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        settings = get_settings()
        monkeypatch.setattr(registry, 'get_settings', lambda: settings)
        return settings

    yield _build
    get_settings.cache_clear()


def test_every_mode_inherits_a_fake_default(build):
    s = build(PROVIDER_MODE='fake')
    assert s.effective_payment_mode == 'fake'
    assert s.effective_kyc_mode == 'fake'
    assert s.effective_email_mode == 'fake'


def test_every_mode_inherits_a_live_default(build):
    s = build(PROVIDER_MODE='live', PAYSTACK_SECRET_KEY='sk_test_abc',
              DOJAH_APP_ID='app', DOJAH_SECRET_KEY='secret', RESEND_API_KEY='re_x')
    assert s.effective_payment_mode == 'live'
    assert s.effective_kyc_mode == 'live'
    assert s.effective_email_mode == 'live'


def test_overrides_are_independent(build):
    s = build(PROVIDER_MODE='fake', PAYMENT_PROVIDER_MODE='live',
              KYC_PROVIDER_MODE='fake', EMAIL_PROVIDER_MODE='fake',
              PAYSTACK_SECRET_KEY='sk_test_abc', PAYSTACK_SANDBOX_ONLY='true')
    assert s.effective_payment_mode == 'live'
    assert s.effective_kyc_mode == 'fake'
    assert s.effective_email_mode == 'fake'


def test_payment_live_with_email_unset_still_uses_fake_email(build):
    build(PROVIDER_MODE='fake', PAYMENT_PROVIDER_MODE='live',
          PAYSTACK_SECRET_KEY='sk_test_abc', PAYSTACK_SANDBOX_ONLY='true')
    assert type(registry.get_email_provider()).__name__ == 'FakeEmailProvider'


def test_a_live_paystack_key_is_rejected_when_sandbox_only(build):
    s = build(PROVIDER_MODE='live', PAYSTACK_SANDBOX_ONLY='true',
              PAYSTACK_SECRET_KEY='sk_live_abc')
    with pytest.raises(RuntimeError):
        s.require_sandbox_providers()


def test_an_unsafe_dojah_host_is_rejected_when_sandbox_only(build):
    s = build(PROVIDER_MODE='live', PAYSTACK_SANDBOX_ONLY='true',
              PAYSTACK_SECRET_KEY='sk_test_abc', DOJAH_APP_ID='app',
              DOJAH_SECRET_KEY='secret', DOJAH_BASE_URL='https://api.dojah.io')
    with pytest.raises(RuntimeError):
        s.require_sandbox_providers()


def test_live_email_is_rejected_without_explicit_authorization(build):
    s = build(PROVIDER_MODE='live', PAYSTACK_SANDBOX_ONLY='true',
              PAYSTACK_SECRET_KEY='sk_test_abc', EMAIL_PROVIDER_MODE='live',
              RESEND_API_KEY='re_x')
    with pytest.raises(RuntimeError):
        s.require_sandbox_providers()


def test_authorized_live_email_passes_the_other_guards(build):
    s = build(PROVIDER_MODE='live', PAYSTACK_SANDBOX_ONLY='true',
              PAYSTACK_SECRET_KEY='sk_test_abc', EMAIL_PROVIDER_MODE='live',
              EMAIL_ALLOW_REAL_SEND='true', RESEND_API_KEY='re_x')
    s.require_sandbox_providers()  # no raise


def test_startup_refuses_an_unsafe_configuration(build, monkeypatch):
    build(PROVIDER_MODE='live', PAYSTACK_SANDBOX_ONLY='true',
          PAYSTACK_SECRET_KEY='sk_live_abc')
    import app.main as main_module

    monkeypatch.setattr(main_module, 'get_settings', get_settings)
    with pytest.raises(RuntimeError):
        asyncio.run(_lifespan_once(main_module))


async def _lifespan_once(module):
    async with module.lifespan(module.app):
        pass


def test_fake_mode_still_selects_every_fake_provider(build):
    build(PROVIDER_MODE='fake', PAYSTACK_SANDBOX_ONLY='true',
          PAYSTACK_SECRET_KEY='sk_live_abc')
    assert type(registry.get_payment_provider()).__name__ == 'FakePaymentProvider'
    assert type(registry.get_kyc_provider()).__name__ == 'FakeKycProvider'
    assert type(registry.get_email_provider()).__name__ == 'FakeEmailProvider'


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    """These tests override env and rebuild Settings; leave no cached copy behind."""
    yield
    get_settings.cache_clear()


def _guard_settings(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return get_settings()


def test_sandbox_guard_accepts_a_test_key_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_test_placeholder',
    )
    settings.require_sandbox_paystack()


def test_sandbox_guard_rejects_a_live_key_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_live_placeholder',
    )
    with pytest.raises(RuntimeError) as raised:
        settings.require_sandbox_paystack()
    assert 'sk_live_placeholder' not in str(raised.value)


def test_sandbox_guard_rejects_a_missing_key_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='',
    )
    with pytest.raises(RuntimeError):
        settings.require_sandbox_paystack()


def test_sandbox_guard_rejects_an_unknown_key_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='pk_test_placeholder',
    )
    with pytest.raises(RuntimeError):
        settings.require_sandbox_paystack()


def test_registry_enforces_the_guard_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_live_placeholder',
    )
    monkeypatch.setattr(registry, 'get_settings', lambda: settings)
    with pytest.raises(RuntimeError):
        registry.get_payment_provider()


def test_startup_enforces_the_guard_under_a_payment_override(monkeypatch):
    settings = _guard_settings(
        monkeypatch,
        PROVIDER_MODE='fake',
        PAYMENT_PROVIDER_MODE='live',
        PAYSTACK_SANDBOX_ONLY='true',
        PAYSTACK_SECRET_KEY='sk_live_placeholder',
    )
    monkeypatch.setattr('app.main.get_settings', lambda: settings)

    async def _boot():
        async with lifespan(app):
            pass

    with pytest.raises(RuntimeError):
        asyncio.run(_boot())
