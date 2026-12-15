"""Ledger invariants, checked from the outside.

Reconciliation is not a report: it is the assertion that the numbers the API
shows are the numbers the ledger proves. These tests break the invariants on
purpose to show the checks are real.
"""

from __future__ import annotations

import sqlalchemy as sa

from app.core.errors import ValidationError
from app.models.cycle import PayCycle
from app.models.ledger import Wallet
from app.services import execution_service, ledger
from tests.conftest import fund_salary, wallet_id_for


def test_whole_book_balances_after_a_full_flow(client, bvn_user, session, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "Split",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "70.00",
                },
                {"target_type": "wallet", "target_id": savings, "percentage": "30.00"},
            ],
        },
    )
    fund_salary(client, account["account_number"], amount_kobo=5_000_000, reference="recon-1")

    assert ledger.total_balance(session) == 0
    ledger.assert_book_balanced(session)

    cycle = session.scalar(sa.select(PayCycle))
    assert execution_service.reconcile(session, cycle)["balanced"] is True
    execution_service.assert_reconciled(session, cycle)

    wallet = session.get(Wallet, savings)
    ledger.assert_wallet_balance(session, wallet)


def test_a_tampered_wallet_balance_is_detected(client, bvn_user, session, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    savings = wallet_id_for(client, bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "All to savings",
            "mode": "percentage",
            "activate": True,
            "items": [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
        },
    )
    fund_salary(client, account["account_number"], amount_kobo=1_000_000, reference="recon-2")

    wallet = session.get(Wallet, savings)
    wallet.balance_minor = wallet.balance_minor + 1
    session.flush()
    try:
        ledger.assert_wallet_balance(session, wallet)
    except ValidationError as exc:
        assert "diverges" in exc.message
    else:  # pragma: no cover
        raise AssertionError("a tampered balance must be caught")


def test_cycle_reconciliation_detects_a_missing_posting(
    client, bvn_user, session, make_beneficiary
):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    savings = wallet_id_for(client, bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "All to savings",
            "mode": "percentage",
            "activate": True,
            "items": [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
        },
    )
    fund_salary(client, account["account_number"], amount_kobo=1_000_000, reference="recon-3")
    cycle = session.scalar(sa.select(PayCycle))

    # Claiming a different distribution than the ledger recorded must not pass.
    cycle.distributed_minor = 500_000
    session.flush()
    result = execution_service.reconcile(session, cycle)
    assert result["balanced"] is False
    try:
        execution_service.assert_reconciled(session, cycle)
    except ValidationError:
        pass
    else:  # pragma: no cover
        raise AssertionError("mismatched cycle must not reconcile")


def test_unbalanced_transaction_is_refused(session):
    """The ledger itself refuses a transaction that does not sum to zero."""
    from app.models.enums import EntryDirection, LedgerAccountKind, TransactionKind

    left = ledger.get_or_create_system_account(session, "test:left", LedgerAccountKind.SUSPENSE)
    right = ledger.get_or_create_system_account(session, "test:right", LedgerAccountKind.SUSPENSE)
    try:
        ledger.post_transaction(
            session,
            kind=TransactionKind.ADJUSTMENT,
            reference="unbalanced-test",
            postings=[
                ledger.Posting(left.id, EntryDirection.DEBIT, 100),
                ledger.Posting(right.id, EntryDirection.CREDIT, 99),
            ],
        )
    except ValidationError as exc:
        assert "balance" in exc.message
    else:  # pragma: no cover
        raise AssertionError("an unbalanced transaction must be refused")
