from __future__ import annotations

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.collection import CollectionAccountOut
from app.services import collection_service

router = APIRouter(prefix="/collection-account", tags=["collection"])


def _to_out(session: Session, account) -> CollectionAccountOut:
    return CollectionAccountOut(
        id=str(account.id),
        account_number=account.account_number,
        bank_name=account.bank_name,
        account_name=account.account_name,
        currency=account.currency,
        is_active=account.is_active,
        balance_minor=collection_service.collection_balance(session, account),
        created_at=account.created_at,
    )


@router.post("", response_model=CollectionAccountOut, status_code=status.HTTP_201_CREATED)
def create_collection_account(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    """Open the dedicated account the salary is paid into.

    Idempotent: calling it twice returns the same account rather than opening a
    second one, which would split the user's salary across two places.
    """
    account = collection_service.create_collection_account(session, user)
    return _to_out(session, account)


@router.get("", response_model=CollectionAccountOut)
def get_collection_account(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    account = collection_service.get_collection_account(session, user)
    if account is None:
        from app.core.errors import NotFound

        raise NotFound("no collection account has been created for this user")
    return _to_out(session, account)
