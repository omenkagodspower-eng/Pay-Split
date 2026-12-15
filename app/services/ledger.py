"""Double-entry ledger.

Every movement of money is one ``LedgerTransaction`` whose entries sum to zero.
Nothing in the application writes a balance directly: balances are a projection
of these entries, and ``assert_wallet_balance`` proves the projection matches.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import Conflict, NotFound, ValidationError
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransactionStatus,
)
from app.models.ledger import LedgerAccount, LedgerEntry, LedgerTransaction, Wallet

SUSPENSE_CODE = "system:suspense"
FEES_CODE = "system:fees"


def collection_account_code(user_id: uuid.UUID) -> str:
    return f"collection:{user_id}"


def wallet_account_code(wallet_id: uuid.UUID) -> str:
    return f"wallet:{wallet_id}"


def get_or_create_system_account(
    session: Session, code: str, kind: LedgerAccountKind
) -> LedgerAccount:
    account = session.scalar(sa.select(LedgerAccount).where(LedgerAccount.code == code))
    if account is not None:
        return account
    account = LedgerAccount(code=code, kind=kind, currency="NGN")
    session.add(account)
    session.flush()
    return account


def create_account(
    session: Session,
    code: str,
    kind: LedgerAccountKind,
    *,
    owner_user_id: uuid.UUID | None = None,
) -> LedgerAccount:
    existing = session.scalar(sa.select(LedgerAccount).where(LedgerAccount.code == code))
    if existing is not None:
        raise Conflict("ledger account already exists", code=code)
    account = LedgerAccount(code=code, kind=kind, owner_user_id=owner_user_id, currency="NGN")
    session.add(account)
    session.flush()
    return account


@dataclass(frozen=True)
class Posting:
    account_id: uuid.UUID
    direction: EntryDirection
    amount_minor: int
    memo: str | None = None


def _assert_balanced(postings: list[Posting]) -> int:
    if len(postings) < 2:
        raise ValidationError("a ledger transaction needs at least two entries")
    debits = 0
    credits = 0
    for posting in postings:
        if posting.amount_minor <= 0:
            raise ValidationError("ledger entries must be positive amounts")
        if posting.direction is EntryDirection.DEBIT:
            debits += posting.amount_minor
        else:
            credits += posting.amount_minor
    if debits != credits:
        raise ValidationError(
            "ledger transaction does not balance", debits=debits, credits=credits
        )
    return debits


def post_transaction(
    session: Session,
    *,
    kind: TransactionKind,
    reference: str,
    postings: list[Posting],
    idempotency_key: str | None = None,
    description: str | None = None,
    external_ref: str | None = None,
    status: TransactionStatus = TransactionStatus.POSTED,
) -> LedgerTransaction:
    """Write one balanced transaction. Idempotent on ``idempotency_key``."""
    if idempotency_key:
        existing = session.scalar(
            sa.select(LedgerTransaction).where(
                LedgerTransaction.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            return existing

    total = _assert_balanced(postings)
    transaction = LedgerTransaction(
        kind=kind,
        status=status,
        reference=reference,
        idempotency_key=idempotency_key,
        description=description,
        amount_minor=total,
        currency="NGN",
        external_ref=external_ref,
        posted_at=sa.func.now() if status is TransactionStatus.POSTED else None,
    )
    try:
        # A savepoint, so a concurrent writer that wins the unique constraint does
        # not poison this transaction: the duplicate is simply returned.
        with session.begin_nested():
            session.add(transaction)
            session.flush()
    except IntegrityError:
        if not idempotency_key:
            raise
        existing = session.scalar(
            sa.select(LedgerTransaction).where(
                LedgerTransaction.idempotency_key == idempotency_key
            )
        )
        if existing is None:
            raise
        return existing

    for posting in postings:
        session.add(
            LedgerEntry(
                transaction_id=transaction.id,
                account_id=posting.account_id,
                direction=posting.direction,
                amount_minor=posting.amount_minor,
                memo=posting.memo,
            )
        )
    session.flush()
    return transaction


def lock_account(session: Session, account_id: uuid.UUID) -> None:
    """Take a row lock on one account for the rest of the transaction.

    Balances are derived from entries, so a plain read cannot stop a second
    transaction from reading the same balance and then posting against it: both
    would see enough money and the account would overdraw. Locking the account row
    first makes the read and the posting one serialised unit of work, because the
    next transaction blocks here until this one commits and then re-reads the
    balance it now sees.

    The lock is released by commit or rollback. It is deliberately per account, so
    two payouts from different accounts never wait on each other.
    """
    locked = session.execute(
        sa.select(LedgerAccount.id).where(LedgerAccount.id == account_id).with_for_update()
    ).first()
    if locked is None:  # pragma: no cover - accounts are created with their owner
        raise NotFound("ledger account not found")


def account_balance(session: Session, account_id: uuid.UUID) -> int:
    """Signed balance of one ledger account, derived from entries only."""
    stmt = sa.select(
        sa.func.coalesce(
            sa.func.sum(
                sa.case(
                    (
                        LedgerEntry.direction == EntryDirection.CREDIT,
                        LedgerEntry.amount_minor,
                    ),
                    else_=-LedgerEntry.amount_minor,
                )
            ),
            0,
        )
    ).where(LedgerEntry.account_id == account_id)
    return int(session.scalar(stmt) or 0)


def wallet_balance(session: Session, wallet: Wallet) -> int:
    return account_balance(session, wallet.ledger_account_id)


def lock_wallet(session: Session, wallet_id: uuid.UUID) -> Wallet:
    """Take a row lock so concurrent postings cannot race on the cached balance."""
    wallet = session.scalar(
        sa.select(Wallet).where(Wallet.id == wallet_id).with_for_update()
    )
    if wallet is None:  # pragma: no cover - caller always has a valid wallet
        raise ValidationError("wallet not found")
    return wallet


def sync_wallet_balance(session: Session, wallet: Wallet) -> int:
    """Recompute and store the cached balance from the ledger."""
    balance = wallet_balance(session, wallet)
    if balance < 0:
        raise ValidationError(
            "wallet balance would be negative", wallet_id=str(wallet.id), balance=balance
        )
    wallet.balance_minor = balance
    wallet.version = wallet.version + 1
    session.flush()
    return balance


def assert_wallet_balance(session: Session, wallet: Wallet) -> None:
    """Invariant check used by reconciliation and by tests."""
    derived = wallet_balance(session, wallet)
    if derived != wallet.balance_minor:
        raise ValidationError(
            "wallet cached balance diverges from the ledger",
            wallet_id=str(wallet.id),
            cached=wallet.balance_minor,
            derived=derived,
        )


def total_balance(session: Session) -> int:
    """Sum of every account balance. Must always be zero: entries are balanced."""
    stmt = sa.select(
        sa.func.coalesce(
            sa.func.sum(
                sa.case(
                    (
                        LedgerEntry.direction == EntryDirection.CREDIT,
                        LedgerEntry.amount_minor,
                    ),
                    else_=-LedgerEntry.amount_minor,
                )
            ),
            0,
        )
    )
    return int(session.scalar(stmt) or 0)


def assert_book_balanced(session: Session) -> None:
    """Whole-book invariant: the ledger sums to zero across all accounts."""
    total = total_balance(session)
    if total != 0:
        raise ValidationError("ledger does not balance", total=total)
