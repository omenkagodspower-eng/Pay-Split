"""Provider selection. One place decides fake versus live."""

from __future__ import annotations

from functools import lru_cache

from app.core.config import get_settings
from app.providers.base import EmailProvider, KycProvider, PaymentProvider
from app.providers.fake import FakeEmailProvider, FakeKycProvider, FakePaymentProvider


@lru_cache
def _fake_payment() -> FakePaymentProvider:
    return FakePaymentProvider()


@lru_cache
def _fake_kyc() -> FakeKycProvider:
    return FakeKycProvider()


@lru_cache
def _fake_email() -> FakeEmailProvider:
    return FakeEmailProvider()


def get_payment_provider() -> PaymentProvider:
    settings = get_settings()
    if settings.effective_payment_mode == "live":
        # Before the real adapter exists, refuse a configuration that would move
        # real money while the operator believes they are testing.
        settings.require_sandbox_providers()
        from app.providers.paystack import PaystackProvider

        return PaystackProvider()
    return _fake_payment()


def get_transfer_provider() -> PaymentProvider:
    """The adapter used for outbound transfers.

    Deliberately separate from :func:`get_payment_provider` so collection can stay on
    the real Paystack API while transfers are mocked. Under
    ``PAYSTACK_TRANSFER_MODE=mock`` this never constructs the real adapter, so no
    outbound transfer request can be sent.
    """
    settings = get_settings()
    if settings.effective_transfer_mode == "live":
        settings.require_sandbox_providers()
        from app.providers.paystack import PaystackProvider

        return PaystackProvider()
    return _fake_payment()


def get_kyc_provider() -> KycProvider:
    settings = get_settings()
    if settings.effective_kyc_mode == "live":
        settings.require_sandbox_providers()
        from app.providers.dojah import DojahProvider

        return DojahProvider()
    return _fake_kyc()


def get_email_provider() -> EmailProvider:
    settings = get_settings()
    if settings.effective_email_mode == "live":
        settings.require_sandbox_providers()
        from app.providers.resend import ResendEmailProvider

        return ResendEmailProvider()
    return _fake_email()


def reset_providers() -> None:
    _fake_payment.cache_clear()
    _fake_kyc.cache_clear()
    _fake_email.cache_clear()
