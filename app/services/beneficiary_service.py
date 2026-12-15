"""Beneficiaries, validated against the payment provider before they are usable."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.errors import Conflict, NotFound, ProviderError, ValidationError
from app.models.beneficiary import Beneficiary
from app.models.enums import BeneficiaryStatus
from app.models.user import User
from app.providers.base import PaymentProvider
from app.providers.registry import get_payment_provider


def _resolve(
    provider: PaymentProvider, account_number: str, bank_code: str
) -> str:
    try:
        resolved = provider.resolve_account(account_number, bank_code)
    except Exception as exc:  # provider errors must not leak as 500s
        raise ProviderError(
            "the account could not be verified with the bank", reason=str(exc)[:200]
        ) from exc
    return resolved.account_name


def create_beneficiary(
    session: Session,
    user: User,
    *,
    name: str,
    account_number: str,
    bank_code: str,
    bank_name: str,
) -> Beneficiary:
    account = account_number.strip()
    code = bank_code.strip()
    if not account.isdigit() or not 6 <= len(account) <= 20:
        raise ValidationError("account number must be 6 to 20 digits")

    duplicate = session.scalar(
        sa.select(Beneficiary).where(
            Beneficiary.user_id == user.id,
            Beneficiary.bank_code == code,
            Beneficiary.account_number == account,
        )
    )
    if duplicate is not None:
        raise Conflict("this beneficiary already exists")

    provider = get_payment_provider()
    resolved_name = _resolve(provider, account, code)
    recipient = provider.create_transfer_recipient(
        name=name, account_number=account, bank_code=code
    )

    beneficiary = Beneficiary(
        user_id=user.id,
        name=name.strip(),
        bank_code=code,
        bank_name=bank_name.strip(),
        account_number=account,
        resolved_account_name=resolved_name,
        status=BeneficiaryStatus.ACTIVE,
        provider_recipient_code=recipient.recipient_code,
    )
    session.add(beneficiary)
    session.flush()
    return beneficiary


def list_beneficiaries(session: Session, user: User, *, active_only: bool = False):
    stmt = sa.select(Beneficiary).where(Beneficiary.user_id == user.id)
    if active_only:
        stmt = stmt.where(Beneficiary.is_active.is_(True))
    return list(session.scalars(stmt.order_by(Beneficiary.created_at.desc())).all())


def get_beneficiary(session: Session, user: User, beneficiary_id: uuid.UUID) -> Beneficiary:
    beneficiary = session.scalar(
        sa.select(Beneficiary).where(
            Beneficiary.id == beneficiary_id, Beneficiary.user_id == user.id
        )
    )
    if beneficiary is None:
        raise NotFound("beneficiary not found")
    return beneficiary


def update_beneficiary(
    session: Session, user: User, beneficiary_id: uuid.UUID, *, name: str | None = None
) -> Beneficiary:
    beneficiary = get_beneficiary(session, user, beneficiary_id)
    if name is not None:
        if len(name.strip()) < 2:
            raise ValidationError("beneficiary name is too short")
        beneficiary.name = name.strip()
    session.flush()
    return beneficiary


def deactivate_beneficiary(
    session: Session, user: User, beneficiary_id: uuid.UUID
) -> Beneficiary:
    beneficiary = get_beneficiary(session, user, beneficiary_id)
    from app.models.split_rule import SplitRuleItem

    in_use = session.scalar(
        sa.select(sa.func.count())
        .select_from(SplitRuleItem)
        .where(SplitRuleItem.beneficiary_id == beneficiary.id)
    )
    if in_use:
        raise Conflict(
            "this beneficiary is used by a split rule; remove it from the rule first"
        )
    beneficiary.is_active = False
    session.flush()
    return beneficiary
