from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.wallet import WalletCreate, WalletDetailOut, WalletOut, WalletUpdate
from app.services import wallet_service

router = APIRouter(prefix="/wallets", tags=["wallets"])


@router.get("", response_model=list[WalletOut])
def list_wallets(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    return wallet_service.list_wallets(session, user)


@router.post("", response_model=WalletOut, status_code=status.HTTP_201_CREATED)
def create_wallet(
    payload: WalletCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return wallet_service.create_wallet(
        session, user, label=payload.label, kind=payload.kind
    )


@router.get("/{wallet_id}", response_model=WalletDetailOut)
def get_wallet(
    wallet_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    wallet = wallet_service.get_wallet(session, user, wallet_id)
    return WalletDetailOut(
        **WalletOut.model_validate(wallet).model_dump(),
        ledger_balance_minor=wallet_service.balance(session, wallet),
    )


@router.patch("/{wallet_id}", response_model=WalletOut)
def update_wallet(
    wallet_id: uuid.UUID,
    payload: WalletUpdate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return wallet_service.update_wallet(session, user, wallet_id, label=payload.label)


@router.get("/{wallet_id}/balance")
def wallet_balance(
    wallet_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
) -> dict:
    wallet = wallet_service.get_wallet(session, user, wallet_id)
    return {
        "wallet_id": str(wallet.id),
        "currency": wallet.currency,
        "balance_minor": wallet_service.balance(session, wallet),
    }
