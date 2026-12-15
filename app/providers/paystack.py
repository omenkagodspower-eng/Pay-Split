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
                str(payload.get("message") or f"paystack returned {response.status_code}")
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
            return TransferResult(
                outcome=TransferOutcome.FAILED,
                provider_reference=reference,
                message=str(exc)[:200],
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
            # The provider does not know this reference: nothing was sent.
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
    def available_balance(self) -> int | None:
        """The merchant's NGN available balance, in kobo.

        Paystack reports the merchant balance rather than a per-virtual-account
        balance, so this is an upper bound for any single collection account.
        That is enough for the one question it is asked: does the provider hold
        at least as much cash as the ledger is about to claim?

        **Unverified.** No request has been made to Paystack from this repository,
        so the response shape below follows the documented ``GET /balance``
        payload and nothing more.
        """
        try:
            payload = self._request("GET", "/balance")
        except (ProviderUnavailable, ProviderRejected):
            return None
        rows = payload if isinstance(payload, list) else [payload]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("currency", "")).upper() != "NGN":
                continue
            try:
                return int(row["balance"])
            except (KeyError, TypeError, ValueError):
                return None
        return None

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
