"""Ledger invariants. These are the tests that must never be allowed to fail."""

from __future__ import annotations

import pytest

from app.core.errors import ValidationError
from app.models.enums import EntryDirection, LedgerAccountKind
from app.services import ledger


def _accounts(session):
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
    )
    fees = ledger.get_or_create_system_account(session, ledger.FEES_CODE, LedgerAccountKind.FEES)
    return suspense, fees


def test_balanced_transaction_updates_both_accounts(session):
    suspense, fees = _accounts(session)
    transaction = ledger.post_transaction(
        session,
        kind=ledger.TransactionKind.ADJUSTMENT,
        reference="ref-1",
        postings=[
            ledger.Posting(suspense.id, EntryDirection.DEBIT, 1_000),
            ledger.Posting(fees.id, EntryDirection.CREDIT, 1_000),
        ],
    )
    assert transaction.amount_minor == 1_000
    assert ledger.account_balance(session, suspense.id) == -1_000
    assert ledger.account_balance(session, fees.id) == 1_000


def test_unbalanced_transaction_is_refused(session):
    suspense, fees = _accounts(session)
    with pytest.raises(ValidationError):
        ledger.post_transaction(
            session,
            kind=ledger.TransactionKind.ADJUSTMENT,
            reference="ref-unbalanced",
            postings=[
                ledger.Posting(suspense.id, EntryDirection.DEBIT, 1_000),
                ledger.Posting(fees.id, EntryDirection.CREDIT, 999),
            ],
        )


def test_single_entry_is_refused(session):
    suspense, _ = _accounts(session)
    with pytest.raises(ValidationError):
        ledger.post_transaction(
            session,
            kind=ledger.TransactionKind.ADJUSTMENT,
            reference="ref-single",
            postings=[ledger.Posting(suspense.id, EntryDirection.DEBIT, 1_000)],
        )


def test_non_positive_entry_is_refused(session):
    suspense, fees = _accounts(session)
    with pytest.raises(ValidationError):
        ledger.post_transaction(
            session,
            kind=ledger.TransactionKind.ADJUSTMENT,
            reference="ref-zero",
            postings=[
                ledger.Posting(suspense.id, EntryDirection.DEBIT, 0),
                ledger.Posting(fees.id, EntryDirection.CREDIT, 0),
            ],
        )


def test_idempotency_key_returns_the_same_transaction(session):
    suspense, fees = _accounts(session)
    first = ledger.post_transaction(
        session,
        kind=ledger.TransactionKind.ADJUSTMENT,
        reference="ref-idem",
        idempotency_key="cycle-1-item-1",
        postings=[
            ledger.Posting(suspense.id, EntryDirection.DEBIT, 500),
            ledger.Posting(fees.id, EntryDirection.CREDIT, 500),
        ],
    )
    second = ledger.post_transaction(
        session,
        kind=ledger.TransactionKind.ADJUSTMENT,
        reference="ref-idem-other",
        idempotency_key="cycle-1-item-1",
        postings=[
            ledger.Posting(suspense.id, EntryDirection.DEBIT, 500),
            ledger.Posting(fees.id, EntryDirection.CREDIT, 500),
        ],
    )
    assert first.id == second.id
    assert ledger.account_balance(session, fees.id) == 500


def test_wallet_projection_matches_the_ledger(client, user_headers, session):
    from app.models.ledger import Wallet

    wallets = client.get("/api/v1/wallets", headers=user_headers).json()
    main = next(wallet for wallet in wallets if wallet["kind"] == "main")
    wallet = session.get(Wallet, main["id"])
    suspense, _ = _accounts(session)

    ledger.post_transaction(
        session,
        kind=ledger.TransactionKind.ADJUSTMENT,
        reference="ref-wallet",
        postings=[
            ledger.Posting(suspense.id, EntryDirection.DEBIT, 2_500),
            ledger.Posting(wallet.ledger_account_id, EntryDirection.CREDIT, 2_500),
        ],
    )
    ledger.sync_wallet_balance(session, wallet)
    assert wallet.balance_minor == 2_500
    ledger.assert_wallet_balance(session, wallet)


def test_divergence_is_detected(client, user_headers, session):
    from app.models.ledger import Wallet

    wallets = client.get("/api/v1/wallets", headers=user_headers).json()
    main = next(wallet for wallet in wallets if wallet["kind"] == "main")
    wallet = session.get(Wallet, main["id"])
    wallet.balance_minor = 999
    session.flush()
    with pytest.raises(ValidationError):
        ledger.assert_wallet_balance(session, wallet)
