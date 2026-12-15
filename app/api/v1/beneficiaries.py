from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.beneficiary import BeneficiaryCreate, BeneficiaryOut, BeneficiaryUpdate
from app.schemas.common import MessageResponse
from app.services import beneficiary_service

router = APIRouter(prefix="/beneficiaries", tags=["beneficiaries"])


@router.get("", response_model=list[BeneficiaryOut])
def list_beneficiaries(
    active_only: bool = Query(default=False),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return beneficiary_service.list_beneficiaries(
        session, user, active_only=active_only
    )


@router.post("", response_model=BeneficiaryOut, status_code=status.HTTP_201_CREATED)
def create_beneficiary(
    payload: BeneficiaryCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return beneficiary_service.create_beneficiary(
        session,
        user,
        name=payload.name,
        account_number=payload.account_number,
        bank_code=payload.bank_code,
        bank_name=payload.bank_name,
    )


@router.get("/{beneficiary_id}", response_model=BeneficiaryOut)
def get_beneficiary(
    beneficiary_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return beneficiary_service.get_beneficiary(session, user, beneficiary_id)


@router.patch("/{beneficiary_id}", response_model=BeneficiaryOut)
def update_beneficiary(
    beneficiary_id: uuid.UUID,
    payload: BeneficiaryUpdate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return beneficiary_service.update_beneficiary(
        session, user, beneficiary_id, name=payload.name
    )


@router.delete("/{beneficiary_id}", response_model=MessageResponse)
def deactivate_beneficiary(
    beneficiary_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    beneficiary_service.deactivate_beneficiary(session, user, beneficiary_id)
    return MessageResponse(message="beneficiary deactivated")
