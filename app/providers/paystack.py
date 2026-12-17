"""Paystack adapter.

Everything here is written against the documented HTTP API and is exercised in
this repository only through its interface: there are no sandbox keys in the
project, so **no Paystack call has been verified against the real sandbox**. The
adapter is isolated so that verification is a matter of configuration, not code.

Documented limitations that shape this file:

* Test-mode transfers always succeed. Failures cannot be produced in the
  sandbox, which is why the retry and failure paths are tested against the
  fault-injecting fake instead.
* ``/transfer`` answers ``pending``/``otp`` as well as ``success``. A caller must
  never read "the request returned" as "the money arrived".
* Webhooks are signed with HMAC-SHA512 of the *raw* body, keyed with the secret
  key. Reading the body through a model and re-serialising it breaks the digest,
  so verification takes bytes.
* Amounts are in kobo (the subunit), not naira. Sending naira would underpay by a
  factor of 100, so no conversion is done anywhere: kobo in, kobo out.
"""

from __future__ import annotations

import hashlib
import hmac

import httpx

from app.core.config import get_settings
from app.providers.base import (
    CollectionAccountResult,
    ProviderRejected,
    ProviderUnavailable,
    Recipient,
    ResolvedAccount,
    TransferOutcome,
    TransferResult,
)

# Sandbox dedicated virtual accounts must be requested from the test bank.
SANDBOX_PREFERRED_BANK = "test-bank"

# Paystack refuses a transfer reference it has already seen ("Reference already
# exists on a transfer"). That is not a failed payout: the original instruction may
# well have moved money, and this reference is our idempotency key, so the only safe
# reading is "unknown" until the original is verified by reference.
#
# Paystack documents no machine-readable error code for this: its error bodies are
# `{"status": false, "message": "..."}` plus an HTTP status, and its own error guide
# recommends pairing the message with the status code. So identification is
# structured where the body offers a code (some endpoints do), and falls back to the
# documented transfer wording where it does not. The wording list is deliberately
# narrow: a broad "duplicate" match would swallow unrelated rejections.
_DUPLICATE_CODE_VALUES = frozenset(
    {
        "duplicate_reference",
        "duplicate_transfer_reference",
        "duplicate_transaction_reference",
        "reference_exists",
        "reference_already_exists",
    }
)
_DUPLICATE_MESSAGE_PHRASES = (
    "reference already exists",
    "already exists on a transfer",
    "reference has already been used",
    "duplicate transaction reference",
    "duplicate transfer reference",
)


def _is_duplicate_reference(exc: ProviderRejected) -> bool:
    """Whether this rejection means "that reference has already been sent".

    Structured first: a `code`, `type`, `error` or `reason` field naming a duplicate
    reference is decisive. Only then the documented message wording, matched against
    a normalised string so spacing and case cannot defeat it.
    """
    payload = getattr(exc, "payload", None) or {}
    for key in ("code", "type", "error", "reason"):
        value = str(payload.get(key) or "").strip().lower()
        if value in _DUPLICATE_CODE_VALUES:
            return True
    text = " ".join(str(exc).lower().split())
    return any(phrase in text for phrase in _DUPLICATE_MESSAGE_PHRASES)


# Paystack answers a verify for a reference it never received with HTTP 404 and
# ``{"status": false, "message": "Transfer not found"}``. That is the only rejection
# that establishes the transfer does not exist. Every other rejection is a problem with
# the request (a bad key, a rate limit, a malformed call), which says nothing about
# whether the payout happened.
_TRANSFER_NOT_FOUND_CODES = {
    "transfer_not_found",
    "transfernotfound",
    "not_found",
    "notfound",
}
# The body has to be about the transfer, not merely about something missing: "merchant
# not found" is a configuration problem, not evidence that this reference was never sent.
_TRANSFER_NOT_FOUND_SUBJECTS = ("transfer", "reference")
_TRANSFER_NOT_FOUND_MARKERS = (
    "not found",
    "does not exist",
    "no transfer",
    "could not find",
    "cannot find",
    "unknown reference",
)


def _is_transfer_not_found(exc: ProviderRejected) -> bool:
    """Whether this rejection proves the reference does not exist.

    Two things have to agree: the status has to be 404, and the body has to say the
    *transfer* is missing. Structured codes are decisive on their own. A bare 404 is
    not evidence of anything, because a proxy, a renamed path or a misconfigured base
    URL all produce one, and reading that as "the payout never happened" would reverse
    a real commitment and authorise a second attempt for money that may have moved.
    """
    if exc.status_code != 404:
        return False
    payload = getattr(exc, "payload", None) or {}
    for key in ("code", "type", "error", "reason"):
        if str(payload.get(key) or "").strip().lower() in _TRANSFER_NOT_FOUND_CODES:
            return True
    text = " ".join(str(exc).lower().split())
    names_the_transfer = any(word in text for word in _TRANSFER_NOT_FOUND_SUBJECTS)
    says_it_is_missing = any(phrase in text for phrase in _TRANSFER_NOT_FOUND_MARKERS)
    return names_the_transfer and says_it_is_missing


_STATUS_MAP = {
    "success": TransferOutcome.SUCCESS,
    "pending": TransferOutcome.PENDING,
    "processing": TransferOutcome.PENDING,
    "queued": TransferOutcome.PENDING,
    "otp": TransferOutcome.PENDING,
    "failed": TransferOutcome.FAILED,
    "abandoned": TransferOutcome.FAILED,
    "reversed": TransferOutcome.FAILED,
}


class PaystackProvider:
    name = "paystack"

    def __init__(
        self,
        *,
        secret_key: str | None = None,
        base_url: str | None = None,
        webhook_secret: str | None = None,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        settings = get_settings()
        self._secret_key = secret_key or settings.paystack_secret_key
        if not self._secret_key:
            raise ProviderUnavailable("PAYSTACK_SECRET_KEY is not configured")
        self._base_url = (base_url or settings.paystack_base_url).rstrip("/")
        # Paystack signs with the secret key. A separate signing secret is
        # supported for accounts that rotate one, but it is the same algorithm.
        self._webhook_secret = webhook_secret or settings.paystack_webhook_secret
        self._timeout = timeout
        self._client = client

    # -- plumbing ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._secret_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs) -> dict:
        url = f"{self._base_url}{path}"
        try:
            if self._client is not None:
                response = self._client.request(
                    method, url, headers=self._headers(), timeout=self._timeout, **kwargs
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.request(method, url, headers=self._headers(), **kwargs)
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"paystack request failed: {exc}") from exc

        if response.status_code >= 500:
            raise ProviderUnavailable(f"paystack returned {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("paystack returned a non-JSON response") from exc
        if response.status_code >= 400 or not payload.get("status", False):
            raise ProviderRejected(
                str(payload.get("message") or f"paystack returned {response.status_code}"),
                status_code=response.status_code,
                payload=payload,
            )
        return payload.get("data") or {}

    # -- accounts ---------------------------------------------------------
    def resolve_account(self, account_number: str, bank_code: str) -> ResolvedAccount:
        data = self._request(
            "GET",
            "/bank/resolve",
            params={"account_number": account_number, "bank_code": bank_code},
        )
        return ResolvedAccount(
            account_number=str(data.get("account_number", account_number)),
            account_name=str(data.get("account_name", "")),
            bank_code=bank_code,
        )

    def create_transfer_recipient(
        self, *, name: str, account_number: str, bank_code: str
    ) -> Recipient:
        data = self._request(
            "POST",
            "/transferrecipient",
            json={
                "type": "nuban",
                "name": name,
                "account_number": account_number,
                "bank_code": bank_code,
                "currency": "NGN",
            },
        )
        return Recipient(
            recipient_code=str(data.get("recipient_code", "")),
            account_number=account_number,
            bank_code=bank_code,
        )

    # -- payouts ----------------------------------------------------------
    def initiate_transfer(
        self,
        *,
        recipient_code: str,
        amount_minor: int,
        reference: str,
        reason: str,
    ) -> TransferResult:
        """Start a payout.

        A transport failure is reported as ``unknown`` rather than raised: the
        provider may or may not have received the instruction, and the caller
        must verify before doing anything else.
        """
        try:
            data = self._request(
                "POST",
                "/transfer",
                json={
                    "source": "balance",
                    # Paystack amounts are in kobo, the same unit the ledger uses.
                    "amount": amount_minor,
                    "recipient": recipient_code,
                    "reason": reason,
                    "reference": reference,
                    "currency": "NGN",
                },
            )
        except ProviderUnavailable as exc:
            return TransferResult(
                outcome=TransferOutcome.UNKNOWN,
                provider_reference=reference,
                message=str(exc)[:200],
            )
        except ProviderRejected as exc:
            message = str(exc)
            if _is_duplicate_reference(exc):
                # Someone already sent this reference. Do not call it failed, and do
                # not send again: report it as unknown so the caller verifies the
                # original transfer and follows what the provider actually did.
                return TransferResult(
                    outcome=TransferOutcome.UNKNOWN,
                    provider_reference=reference,
                    message=f"duplicate reference, outcome unverified: {message}"[:200],
                )
            return TransferResult(
                outcome=TransferOutcome.FAILED,
                provider_reference=reference,
                message=message[:200],
            )

        status = str(data.get("status", "")).lower()
        return TransferResult(
            outcome=_STATUS_MAP.get(status, TransferOutcome.UNKNOWN),
            provider_reference=str(data.get("reference", reference)),
            provider_transfer_code=(
                str(data.get("transfer_code")) if data.get("transfer_code") else None
            ),
            message=str(data.get("status", status))[:200],
        )

    def verify_transfer(self, reference: str) -> TransferResult:
        try:
            data = self._request("GET", f"/transfer/verify/{reference}")
        except ProviderUnavailable:
            raise
        except ProviderRejected as exc:
            if not _is_transfer_not_found(exc):
                # An API-level rejection is a problem with the question, not an answer
                # about the money: 401 and 403 mean the key was refused, 429 means we
                # were throttled, 400 means the call was malformed, and a 404 whose body
                # does not name the transfer means the request went somewhere else.
                # Propagate all of them. The caller keeps the commitment, records the
                # problem and asks again later; calling any of them FAILED here would
                # reverse the ledger and allow a second payout for a transfer that may
                # have been sent.
                raise
            # Confirmed: the provider holds no transfer under this reference, so this
            # attempt never left. Only now is "failed" an honest answer.
            return TransferResult(
                outcome=TransferOutcome.FAILED,
                provider_reference=reference,
                message=f"unknown reference: {exc}"[:200],
            )
        status = str(data.get("status", "")).lower()
        return TransferResult(
            outcome=_STATUS_MAP.get(status, TransferOutcome.UNKNOWN),
            provider_reference=str(data.get("reference", reference)),
            provider_transfer_code=(
                str(data.get("transfer_code")) if data.get("transfer_code") else None
            ),
            message=str(data.get("status", status))[:200],
        )

    # -- collection accounts ---------------------------------------------
    def create_collection_account(
        self, *, email: str, full_name: str, phone: str | None
    ) -> CollectionAccountResult:
        settings = get_settings()
        preferred_bank = (
            SANDBOX_PREFERRED_BANK if settings.provider_mode == "live" else "test-bank"
        )
        body: dict = {"customer": email, "preferred_bank": preferred_bank}
        if phone:
            body["phone"] = phone
        data = self._request("POST", "/dedicated_account", json=body)
        bank = data.get("bank") or {}
        customer = data.get("customer") or {}
        return CollectionAccountResult(
            account_number=str(data.get("account_number", "")),
            bank_name=str(bank.get("name", "")),
            account_name=str(data.get("account_name", "")),
            provider_account_id=str(data.get("id", "")),
            provider_customer_code=(
                str(customer.get("customer_code")) if customer.get("customer_code") else None
            ),
        )

    # -- webhooks ---------------------------------------------------------
    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        key = (self._webhook_secret or self._secret_key).encode("utf-8")
        expected = hmac.new(key, raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(expected, signature)
