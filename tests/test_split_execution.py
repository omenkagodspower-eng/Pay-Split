"""Split execution end to end.

These tests move real money in the ledger: a salary arrives, the engine splits it,
transfers are initiated, and the collection account and every wallet are checked
against the arithmetic. Nothing here is a mock of the ledger.
"""

from __future__ import annotations

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus, TransferStatus
from app.models.ledger import Wallet
from app.providers.base import TransferOutcome
from app.services import execution_service, ledger, transfer_service
from tests.conftest import auth_headers, fund_salary, wallet_id_for


def _rule(client, headers, items, name="Split", mode="percentage"):
    response = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={"name": name, "mode": mode, "activate": True, "items": items},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _account(client, headers) -> dict:
    response = client.post("/api/v1/collection-account", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _wallet_balance(client, headers, kind="savings") -> int:
    wallet_id = wallet_id_for(client, headers, kind)
    response = client.get(f"/api/v1/wallets/{wallet_id}/balance", headers=headers)
    return response.json()["balance_minor"]


def test_percentage_split_moves_exact_amounts(client, bvn_user, session, make_beneficiary):
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    _rule(
        client,
        bvn_user,
        [
            {"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "60.00"},
            {"target_type": "wallet", "target_id": savings, "percentage": "40.00"},
        ],
    )

    fund_salary(client, account["account_number"], amount_kobo=4000000, reference="split-1")

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.status is PayCycleStatus.COMPLETED
    assert cycle.gross_in_minor == 4_000_000
    assert cycle.distributed_minor == 4_000_000

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.amount_minor == 2_400_000  # 60% of 4,000,000 kobo
    assert transfer.status is TransferStatus.SUCCESS

    assert _wallet_balance(client, bvn_user) == 1_600_000  # 40%
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"] == 0
    )

    reconciled = client.get(
        f"/api/v1/pay-cycles/{cycle.id}/reconciliation", headers=bvn_user
    ).json()
    assert reconciled["balanced"] is True
    assert reconciled["collection_balance_minor"] == 0
    ledger.assert_book_balanced(session)


def test_fixed_split_leaves_the_remainder_in_the_collection_account(
    client, bvn_user, session, make_beneficiary
):
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [
            {
                "target_type": "beneficiary",
                "target_id": beneficiary["id"],
                "fixed_amount": "10000.00",
            }
        ],
        mode="fixed",
    )

    fund_salary(client, account["account_number"], amount_kobo=4000000, reference="fixed-1")

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.COMPLETED
    assert cycle.distributed_minor == 1_000_000
    # ₦30,000 of the salary is untouched and still sits in the collection account.
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
        == 3_000_000
    )
    reconciled = client.get(
        f"/api/v1/pay-cycles/{cycle.id}/reconciliation", headers=bvn_user
    ).json()
    assert reconciled["balanced"] is True
    ledger.assert_book_balanced(session)


def test_unverified_user_salary_is_not_disbursed(client, session, make_beneficiary):
    """The KYC rule, enforced at the moment money would leave."""
    headers = auth_headers(client)
    account = _account(client, headers)
    beneficiary = make_beneficiary(headers)
    _rule(
        client,
        headers,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="unverified-1")

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.FAILED
    assert "disbursement blocked" in (cycle.failure_reason or "")

    # Nothing moved: no transfer, no wallet credit, funds still in collection.
    assert session.scalar(sa.select(sa.func.count()).select_from(Transfer)) == 0
    assert (
        client.get("/api/v1/collection-account", headers=headers).json()["balance_minor"]
        == 2_000_000
    )
    ledger.assert_book_balanced(session)


def test_internal_savings_move_is_allowed_without_kyc(client, session):
    """Money staying inside the user's own account is not a disbursement."""
    headers = auth_headers(client)
    account = _account(client, headers)
    savings = wallet_id_for(client, headers)
    _rule(
        client,
        headers,
        [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
    )
    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="savings-only")

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.COMPLETED
    assert _wallet_balance(client, headers) == 2_000_000


def test_no_active_rule_means_no_movement(client, bvn_user, session):
    account = _account(client, bvn_user)
    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="no-rule")

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.FAILED
    assert cycle.failure_reason == "no active split rule"
    assert cycle.distributed_minor == 0
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
        == 2_000_000
    )


def test_rounding_never_loses_or_invents_a_kobo(client, bvn_user, session, make_beneficiary):
    account = _account(client, bvn_user)
    first = make_beneficiary(bvn_user, account_number="012345001")
    second = make_beneficiary(bvn_user, account_number="012345002")
    third = make_beneficiary(bvn_user, account_number="012345003")
    _rule(
        client,
        bvn_user,
        [
            {"target_type": "beneficiary", "target_id": first["id"], "percentage": "33.33"},
            {"target_type": "beneficiary", "target_id": second["id"], "percentage": "33.33"},
            {"target_type": "beneficiary", "target_id": third["id"], "percentage": "33.34"},
        ],
    )

    # ₦1,234.57 does not divide by three; the plan must still sum exactly.
    fund_salary(client, account["account_number"], amount_kobo=123457, reference="rounding-1")

    transfers = session.scalars(sa.select(Transfer)).all()
    assert len(transfers) == 3
    assert sum(t.amount_minor for t in transfers) == 123_457
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"] == 0
    )
    ledger.assert_book_balanced(session)


def test_repeat_execution_is_a_no_op(client, bvn_user, session, make_beneficiary):
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    _rule(
        client,
        bvn_user,
        [
            {"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "50.00"},
            {"target_type": "wallet", "target_id": savings, "percentage": "50.00"},
        ],
    )
    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="repeat-1")

    cycle = session.scalar(sa.select(PayCycle))
    balance_before = _wallet_balance(client, bvn_user)

    report = execution_service.execute_cycle(session, cycle.id, fence=execution_service.NO_FENCE)
    assert report.already_processed is True

    session.expire_all()
    assert _wallet_balance(client, bvn_user) == balance_before
    assert session.scalar(sa.select(sa.func.count()).select_from(Transfer)) == 1


def test_partial_failure_keeps_the_failed_half_in_the_collection_account(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    _rule(
        client,
        bvn_user,
        [
            {"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "50.00"},
            {"target_type": "wallet", "target_id": savings, "percentage": "50.00"},
        ],
    )

    # Simulated provider failure. Paystack's sandbox cannot fail a transfer, so
    # this is a fake-provider fault injection, not a real sandbox failure test.
    payment_provider.fail_next = 10
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="partial-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    # The funds were reserved before the provider was called, so the failed attempt
    # is visible as a commitment and its reversal rather than as nothing at all. The
    # money is back, and a retry is scheduled rather than a write-off.
    assert transfer.status is TransferStatus.PENDING
    assert transfer.attempts == 1
    assert transfer.ledger_transaction_id is not None
    assert transfer.reversal_transaction_id is not None
    # The reservation is committed before the provider is called, so the payout and
    # its reversal are two committed facts, not one uncommitted one. Commit the test
    # session before reading through the API, or it sees the reservation without the
    # reversal that returned it.
    session.commit()
    body = client.get("/api/v1/collection-account", headers=bvn_user).json()
    assert body["balance_minor"] == 1_000_000, (
        body,
        transfer.status,
        transfer.attempts,
    )

    # Exhaust the retry budget; every attempt reuses the same reference.
    for _ in range(3):
        transfer_service.dispatch(session, transfer)
        session.flush()
    session.expire_all()

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.FAILED
    assert {call["reference"] for call in payment_provider.initiate_calls} == {
        transfer.provider_reference
    }

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is PayCycleStatus.PARTIAL
    # The wallet half went through; the beneficiary half never left.
    assert _wallet_balance(client, bvn_user) == 1_000_000
    # The reservation is committed before the provider is called, so the payout and
    # its reversal are two committed facts, not one uncommitted one. Commit the test
    # session before reading through the API, or it sees the reservation without the
    # reversal that returned it.
    session.commit()
    body = client.get("/api/v1/collection-account", headers=bvn_user).json()
    assert body["balance_minor"] == 1_000_000, (
        body,
        transfer.status,
        transfer.attempts,
    )
    assert execution_service.reconcile(session, cycle)["balanced"] is True
    ledger.assert_book_balanced(session)


def test_uncertain_outcome_is_committed_then_reversed_when_it_fails(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A timeout must not be retried, and a later failure must return the money."""
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "100.00"}],
    )

    payment_provider.unknown_next = 1  # simulated timeout: outcome unknown
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="unknown-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.PROCESSING
    # The money may have left, so it is committed rather than assumed safe.
    assert transfer.ledger_transaction_id is not None
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"] == 0
    )

    # The next pass verifies; it does not send again.
    calls_before = len(payment_provider.initiate_calls)
    transfer_service.dispatch(session, transfer)
    assert len(payment_provider.initiate_calls) == calls_before
    assert transfer.provider_reference in payment_provider.verify_calls

    # The provider eventually reports failure: the commitment is reversed.
    payment_provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    from tests.conftest import signed_paystack_webhook

    # Release the test session's row locks before a request touches the same rows.
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 4242, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.reversal_transaction_id is not None
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
        == 2_000_000
    )
    ledger.assert_book_balanced(session)


def test_wallet_cached_balance_matches_the_ledger(client, bvn_user, session, make_beneficiary):
    account = _account(client, bvn_user)
    savings = wallet_id_for(client, bvn_user)
    _rule(
        client,
        bvn_user,
        [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
    )
    fund_salary(client, account["account_number"], amount_kobo=1234567, reference="cache-1")

    wallet = session.get(Wallet, savings)
    assert wallet is not None
    assert wallet.balance_minor == 1_234_567
    assert ledger.wallet_balance(session, wallet) == wallet.balance_minor
    ledger.assert_wallet_balance(session, wallet)


def test_every_movement_is_auditable(client, bvn_user, session, make_beneficiary):
    account = _account(client, bvn_user)
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    _rule(
        client,
        bvn_user,
        [
            {"target_type": "beneficiary", "target_id": beneficiary["id"], "percentage": "60.00"},
            {"target_type": "wallet", "target_id": savings, "percentage": "40.00"},
        ],
    )
    fund_salary(client, account["account_number"], amount_kobo=4000000, reference="audit-1")

    from app.models.ledger import LedgerTransaction

    transactions = session.scalars(
        sa.select(LedgerTransaction).order_by(LedgerTransaction.created_at)
    ).all()
    kinds = [t.kind.value for t in transactions]
    assert "salary_inflow" in kinds
    assert "wallet_transfer" in kinds
    assert "split_disbursement" in kinds
    # Every transaction is balanced, individually.
    for transaction in transactions:
        debits = sum(
            e.amount_minor for e in transaction.entries if e.direction.value == "debit"
        )
        credits = sum(
            e.amount_minor for e in transaction.entries if e.direction.value == "credit"
        )
        assert debits == credits
