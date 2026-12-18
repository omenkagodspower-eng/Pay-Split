# PAYSTACK_TRANSFER_MODE=mock: outbound transfers are faked, collection stays real.
from __future__ import annotations

import contextlib

import httpx
import pytest

from app.core.config import get_settings
from app.providers import registry
from app.providers.fake import FakePaymentProvider
from app.providers.paystack import PaystackProvider

TEST_KEY = "sk_test_" + "a" * 32
LIVE_STAGING = dict(
    PROVIDER_MODE="fake",
    PAYMENT_PROVIDER_MODE="live",
    PAYSTACK_SANDBOX_ONLY="true",
    PAYSTACK_SECRET_KEY=TEST_KEY,
)


@pytest.fixture
def build(monkeypatch):
    def _build(**env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        settings = get_settings()
        monkeypatch.setattr(registry, "get_settings", lambda: settings)
        return settings

    yield _build
    get_settings.cache_clear()


def test_mock_selects_the_fake_transfer_adapter(build):
    s = build(**LIVE_STAGING, PAYSTACK_TRANSFER_MODE="mock")
    assert s.effective_payment_mode == "live"
    assert s.effective_transfer_mode == "fake"
    assert isinstance(registry.get_transfer_provider(), FakePaymentProvider)


def test_collection_stays_on_the_real_adapter_under_mock(build):
    build(**LIVE_STAGING, PAYSTACK_TRANSFER_MODE="mock")
    assert isinstance(registry.get_payment_provider(), PaystackProvider)


def test_unset_transfer_mode_inherits_the_payment_mode(build):
    s = build(**LIVE_STAGING)
    assert s.effective_transfer_mode == "live"
    assert isinstance(registry.get_transfer_provider(), PaystackProvider)


def test_global_fake_still_yields_fake_transfers(build):
    s = build(PROVIDER_MODE="fake")
    assert s.effective_transfer_mode == "fake"
    assert isinstance(registry.get_transfer_provider(), FakePaymentProvider)


def test_mock_mode_never_sends_an_external_transfer_request(monkeypatch, build):
    build(**LIVE_STAGING, PAYSTACK_TRANSFER_MODE="mock")
    calls = []

    def explode(*args, **kwargs):
        calls.append(args)
        raise AssertionError("mock transfer mode attempted an HTTP request")

    monkeypatch.setattr(httpx.Client, "request", explode)
    provider = registry.get_transfer_provider()
    provider.resolve_account("0123456789", "058")
    recipient = provider.create_transfer_recipient(
        name="Ada", account_number="0123456789", bank_code="058"
    )
    provider.initiate_transfer(
        recipient_code=recipient.recipient_code,
        amount_minor=1000,
        reference="mock-ref-1",
        reason="staging mock",
    )
    provider.verify_transfer("mock-ref-1")
    assert calls == []


def test_control_the_harness_does_detect_a_real_request(monkeypatch, build):
    # Proves the assertion above is meaningful: the real adapter does try to call out.
    build(**LIVE_STAGING)
    calls = []

    def explode(*args, **kwargs):
        calls.append(args)
        raise AssertionError("real adapter attempted an HTTP request")

    monkeypatch.setattr(httpx.Client, "request", explode)
    provider = registry.get_transfer_provider()
    with contextlib.suppress(Exception):
        provider.verify_transfer("real-ref-1")
    assert calls


def test_sandbox_guard_still_rejects_a_live_key_under_mock(build):
    s = build(
        PROVIDER_MODE="fake",
        PAYMENT_PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY="sk_live_" + "b" * 32,
        PAYSTACK_TRANSFER_MODE="mock",
    )
    with pytest.raises(RuntimeError):
        s.require_sandbox_providers()
