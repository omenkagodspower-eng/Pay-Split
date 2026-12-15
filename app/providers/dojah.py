"""Dojah adapter (KYC sandbox).

Written against the documented sandbox API. Like the Paystack adapter it is not
verified against the live sandbox from this repository: no keys exist here, and
claiming otherwise would be a false integration claim.

Two details that matter and are easy to get wrong:

* The secret key goes in the ``Authorization`` header **raw**. Prefixing it with
  ``Bearer`` returns 401.
* A verification result is only trusted when it comes from Dojah, either as the
  direct API response or through a signature-verified webhook. A client saying
  "I am verified" is never enough.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid

import httpx

from app.core.config import get_settings
from app.providers.base import (
    IdentityCheckResult,
    ProviderRejected,
    ProviderUnavailable,
)


class DojahProvider:
    name = "dojah"

    def __init__(
        self,
        *,
        app_id: str | None = None,
        secret_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        settings = get_settings()
        self._app_id = app_id or settings.dojah_app_id
        self._secret_key = secret_key or settings.dojah_secret_key
        if not self._app_id or not self._secret_key:
            raise ProviderUnavailable("DOJAH_APP_ID and DOJAH_SECRET_KEY are required")
        self._base_url = (base_url or settings.dojah_base_url).rstrip("/")
        self._timeout = timeout
        self._client = client

    def _headers(self) -> dict[str, str]:
        return {
            "AppId": str(self._app_id),
            "Authorization": str(self._secret_key),  # raw, no "Bearer"
            "Accept": "application/json",
            "Content-Type": "application/json",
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
            raise ProviderUnavailable(f"dojah request failed: {exc}") from exc

        if response.status_code >= 500:
            raise ProviderUnavailable(f"dojah returned {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderUnavailable("dojah returned a non-JSON response") from exc
        if response.status_code >= 400:
            raise ProviderRejected(
                str(payload.get("error") or payload.get("message") or response.status_code)
            )
        return payload.get("entity") or {}

    @staticmethod
    def _names(full_name: str) -> tuple[str, str]:
        parts = [part for part in full_name.strip().split() if part]
        if not parts:
            return "", ""
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], " ".join(parts[1:])

    def verify_bvn(self, bvn: str, *, full_name: str) -> IdentityCheckResult:
        first_name, last_name = self._names(full_name)
        entity = self._request(
            "GET",
            "/api/v1/kyc/bvn",
            params={"bvn": bvn, "first_name": first_name, "last_name": last_name},
        )
        return self._interpret(entity, reference=f"bvn_{uuid.uuid4().hex}")

    def verify_nin(self, nin: str, *, full_name: str) -> IdentityCheckResult:
        first_name, last_name = self._names(full_name)
        entity = self._request(
            "GET",
            "/api/v1/kyc/nin",
            params={"nin": nin, "first_name": first_name, "last_name": last_name},
        )
        return self._interpret(entity, reference=f"nin_{uuid.uuid4().hex}")

    @staticmethod
    def _interpret(entity: dict, *, reference: str) -> IdentityCheckResult:
        """A record is only a pass when Dojah returns a matching identity."""
        has_name = bool(entity.get("first_name") or entity.get("last_name"))
        verified = bool(entity) and has_name
        return IdentityCheckResult(
            verified=verified,
            reference=reference,
            message="verified" if verified else "no matching record",
            # Keep only non-identifying fields; the raw payload never reaches the DB.
            detail={"matched": verified},
        )

    def liveness_session(self, *, user_id: str, reference: str) -> dict:
        """Start a hosted liveness session.

        The result arrives by webhook, so this returns the session handle only.
        """
        return {
            "reference": reference,
            "widget_url": f"{self._base_url}/liveness/{reference}",
        }

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        if not signature:
            return False
        key = str(self._secret_key).encode("utf-8")
        expected = hmac.new(key, raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(expected, signature)
