from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.money import to_major, to_minor
from app.db.session import get_db
from app.models.enums import SplitTargetType
from app.models.user import User
from app.schemas.common import MessageResponse
from app.schemas.split_rule import (
    AllocationOut,
    RuleCreate,
    RuleItemIn,
    RuleOut,
    RuleUpdate,
    SplitPreviewOut,
    SplitPreviewRequest,
)
from app.services import split_engine, split_rule_service

router = APIRouter(prefix="/split-rules", tags=["split rules"])


def _to_inputs(items: list[RuleItemIn]) -> list[split_rule_service.ItemInput]:
    converted: list[split_rule_service.ItemInput] = []
    for item in items:
        converted.append(
            split_rule_service.ItemInput(
                target_type=item.target_type,
                target_id=item.target_id,
                fixed_amount_minor=(
                    to_minor(item.fixed_amount) if item.fixed_amount is not None else None
                ),
                percentage_bp=(
                    int(item.percentage * 100) if item.percentage is not None else None
                ),
            )
        )
    return converted


@router.get("", response_model=list[RuleOut])
def list_rules(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
):
    return split_rule_service.list_rules(session, user)


@router.post("", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(
    payload: RuleCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return split_rule_service.create_rule(
        session,
        user,
        name=payload.name,
        mode=payload.mode,
        items=_to_inputs(payload.items),
        priority=payload.priority,
        activate=payload.activate,
    )


@router.get("/{rule_id}", response_model=RuleOut)
def get_rule(
    rule_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return split_rule_service.get_rule(session, user, rule_id)


@router.patch("/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: uuid.UUID,
    payload: RuleUpdate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return split_rule_service.update_rule(
        session,
        user,
        rule_id,
        name=payload.name,
        priority=payload.priority,
        mode=payload.mode,
        items=_to_inputs(payload.items) if payload.items is not None else None,
    )


@router.delete("/{rule_id}", response_model=MessageResponse)
def delete_rule(
    rule_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    split_rule_service.delete_rule(session, user, rule_id)
    return MessageResponse(message="split rule deleted")


@router.post("/{rule_id}/activate", response_model=RuleOut)
def activate_rule(
    rule_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return split_rule_service.activate_rule(session, user, rule_id)


@router.post("/{rule_id}/deactivate", response_model=RuleOut)
def deactivate_rule(
    rule_id: uuid.UUID,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    return split_rule_service.deactivate_rule(session, user, rule_id)


@router.post("/{rule_id}/preview", response_model=SplitPreviewOut)
def preview_rule(
    rule_id: uuid.UUID,
    payload: SplitPreviewRequest,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_db),
):
    """Show exactly what a given salary would produce, without moving money."""
    rule = split_rule_service.get_rule(session, user, rule_id)
    plan = split_engine.calculate(
        to_minor(payload.gross_amount),
        rule.mode,
        split_rule_service.to_split_items(rule),
    )
    return SplitPreviewOut(
        gross_minor=plan.gross_minor,
        allocated_minor=plan.allocated_minor,
        unallocated_minor=plan.unallocated_minor,
        allocations=[
            AllocationOut(
                target_type=allocation.target_type,
                target_id=allocation.target_id,
                amount_minor=allocation.amount_minor,
                amount=to_major(allocation.amount_minor),
            )
            for allocation in plan.allocations
        ],
    )


@router.get("/targets/available")
def available_targets(
    user: User = Depends(get_current_user), session: Session = Depends(get_db)
) -> dict:
    """Destinations a rule can point at, so a client need not guess."""
    from app.services import beneficiary_service, wallet_service

    return {
        "beneficiaries": [
            {"id": str(item.id), "name": item.name, "bank_name": item.bank_name}
            for item in beneficiary_service.list_beneficiaries(session, user, active_only=True)
        ],
        "wallets": [
            {"id": str(item.id), "label": item.label, "kind": item.kind.value}
            for item in wallet_service.list_wallets(session, user)
        ],
        "target_types": [member.value for member in SplitTargetType],
    }
