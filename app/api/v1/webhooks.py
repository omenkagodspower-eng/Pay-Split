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


@router.post("/paystack", include_in_schema=True)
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
    return {
        "status": "ok",
        "outcome": result.status.value,
        "duplicate": result.duplicate,
        "detail": result.detail,
    }


@router.post("/dojah", include_in_schema=True)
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
