"""A success that arrives after the funds were already returned.

Two rules decide everything here.

**Nothing is booked automatically.** Paystack reports a merchant-wide balance, not a
balance per dedicated account, so no provider call can prove that *this customer's*
collection account still holds the money: a healthy merchant balance may be somebody
else's. Establishing the position from the merchant total would be guessing with
another customer's funds, so a late success is always parked for a person.

**A person can book it, once, and only if the account can cover it.** That decision
goes through the internal reconciliation endpoint, is refused when the transfer's own
collection account cannot cover the amount, is idempotent, and leaves the evidence in
place instead of deleting it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransferStatus,
)
from app.models.ledger import LedgerTransaction
from app.models.ops import AuditLog
from app.providers.base import TransferOutcome
from app.services import ledger, limits, scheduler, transfer_service
from tests.conftest import INTERNAL_JOB_SECRET, fund_salary, signed_paystack_webhook

INTERNAL = {"X-Internal-Secret": INTERNAL_JOB_SECRET}
REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup(client, headers, make_beneficiary, *, fixed_minor=None):
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    item: dict = {
        "target_type": "beneficiary",
        "target_id": beneficiary["id"],
    }
    if fixed_minor is None:
        item["percentage"] = "100.00"
    else:
        item["fixed_amount"] = f"{fixed_minor / 100:.2f}"
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Late success rule",
            "mode": "percentage" if fixed_minor is None else "fixed",
            "activate": True,
            "items": [item],
        },
    )
    assert rule.status_code == 201, rule.text
    return account


def _balance(client, headers) -> int:
    return client.get("/api/v1/collection-account", headers=headers).json()["balance_minor"]


def _failed_then_reversed(client, session, provider, account_number, *, amount=2_000_000):
    """Fund a salary, let the payout fail, and confirm the funds came back."""
    provider.unknown_next = 1
    fund_salary(client, account_number, amount_kobo=amount, reference="late-rs-1")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    provider.settle(transfer.provider_reference, TransferOutcome.FAILED)
    session.commit()
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 2001, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status in (
        TransferStatus.PENDING,
        TransferStatus.FAILED,
        TransferStatus.REVERSED,
    )
    assert transfer.reversal_transaction_id is not None
    return transfer


def _late_success(client, session, transfer, event_id=2002):
    signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": event_id, "reference": transfer.provider_reference},
        },
    )
    session.expire_all()
    return session.scalar(sa.select(Transfer))


def _count(session, prefix: str) -> int:
    return int(
        session.scalar(
            sa.select(sa.func.count())
            .select_from(LedgerTransaction)
            .where(LedgerTransaction.reference.like(f"{prefix}%"))
        )
        or 0
    )


# --------------------------------------------------------------------------
# Nothing is booked automatically, whatever the funds look like
# --------------------------------------------------------------------------


def test_a_late_success_is_parked_and_never_booked_automatically(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    before = _balance(client, bvn_user)

    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _count(session, "recommit:") == 0
    assert _balance(client, bvn_user) == before
    assert "reconciliation required" in (transfer.last_error or "")


def test_another_customers_money_cannot_trigger_a_restoration(
    client, bvn_user, other_headers, session, make_beneficiary, payment_provider
):
    """The regression this whole path exists for.

    The merchant holds plenty of money, but it is another customer's. A merchant-wide
    balance would report the payouts as funded; that is precisely why it is not used.
    Nothing is booked, and neither account changes.
    """
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )

    other_account = client.post(
        "/api/v1/collection-account", headers=other_headers
    ).json()
    fund_salary(
        client, other_account["account_number"], amount_kobo=9_000_000, reference="other-1"
    )
    assert _balance(client, other_headers) == 9_000_000

    transfer = _late_success(client, session, transfer)

    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _count(session, "recommit:") == 0
    assert _balance(client, bvn_user) == 2_000_000
    assert _balance(client, other_headers) == 9_000_000


def test_a_parked_transfer_records_the_evidence_and_the_conflict(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    reversal_id = str(transfer.reversal_transaction_id)
    commitment_id = str(transfer.ledger_transaction_id)

    transfer = _late_success(client, session, transfer)

    detail = transfer.reconciliation_detail
    assert detail["reason"] == transfer_service.LATE_SUCCESS_REQUIRES_REVIEW
    assert detail["amount_minor"] == 2_000_000
    assert detail["collection_account_balance_minor"] == 2_000_000
    assert detail["provider_reference"] == transfer.provider_reference
    assert detail["commitment_transaction_id"] == commitment_id
    assert detail["reversal_transaction_id"] == reversal_id
    assert detail["conflicting_event"] == "success after reversal"
    assert detail["resolution"] is None
    assert detail["flagged_at"]

    audit_row = session.scalar(
        sa.select(AuditLog).where(AuditLog.action == "transfer.reconciliation_required")
    )
    assert audit_row is not None
    assert audit_row.detail["reversal_transaction_id"] == reversal_id


def test_a_parked_transfer_is_never_sent_again(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)
    calls_before = len(payment_provider.initiate_calls)

    transfer_service.dispatch(session, transfer)
    session.flush()

    assert len(payment_provider.initiate_calls) == calls_before
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED


def test_the_scheduler_never_resolves_a_parked_transfer(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Resolution is a decision, not a background job."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    scheduler.run_tick(session)
    session.commit()
    session.expire_all()

    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _count(session, "recommit:") == 0


def test_the_cycle_reports_reconciliation_rather_than_zero_failures(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    _late_success(client, session, transfer)

    cycle = client.get(
        f"/api/v1/pay-cycles/{transfer.pay_cycle_id}", headers=bvn_user
    ).json()
    assert cycle["status"] == "partial"
    assert "reconciliation" in cycle["failure_reason"]


# --------------------------------------------------------------------------
# The explicit reconciliation decision
# --------------------------------------------------------------------------


def test_a_person_can_book_the_payout_once_the_case_is_reviewed(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)
    reversal_id = str(transfer.reversal_transaction_id)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers=INTERNAL,
        json={
            "decision": "restore_commitment",
            "operator": "lead-engineer",
            "note": "provider statement confirms the payout left the account",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["changed"] is True
    assert body["detail"]["resolution"]["operator"] == "lead-engineer"
    assert body["detail"]["resolution"]["reversal_transaction_id"] == reversal_id
    # The evidence survives the resolution.
    assert body["detail"]["conflicting_event"] == "success after reversal"
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0

    audit_row = session.scalar(
        sa.select(AuditLog).where(AuditLog.action == "transfer.reversal_conflict")
    )
    assert audit_row is not None
    assert audit_row.detail["operator"] == "lead-engineer"


def test_the_same_decision_twice_posts_one_commitment(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)
    payload = {
        "decision": "restore_commitment",
        "operator": "lead-engineer",
        "note": "confirmed against the provider statement",
    }

    first = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}", headers=INTERNAL, json=payload
    )
    second = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}", headers=INTERNAL, json=payload
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["changed"] is True
    assert second.json()["changed"] is False
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0


def test_booking_is_refused_when_the_collection_account_cannot_cover_it(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    # Funds leave the account for something else, so the money is no longer there.
    cycle = session.get(PayCycle, transfer.pay_cycle_id)
    ledger.post_transaction(
        session,
        kind=TransactionKind.SPLIT_DISBURSEMENT,
        reference="unrelated-outflow-1",
        idempotency_key="unrelated-outflow-1",
        description="funds left the account for another payout",
        postings=[
            ledger.Posting(
                account_id=transfer_service._collection_account_id(session, cycle),
                direction=EntryDirection.DEBIT,
                amount_minor=1_900_000,
            ),
            ledger.Posting(
                account_id=ledger.get_or_create_system_account(
                    session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
                ).id,
                direction=EntryDirection.CREDIT,
                amount_minor=1_900_000,
            ),
        ],
    )
    session.commit()

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers=INTERNAL,
        json={
            "decision": "restore_commitment",
            "operator": "lead-engineer",
            "note": "reviewed",
        },
    )

    assert response.status_code == 409, response.text
    assert "cannot cover" in response.json()["message"]
    session.expire_all()
    transfer = session.scalar(sa.select(Transfer))
    assert transfer.status is TransferStatus.RECONCILIATION_REQUIRED
    assert _count(session, "recommit:") == 0


def test_leaving_a_case_unresolved_posts_nothing_and_records_the_review(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers=INTERNAL,
        json={
            "decision": "leave_unresolved",
            "operator": "lead-engineer",
            "note": "provider statement not received yet",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "reconciliation_required"
    assert body["detail"]["review"]["decision"] == "left_unresolved"
    assert _count(session, "recommit:") == 0
    assert _balance(client, bvn_user) == 2_000_000


def test_the_decision_endpoint_requires_the_internal_secret(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        json={
            "decision": "restore_commitment",
            "operator": "someone",
            "note": "no secret supplied",
        },
    )
    assert response.status_code in (401, 403), response.text
    assert _count(session, "recommit:") == 0


def test_the_open_cases_are_listed_with_their_evidence(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.get("/api/v1/internal/reconciliations", headers=INTERNAL)

    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["transfer_id"] == str(transfer.id)
    assert rows[0]["detail"]["reversal_transaction_id"] is not None


def test_a_parked_transfer_counts_against_the_daily_limit(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The money may have left, so the limit must assume it did."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    assert limits.disbursed_today(session, transfer.user_id) == 2_000_000


# --------------------------------------------------------------------------
# The migration refuses to destroy reconciliation evidence
# --------------------------------------------------------------------------


def _migrated_database(tmp_path, monkeypatch) -> tuple[str, dict]:
    import pgserver

    server = pgserver.get_server(str(tmp_path / "pg"))
    url = re.sub(r":@", "@", server.get_uri()).replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    env = dict(**__import__("os").environ)
    env.update({"DATABASE_URL": url, "JWT_SECRET": "x" * 40})
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, result.stderr[-800:]
    return url, env, server


def test_the_downgrade_refuses_while_a_reconciliation_is_open(tmp_path):
    url, env, server = _migrated_database(tmp_path, None)
    try:
        engine = sa.create_engine(url)
        with engine.begin() as connection:
            user_id = connection.execute(
                sa.text(
                    "INSERT INTO users (id, email, password_hash, full_name, status, "
                    "kyc_status, kyc_tier, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'open-case@example.com', 'x', 'Open Case', "
                    "'active', 'unverified', 'unverified', now(), now()) "
                    "RETURNING id"
                )
            ).scalar_one()
            connection.execute(
                sa.text(
                    "INSERT INTO transfers (id, user_id, amount_minor, provider, "
                    "status, provider_reference, attempts, created_at) VALUES "
                    "(gen_random_uuid(), :user_id, 2000000, 'paystack', "
                    "'reconciliation_required', 'pst_open_case', 0, now())"
                ),
                {"user_id": user_id},
            )

        result = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "-1"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
        )

        assert result.returncode != 0
        assert "refusing to downgrade" in (result.stderr + result.stdout)
        with engine.connect() as connection:
            status = connection.execute(
                sa.text("SELECT status FROM transfers WHERE provider_reference = 'pst_open_case'")
            ).scalar_one()
            columns = {
                row[0]
                for row in connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'transfers'"
                    )
                )
            }
        assert status == "reconciliation_required"
        assert "reconciliation_detail" in columns
        engine.dispose()
    finally:
        server.cleanup()


def test_the_downgrade_runs_once_nothing_is_parked(tmp_path):
    url, env, server = _migrated_database(tmp_path, None)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "-1"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
        )
        assert result.returncode == 0, result.stderr[-800:]

        engine = sa.create_engine(url)
        with engine.connect() as connection:
            columns = {
                row[0]
                for row in connection.execute(
                    sa.text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'transfers'"
                    )
                )
            }
            revision = connection.execute(
                sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        engine.dispose()
        assert "reconciliation_detail" not in columns
        assert revision == "0003_rate_limits"
    finally:
        server.cleanup()
