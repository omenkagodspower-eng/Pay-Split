"""Collection accounts and salary inflows.

The salary arrives in a dedicated account that PaySplit controls. That inflow is
the only money the platform ever distributes: a user's own bank account is never
debited.

Each user has exactly one collection account (enforced by a unique constraint)
backed by exactly one ledger account, so "where did this money land" has a single
answer that the ledger can prove.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import Conflict, ProviderError
from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    PayCycleStatus,
    TransactionKind,
)
from app.models.ledger import LedgerAccount
from app.models.user import User
from app.providers.base import PaymentProvider, ProviderRejected, ProviderUnavailable
from app.providers.registry import get_payment_provider
from app.services import audit, ledger, notification_service


def _collection_ledger_account(session: Session, user: User) -> LedgerAccount:
    code = ledger.collection_account_code(user.id)
    account = session.scalar(sa.select(LedgerAccount).where(LedgerAccount.code == code))
    if account is not None:
        return account
    return ledger.create_account(
        session, code, LedgerAccountKind.COLLECTION, owner_user_id=user.id
    )


def get_collection_account(session: Session, user: User) -> CollectionAccount | None:
    return session.scalar(
        sa.select(CollectionAccount).where(CollectionAccount.user_id == user.id)
    )


def create_collection_account(
    session: Session, user: User, *, provider: PaymentProvider | None = None
) -> CollectionAccount:
    """Create the user's dedicated account, or return the existing one.

    Idempotent by design: a retried request must not open a second account, which
    would split the user's salary across two places.
    """
    existing = get_collection_account(session, user)
    if existing is not None:
        return existing

    provider = provider or get_payment_provider()
    try:
        result = provider.create_collection_account(
            email=user.email, full_name=user.full_name, phone=user.phone
        )
    except (ProviderUnavailable, ProviderRejected) as exc:
        raise ProviderError(
            "the collection account could not be created with the provider",
            reason=str(exc)[:200],
        ) from exc

    account = CollectionAccount(
        user_id=user.id,
        provider=provider.name,
        provider_account_id=result.provider_account_id,
        provider_customer_code=result.provider_customer_code,
        account_number=result.account_number,
        bank_name=result.bank_name,
        account_name=result.account_name,
        currency="NGN",
        is_active=True,
        ledger_account_id=_collection_ledger_account(session, user).id,
    )
    session.add(account)
    session.flush()
    audit.record_audit(
        session,
        action="collection_account.created",
        entity_type="collection_account",
        actor_user_id=user.id,
        entity_id=account.id,
        detail={"account_number_last4": result.account_number[-4:]},
    )
    return account


def find_by_account_number(session: Session, account_number: str) -> CollectionAccount | None:
    return session.scalar(
        sa.select(CollectionAccount).where(
            CollectionAccount.account_number == account_number
        )
    )


def find_by_customer_code(session: Session, code: str) -> CollectionAccount | None:
    return session.scalar(
        sa.select(CollectionAccount).where(CollectionAccount.provider_customer_code == code)
    )


def period_key_for(paid_at) -> str:
    """Salary period key. One inflow per user per month is the platform's rule."""
    return paid_at.strftime("%Y-%m")


@dataclass(frozen=True)
class InflowResult:
    cycle: PayCycle
    created: bool


def record_inflow(
    session: Session,
    *,
    account: CollectionAccount,
    amount_minor: int,
    provider_reference: str,
    paid_at,
) -> InflowResult:
    """Book an arriving salary.

    The ``(user_id, period_key)`` constraint, not application logic, is what makes
    a duplicate salary impossible: a second deposit for the same period is
    recognised and left alone rather than distributed twice.
    """
    period_key = period_key_for(paid_at)
    existing = session.scalar(
        sa.select(PayCycle).where(
            PayCycle.user_id == account.user_id, PayCycle.period_key == period_key
        )
    )
    if existing is not None:
        return InflowResult(cycle=existing, created=False)

    user = session.get(User, account.user_id)
    assert user is not None

    if account.ledger_account_id is None:  # pragma: no cover - always set on create
        raise Conflict("collection account has no ledger account")
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )

    cycle = PayCycle(
        user_id=user.id,
        period_key=period_key,
        status=PayCycleStatus.PENDING,
        collection_account_id=account.id,
        gross_in_minor=amount_minor,
    )
    try:
        with session.begin_nested():
            session.add(cycle)
            session.flush()
    except IntegrityError:
        # Two deliveries of the same salary raced. The constraint decides, and the
        # loser reports the winner's cycle instead of opening a second one.
        existing = session.scalar(
            sa.select(PayCycle).where(
                PayCycle.user_id == account.user_id,
                PayCycle.period_key == period_key,
            )
        )
        if existing is None:  # pragma: no cover - only reachable on a real conflict
            raise
        return InflowResult(cycle=existing, created=False)

    ledger.post_transaction(
        session,
        kind=TransactionKind.SALARY_INFLOW,
        reference=f"inflow:{provider_reference}"[:80],
        idempotency_key=f"inflow:{provider_reference}"[:120],
        description=f"salary received for {period_key}",
        external_ref=provider_reference[:120],
        postings=[
            # Money arrives from outside: the collection account holds it, and the
            # suspense account carries the external counterparty balance.
            ledger.Posting(
                account_id=account.ledger_account_id,
                direction=EntryDirection.CREDIT,
                amount_minor=amount_minor,
                memo="salary inflow",
            ),
            ledger.Posting(
                account_id=suspense.id,
                direction=EntryDirection.DEBIT,
                amount_minor=amount_minor,
                memo="external inflow",
            ),
        ],
    )

    audit.record_audit(
        session,
        action="collection_account.inflow",
        entity_type="pay_cycle",
        actor_user_id=user.id,
        entity_id=cycle.id,
        detail={"amount_minor": amount_minor, "period_key": period_key},
    )
    notification_service.enqueue(
        session,
        template="salary_received",
        recipient=user.email,
        context={"name": user.full_name, "amount_minor": amount_minor, "period": period_key},
    )
    return InflowResult(cycle=cycle, created=True)


def collection_balance(session: Session, account: CollectionAccount) -> int:
    if account.ledger_account_id is None:  # pragma: no cover
        return 0
    return ledger.account_balance(session, account.ledger_account_id)


def collection_ledger_account_id(account: CollectionAccount) -> uuid.UUID:
    if account.ledger_account_id is None:  # pragma: no cover - set at creation
        raise Conflict("collection account has no ledger account")
    return account.ledger_account_id
