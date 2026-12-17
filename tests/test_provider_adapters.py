"""Adapter behaviour, exercised against a fake HTTP transport.

These tests prove the adapters build the right requests and map the right
answers. They are **not** evidence that the sandboxes work: no request leaves the
process, and no sandbox key exists in this repository. A real integration claim
needs a call to Paystack or Dojah with their own keys.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from app.providers.base import (
    ProviderRejected,
    ProviderUnavailable,
    TransferOutcome,
)
from app.providers.dojah import DojahProvider
from app.providers.paystack import PaystackProvider
from app.providers.resend import ResendEmailProvider

SECRET = "sk_test_dummy_key_for_unit_tests"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _paystack(handler) -> PaystackProvider:
    return PaystackProvider(
        secret_key=SECRET,
        base_url="https://api.paystack.test",
        webhook_secret=SECRET,
        client=_client(handler),
    )


def test_resolve_account_uses_bearer_auth_and_returns_the_name():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(
            200,
            json={
                "status": True,
                "data": {"account_number": "0123456789", "account_name": "ADA OBI"},
            },
        )

    resolved = _paystack(handler).resolve_account("0123456789", "058")
    assert resolved.account_name == "ADA OBI"
    assert "account_number=0123456789" in seen["url"]
    assert seen["auth"] == f"Bearer {SECRET}"


def test_transfer_amount_is_sent_in_kobo():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"status": True, "data": {"status": "success", "transfer_code": "TRF_1"}},
        )

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=4_000_000, reference="ref-1", reason="salary"
    )
    assert seen["amount"] == 4_000_000  # kobo, not naira
    assert seen["reference"] == "ref-1"
    assert result.outcome is TransferOutcome.SUCCESS


def test_pending_transfer_is_not_success():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": True, "data": {"status": "pending"}})

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-2", reason="x"
    )
    assert result.outcome is TransferOutcome.PENDING


def test_otp_required_is_treated_as_pending():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": True, "data": {"status": "otp"}})

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-3", reason="x"
    )
    assert result.outcome is TransferOutcome.PENDING


def test_server_error_is_unknown_not_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"status": False})

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-4", reason="x"
    )
    assert result.outcome is TransferOutcome.UNKNOWN


def test_timeout_is_unknown_not_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out")

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-5", reason="x"
    )
    assert result.outcome is TransferOutcome.UNKNOWN


def test_rejected_transfer_is_failed_with_a_message():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"status": False, "message": "insufficient balance"})

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-6", reason="x"
    )
    assert result.outcome is TransferOutcome.FAILED
    assert "insufficient" in (result.message or "")


def test_a_duplicate_transfer_reference_is_unknown_not_failed():
    """Paystack refuses a reference it has already seen. That is not a failed payout.

    The original instruction may have moved money, and the reference is our
    idempotency key, so the only safe reading is unknown: the caller must verify the
    original transfer by reference instead of sending again.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"status": False, "message": "Reference already exists on a transfer"},
        )

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-dup", reason="x"
    )
    assert result.outcome is TransferOutcome.UNKNOWN
    assert "duplicate" in (result.message or "").lower()
    assert result.provider_reference == "ref-dup"


def test_a_duplicate_transaction_reference_is_also_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"status": False, "message": "Duplicate Transaction Reference"}
        )

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-dup-2", reason="x"
    )
    assert result.outcome is TransferOutcome.UNKNOWN


def test_a_structured_duplicate_code_is_unknown_without_reading_the_message():
    """A code, where the provider sends one, decides it on its own.

    The message here deliberately says nothing about a reference, so only the
    structured field can produce the answer.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"status": False, "message": "request refused", "code": "duplicate_reference"},
        )

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-dup-1", reason="x"
    )
    assert result.outcome is TransferOutcome.UNKNOWN
    assert "unverified" in (result.message or "")


def test_an_unrelated_rejection_that_mentions_duplicate_is_still_failed():
    """Narrow matching: the word alone must not turn a refusal into an unknown.

    Treating every rejection that happens to say "duplicate" as a duplicate
    reference would keep reservations alive for a payout that never left.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"status": False, "message": "duplicate storefront name is taken"}
        )

    result = _paystack(handler).initiate_transfer(
        recipient_code="RCP_1", amount_minor=1000, reference="ref-dup-2", reason="x"
    )
    assert result.outcome is TransferOutcome.FAILED
    assert "storefront" in (result.message or "")


def _verify_against(status: int, payload: dict) -> PaystackProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    return _paystack(handler)


def test_verify_of_a_confirmed_missing_transfer_is_failed():
    """Paystack's documented answer for a reference it never received.

    `GET /transfer/verify/:reference` for an unknown reference is HTTP 404 with
    `{"status": false, "message": "Transfer not found"}`. That is the one rejection
    that establishes the transfer does not exist, so it is the one that may be
    reported as a failed verification.
    """
    provider = _verify_against(404, {"status": False, "message": "Transfer not found"})

    result = provider.verify_transfer("ref-unknown")

    assert result.outcome is TransferOutcome.FAILED
    assert "unknown reference" in (result.message or "")


def test_a_structured_not_found_code_is_failed_without_reading_the_message():
    provider = _verify_against(
        404, {"status": False, "message": "request refused", "code": "transfer_not_found"}
    )

    assert provider.verify_transfer("ref-structured").outcome is TransferOutcome.FAILED


def test_a_bare_404_does_not_prove_the_transfer_is_missing():
    """A proxy, a renamed path and a wrong base URL all answer 404.

    Reading one of those as "the payout never happened" would reverse a real
    commitment and authorise a second attempt, so the body has to name the transfer
    before a 404 means anything.
    """
    provider = _verify_against(404, {"status": False, "message": "invalid endpoint"})

    with pytest.raises(ProviderRejected) as caught:
        provider.verify_transfer("ref-bare-404")

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (400, {"status": False, "message": "Invalid reference supplied"}),
        (401, {"status": False, "message": "Invalid key"}),
        (403, {"status": False, "message": "You cannot perform this action"}),
        (429, {"status": False, "message": "Rate limit exceeded"}),
    ],
)
def test_an_api_rejection_is_inconclusive_not_a_failed_transfer(status, payload):
    """A refused call is a problem with the question, not an answer about the money.

    Authentication, permission and throttling failures say nothing about whether the
    payout left. Turning any of them into ``FAILED`` would reverse the ledger and let
    the retry path send the money again.
    """
    provider = _verify_against(status, payload)

    with pytest.raises(ProviderRejected) as caught:
        provider.verify_transfer("ref-refused")

    assert caught.value.status_code == status


def test_a_5xx_verification_is_unavailable_not_failed():
    provider = _verify_against(503, {"status": False, "message": "Service unavailable"})

    with pytest.raises(ProviderUnavailable):
        provider.verify_transfer("ref-503")


def test_verify_propagates_transport_failure():
    """A timeout is not evidence that the transfer failed: it is no answer at all."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(ProviderUnavailable):
        _paystack(handler).verify_transfer("ref-7")


def test_collection_account_requests_the_test_bank_in_fake_mode():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "status": True,
                "data": {
                    "id": 42,
                    "account_number": "9912345678",
                    "account_name": "PAYSPLIT/ADA OBI",
                    "bank": {"name": "Test Bank"},
                    "customer": {"customer_code": "CUS_1"},
                },
            },
        )

    account = _paystack(handler).create_collection_account(
        email="ada@example.com", full_name="Ada Obi", phone="+2348012345678"
    )
    assert account.account_number == "9912345678"
    assert account.bank_name == "Test Bank"
    assert seen["preferred_bank"] == "test-bank"


def test_webhook_signature_uses_the_raw_body():
    provider = _paystack(lambda request: httpx.Response(200, json={}))
    body = b'{"event":"charge.success","data":{"id":1}}'
    signature = hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()
    assert provider.verify_webhook(body, signature) is True
    assert provider.verify_webhook(body, signature.upper()) is False
    assert provider.verify_webhook(body + b" ", signature) is False
    assert provider.verify_webhook(body, None) is False


def test_missing_secret_key_fails_fast(monkeypatch):
    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    from app.core.config import get_settings

    get_settings.cache_clear()
    with pytest.raises(ProviderUnavailable):
        PaystackProvider(secret_key="", base_url="https://api.paystack.test")
    get_settings.cache_clear()


def _dojah(handler) -> DojahProvider:
    return DojahProvider(
        app_id="app-id",
        secret_key="dojah-secret",
        base_url="https://api.dojah.test",
        client=_client(handler),
    )


def test_dojah_sends_the_secret_raw_without_bearer():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["app_id"] = request.headers["appid"]
        return httpx.Response(
            200, json={"entity": {"first_name": "ADA", "last_name": "OBI"}}
        )

    result = _dojah(handler).verify_bvn("22222222222", full_name="Ada Obi")
    assert seen["auth"] == "dojah-secret"  # not "Bearer dojah-secret"
    assert seen["app_id"] == "app-id"
    assert result.verified is True


def test_dojah_without_a_matching_name_is_not_verified():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"entity": {}})

    assert _dojah(handler).verify_bvn("22222222222", full_name="Ada Obi").verified is False


def test_dojah_client_error_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid credentials"})

    with pytest.raises(ProviderRejected):
        _dojah(handler).verify_nin("70123456789", full_name="Ada Obi")


def test_dojah_webhook_signature():
    provider = _dojah(lambda request: httpx.Response(200, json={}))
    body = b'{"event":"kyc.liveness"}'
    signature = hmac.new(b"dojah-secret", body, hashlib.sha512).hexdigest()
    assert provider.verify_webhook(body, signature) is True
    assert provider.verify_webhook(body, "nope") is False


def test_resend_posts_the_message():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "email_123"})

    provider = ResendEmailProvider(
        api_key="re_dummy", sender="PaySplit <no-reply@paysplit.test>", client=_client(handler)
    )
    message_id = provider.send(to="ada@example.com", subject="Hi", html="<p>Hello</p>")
    assert message_id == "email_123"
    assert seen["auth"] == "Bearer re_dummy"
    assert seen["body"]["to"] == ["ada@example.com"]


def test_resend_error_is_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "bad request"})

    provider = ResendEmailProvider(api_key="re_dummy", client=_client(handler))
    with pytest.raises(ProviderRejected):
        provider.send(to="ada@example.com", subject="Hi", html="<p>Hello</p>")
