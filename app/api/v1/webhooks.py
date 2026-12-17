"""Provider callbacks.

The raw body is read before anything parses it, because the signature covers the
exact bytes. A callback that fails verification is rejected with 401 and is not
stored: an unsigned event is not evidence of anything.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.providers.registry import get_kyc_provider, get_payment_provider
from app.services import webhook_service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post(
    "/paystack",
    include_in_schema=True,
    summary="Paystack callback",
    description=(
        "Signed with HMAC-SHA512 of the exact request body, keyed with the secret key "
        "and sent in `X-Paystack-Signature`. Amounts in the payload are kobo. "
        "Handled events: `charge.success` (a salary arrived), `transfer.success`, "
        "`transfer.failed`, `transfer.reversed`. A replayed delivery of an event that "
        "has already been processed is acknowledged with `duplicate: true` and not "
        "processed again. A delivery that fails for a reason that may pass, such as a "
        "deadlock, is answered with 503 and the same event may be delivered again: "
        "the stored event is then picked up and finished rather than ignored."
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object"},
                    "examples": {
                        "salary_arrived": {
                            "summary": "charge.success: a salary landed",
                            "value": {
                                "event": "charge.success",
                                "data": {
                                    "id": 302961,
                                    "reference": "salary-dec-2026",
                                    "amount": 45000000,
                                    "paid_at": "2026-12-15T09:00:00.000Z",
                                    "customer": {
                                        "email": "ada@example.com",
                                        "customer_code": "CUS_x1",
                                    },
                                    "authorization": {
                                        "receiver_bank_account_number": "9912345678"
                                    },
                                    "dedicated_account": {"account_number": "9912345678"},
                                },
                            },
                        },
                        "transfer_failed": {
                            "summary": "transfer.failed: a payout was returned",
                            "value": {
                                "event": "transfer.failed",
                                "data": {
                                    "id": 77120,
                                    "reference": "pst_9f2c1e4a5b6d7c8e9f0a1b2c3d4e5f60",
                                    "status": "failed",
                                },
                            },
                        },
                    },
                }
            },
        }
    },
)
async def paystack_webhook(
    request: Request,
    x_paystack_signature: str | None = Header(default=None, alias="X-Paystack-Signature"),
    session: Session = Depends(get_db),
):
    raw = await request.body()
    provider = get_payment_provider()
    if not provider.verify_webhook(raw, x_paystack_signature):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"code": "invalid_signature", "message": "signature verification failed"},
        )
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"code": "invalid_payload", "message": "body is not valid JSON"},
        )

    result = webhook_service.handle_paystack(session, payload)
    if result.transient:
        # The attempt failed for a reason that may not recur, so this is not an
        # acknowledgement: the provider must deliver the event again. The event row
        # is kept, with its payload and the error, so that redelivery has something
        # to pick up and an operator has something to read.
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "retry",
                "outcome": result.status.value,
                "duplicate": result.duplicate,
                "detail": result.detail,
            },
        )
    return {
        "status": "ok",
        "outcome": result.status.value,
        "duplicate": result.duplicate,
        "detail": result.detail,
    }


@router.post(
    "/dojah",
    include_in_schema=True,
    summary="Dojah callback",
    description=(
        "Liveness results. Verified with HMAC-SHA512 of the raw body and the secret "
        "key, in `X-Dojah-Signature`. The header name is an assumption: confirm it in "
        "the Dojah dashboard before relying on liveness in production."
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {"type": "object"},
                    "examples": {
                        "liveness_passed": {
                            "summary": "A liveness session passed",
                            "value": {
                                "event": "kyc.liveness",
                                "data": {
                                    "reference": "liveness_9c1e8d5b2a7f6e10",
                                    "status": "success",
                                },
                            },
                        }
                    },
                }
            },
        }
    },
)
async def dojah_webhook(
    request: Request,
    authorization: str | None = Header(default=None, alias="X-Dojah-Signature"),
    session: Session = Depends(get_db),
):
    raw = await request.body()
    provider = get_kyc_provider()
    if not provider.verify_webhook(raw, authorization):
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"code": "invalid_signature", "message": "signature verification failed"},
        )
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"code": "invalid_payload", "message": "body is not valid JSON"},
        )
    result = webhook_service.handle_dojah(session, payload)
    return {
        "status": "ok",
        "outcome": result.status.value,
        "duplicate": result.duplicate,
        "detail": result.detail,
    }
