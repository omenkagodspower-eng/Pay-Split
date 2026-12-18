"""Staging-only synthetic webhook signer.

Mounted only when ``APP_ENV=staging``. The payload is hardcoded and the endpoint
accepts no request body, so it cannot be used to submit an arbitrary event. The
signature is computed over the exact bytes that are then sent through the real
webhook route, so signature verification is exercised, never bypassed.

Neither the secret nor the generated signature is returned or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
from fastapi import APIRouter, Depends, Request

from app.api.v1.internal import _require_internal_secret
from app.core.config import get_settings
from app.core.errors import NotFound, PermissionDenied

router = APIRouter(prefix="/internal/test", tags=["internal"])

def webhook_path() -> str:
    """The mounted Paystack webhook route, tracking the configured API prefix.

    Derived rather than hardcoded: the webhook router is mounted at
    ``settings.api_v1_prefix`` + ``/webhooks/paystack``, so a literal here would
    silently diverge if the prefix were ever configured differently.
    """
    return f"{get_settings().api_v1_prefix.rstrip('/')}/webhooks/paystack"

# The exact Stage 1 payload. Fixed on purpose: there is no way to supply another one.
STAGE1_PAYLOAD: dict = {
    "event": "charge.success",
    "data": {
        "id": 900001,
        "reference": "synthetic-stage1-001",
        "amount": 2000000,
        "paid_at": "2026-12-18T06:30:00.000Z",
        "customer": {
            "email": "synthetic@example.com",
            "customer_code": "CUS_synthetic_stage1",
        },
        "authorization": {"receiver_bank_account_number": "9999999999"},
        "dedicated_account": {"account_number": "9999999999"},
    },
}

# The bytes that are signed are the bytes that are sent.
STAGE1_BODY: bytes = json.dumps(STAGE1_PAYLOAD, separators=(",", ":")).encode("utf-8")


def sign_stage1_body() -> str:
    """HMAC-SHA512 of the fixed body, keyed exactly as ``verify_webhook`` keys it."""
    settings = get_settings()
    if settings.effective_payment_mode != "live":
        raise PermissionDenied("synthetic signing requires the live payment adapter")
    key = (settings.paystack_webhook_secret or settings.paystack_secret_key or "").encode("utf-8")
    if not key:
        raise NotFound()
    return hmac.new(key, STAGE1_BODY, hashlib.sha512).hexdigest()


@router.post(
    "/synthetic-charge-success",
    dependencies=[Depends(_require_internal_secret)],
    include_in_schema=False,
)
async def synthetic_charge_success(request: Request) -> dict:
    """Sign the fixed Stage 1 payload and submit it through the real webhook route."""
    if not get_settings().is_staging:
        raise NotFound()

    signature = sign_stage1_body()

    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://staging.internal") as client:
        response = await client.post(
            webhook_path(),
            content=STAGE1_BODY,
            headers={
                "Content-Type": "application/json",
                "X-Paystack-Signature": signature,
            },
        )

    try:
        body = response.json()
    except ValueError:
        body = {"detail": "webhook returned a non-JSON body"}

    return {"status_code": response.status_code, "body": body}
