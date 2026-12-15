"""The fake payment provider must be able to fail on demand.

Paystack's sandbox cannot fail a transfer ("test transfers always return
success"), so the failure and retry paths are exercised here. This is a documented
limitation of the provider, not of the application.
"""

from __future__ import annotations

from app.providers.base import TransferOutcome
from app.providers.fake import FakePaymentProvider


def test_transfer_is_idempotent_on_reference():
    provider = FakePaymentProvider()
    first = provider.initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-abc", reason="test"
    )
    second = provider.initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-abc", reason="test"
    )
    assert first == second
    assert first.outcome is TransferOutcome.SUCCESS


def test_failures_can_be_injected():
    provider = FakePaymentProvider()
    provider.fail_next = 2
    failed = provider.initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-1", reason="test"
    )
    assert failed.outcome is TransferOutcome.FAILED

    still_failing = provider.initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-2", reason="test"
    )
    assert still_failing.outcome is TransferOutcome.FAILED

    recovered = provider.initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-3", reason="test"
    )
    assert recovered.outcome is TransferOutcome.SUCCESS


def test_unknown_reference_verifies_as_pending():
    provider = FakePaymentProvider()
    assert provider.verify_transfer("never-sent").outcome is TransferOutcome.PENDING


def test_account_resolution_rejects_unresolvable_numbers():
    provider = FakePaymentProvider()
    assert provider.resolve_account("0123456789", "058").account_name == "TEST ACCOUNT 6789"
    try:
        provider.resolve_account("012340000", "058")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected a resolution failure")
