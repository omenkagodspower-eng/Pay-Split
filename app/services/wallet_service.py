"""Wallets and their ledger accounts."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.errors import Conflict, NotFound
from app.models.enums import LedgerAccountKind, WalletKind, WalletStatus
from app.models.ledger import Wallet
from app.models.user import User
from app.services import ledger


def _create_wallet(
    session: Session, user: User, kind: WalletKind, label: str
) -> Wallet:
    # The ledger account code embeds the wallet id, so the id is allocated first
    # and the wallet is inserted already complete: no row ever exists without its
    # ledger account.
    wallet_id = uuid.uuid4()
    account = ledger.create_account(
        session,
        ledger.wallet_account_code(wallet_id),
        LedgerAccountKind.WALLET,
        owner_user_id=user.id,
    )
    wallet = Wallet(
        id=wallet_id,
        user_id=user.id,
        kind=kind,
        label=label,
        currency="NGN",
        ledger_account_id=account.id,
    )
    session.add(wallet)
    session.flush()
    return wallet


def create_default_wallets(session: Session, user: User) -> list[Wallet]:
    """Every user gets a main wallet and a savings wallet at registration."""
    main = _create_wallet(session, user, WalletKind.MAIN, "Main wallet")
    savings = _create_wallet(session, user, WalletKind.SAVINGS, "Savings")
    return [main, savings]


def create_wallet(
    session: Session, user: User, *, label: str, kind: WalletKind = WalletKind.SAVINGS
) -> Wallet:
    if kind is WalletKind.MAIN:
        existing_main = session.scalar(
            sa.select(Wallet).where(Wallet.user_id == user.id, Wallet.kind == WalletKind.MAIN)
        )
        if existing_main is not None:
            raise Conflict("this user already has a main wallet")
    return _create_wallet(session, user, kind, label)


def list_wallets(session: Session, user: User) -> list[Wallet]:
    return list(
        session.scalars(
            sa.select(Wallet)
            .where(Wallet.user_id == user.id)
            .order_by(Wallet.created_at, Wallet.label)
        ).all()
    )


def get_wallet(session: Session, user: User, wallet_id: uuid.UUID) -> Wallet:
    """Ownership is part of the lookup, so another user's wallet is a 404."""
    wallet = session.scalar(
        sa.select(Wallet).where(Wallet.id == wallet_id, Wallet.user_id == user.id)
    )
    if wallet is None:
        raise NotFound("wallet not found")
    return wallet


def update_wallet(session: Session, user: User, wallet_id: uuid.UUID, *, label: str) -> Wallet:
    wallet = get_wallet(session, user, wallet_id)
    wallet.label = label.strip()
    session.flush()
    return wallet


def freeze_wallet(session: Session, user: User, wallet_id: uuid.UUID) -> Wallet:
    wallet = get_wallet(session, user, wallet_id)
    wallet.status = WalletStatus.FROZEN
    session.flush()
    return wallet


def balance(session: Session, wallet: Wallet) -> int:
    """Live balance from the ledger, not the cached column."""
    return ledger.wallet_balance(session, wallet)
