"""Resend adapter for transactional email."""

from __future__ import annotations

import httpx

from app.core.config import get_settings
from app.providers.base import ProviderRejected, ProviderUnavailable


class ResendEmailProvider:
    name = "resend"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        sender: str | None = None,
        base_url: str = "https://api.resend.com",
        timeout: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        settings = get_settings()
        self._api_key = api_key or settings.resend_api_key
        if not self._api_key:
            raise ProviderUnavailable("RESEND_API_KEY is not configured")
        self._sender = sender or settings.email_from
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._client = client

    def send(self, *, to: str, subject: str, html: str, text: str | None = None) -> str:
        body: dict = {"from": self._sender, "to": [to], "subject": subject, "html": html}
        if text:
            body["text"] = text
        try:
            if self._client is not None:
                response = self._client.post(
                    f"{self._base_url}/emails",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=body,
                    timeout=self._timeout,
                )
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.post(
                        f"{self._base_url}/emails",
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=body,
                    )
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"resend request failed: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderRejected(f"resend returned {response.status_code}")
        return str(response.json().get("id", ""))
