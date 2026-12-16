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

from app.core.errors import Conflict
from app.models.cycle import PayCycle, Transfer
from app.models.enums import (
    EntryDirection,
    LedgerAccountKind,
    TransactionKind,
    TransferStatus,
)
from app.models.ledger import LedgerTransaction
from app.models.ops import AuditLog
from app.providers.base import TransferOutcome, TransferResult
from app.services import ledger, limits, scheduler, transfer_service
from tests.conftest import (
    INTERNAL_JOB_SECRET,
    RECONCILIATION_OPERATOR,
    RECONCILIATION_OPERATOR_TOKEN,
    SECOND_OPERATOR_TOKEN,
    fund_salary,
    signed_paystack_webhook,
)

INTERNAL = {"X-Internal-Secret": INTERNAL_JOB_SECRET}
OPERATOR = {"Authorization": f"Bearer {RECONCILIATION_OPERATOR_TOKEN}"}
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
    assert detail["collection_account_balance_basis"] == "unlocked_snapshot"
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
    assert audit_row.detail["collection_account_balance_basis"] == "unlocked_snapshot"


def test_parking_records_the_balance_as_an_unlocked_snapshot(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """The recorded balance is evidence for a person, not a locked reading.

    The read is deliberately unlocked: it is stale the moment it is written, and a
    locked read could not stay true until an operator reviews the case anyway, so
    taking the lock would only lengthen a hold inside the webhook transaction. This
    test fails if the lock is added without changing the label, and fails if the
    label is dropped while the read stays unlocked.
    """
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )

    def _refuse(*_args, **_kwargs):
        raise AssertionError("parking must not take the account lock")

    monkeypatch.setattr(ledger, "lock_account", _refuse)
    parked = transfer_service.park_late_commitment(session, transfer)
    session.flush()

    assert parked.status is TransferStatus.RECONCILIATION_REQUIRED
    assert parked.reconciliation_detail["collection_account_balance_basis"] == (
        "unlocked_snapshot"
    )
    assert parked.reconciliation_detail["collection_account_balance_minor"] == 2_000_000

    # The decision path is the one that takes the lock, and it re-reads the balance
    # before posting, so the snapshot never authorises a debit.
    monkeypatch.undo()
    resolved = transfer_service.resolve_reconciliation(
        session,
        parked,
        decision="restore_commitment",
        operator="ops-reviewer",
        note="checked against the provider transfer record",
    )
    assert resolved.status is TransferStatus.SUCCESS
    assert resolved.reconciliation_detail["resolution"]["operator"] == "ops-reviewer"


def test_the_reconciliation_routes_are_hidden_from_the_schema_and_still_guarded(
    client, bvn_user
):
    """Hiding an internal route from the docs is not the same as unguarding it.

    Both halves are pinned together, so neither can drift without failing here.
    """
    schema = client.get("/openapi.json").json()

    assert "/api/v1/internal/reconciliations" not in schema["paths"]
    assert "/api/v1/internal/reconciliations/{transfer_id}" not in schema["paths"]
    # The scheduler's own routes are a different surface and stay documented.
    assert "/api/v1/internal/jobs/tick" in schema["paths"]

    list_url = "/api/v1/internal/reconciliations"
    assert client.get(list_url).status_code == 401
    assert client.get(list_url, headers=INTERNAL).status_code == 401
    assert client.get(list_url, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get(list_url, headers=OPERATOR).status_code == 200

    decide_url = "/api/v1/internal/reconciliations/00000000-0000-0000-0000-000000000000"
    payload = {"decision": "leave_unresolved", "note": "checked the provider record"}
    assert client.post(decide_url, json=payload).status_code == 401
    assert client.post(decide_url, headers=INTERNAL, json=payload).status_code == 401
    # Authenticated, so the route runs and reports the missing transfer.
    assert client.post(decide_url, headers=OPERATOR, json=payload).status_code == 404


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
        headers=OPERATOR,
        json={
            "decision": "restore_commitment",
            "note": "provider statement confirms the payout left the account",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "success"
    assert body["changed"] is True
    assert body["detail"]["resolution"]["operator"] == RECONCILIATION_OPERATOR
    assert body["detail"]["resolution"]["reversal_transaction_id"] == reversal_id
    # The evidence survives the resolution.
    assert body["detail"]["conflicting_event"] == "success after reversal"
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0

    audit_row = session.scalar(
        sa.select(AuditLog).where(AuditLog.action == "transfer.reversal_conflict")
    )
    assert audit_row is not None
    assert audit_row.detail["operator"] == RECONCILIATION_OPERATOR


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
        "note": "confirmed against the provider statement",
    }

    first = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}", headers=OPERATOR, json=payload
    )
    second = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}", headers=OPERATOR, json=payload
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
        headers=OPERATOR,
        json={
            "decision": "restore_commitment",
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
        headers=OPERATOR,
        json={
            "decision": "leave_unresolved",
            "note": "provider statement not received yet",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "reconciliation_required"
    assert body["detail"]["review"]["decision"] == "left_unresolved"
    assert _count(session, "recommit:") == 0
    assert _balance(client, bvn_user) == 2_000_000


def test_the_decision_endpoint_refuses_an_unauthenticated_caller(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        json={"decision": "restore_commitment", "note": "no credential supplied"},
    )

    assert response.status_code in (401, 403), response.text
    assert _count(session, "recommit:") == 0


def test_the_scheduler_secret_cannot_decide_a_reconciliation(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Running work and declaring that money moved are different authorities."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    # The job secret is valid for the tick, and it still cannot book a payout.
    assert client.post("/api/v1/internal/jobs/tick", headers=INTERNAL).status_code == 200
    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers=INTERNAL,
        json={"decision": "restore_commitment", "note": "cron tried to book it"},
    )

    assert response.status_code in (401, 403), response.text
    assert _count(session, "recommit:") == 0


def test_an_unknown_operator_token_is_refused(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers={"Authorization": "Bearer not-a-configured-token-at-all"},
        json={"decision": "restore_commitment", "note": "guessing"},
    )

    assert response.status_code in (401, 403), response.text
    assert _count(session, "recommit:") == 0


def test_the_operator_identity_comes_from_the_token_not_the_request(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """A second operator's decision is attributed to the second operator."""
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers={
            "Authorization": f"Bearer {SECOND_OPERATOR_TOKEN}",
            "X-Operator": RECONCILIATION_OPERATOR,  # ignored on purpose
        },
        json={
            "decision": "restore_commitment",
            "note": "confirmed against the provider statement",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["detail"]["resolution"]["operator"] == "ceo"
    session.expire_all()
    audit_row = session.scalar(
        sa.select(AuditLog).where(AuditLog.action == "transfer.reversal_conflict")
    )
    assert audit_row is not None
    assert audit_row.detail["operator"] == "ceo"


def test_an_unconfigured_deployment_refuses_reconciliation(
    client, bvn_user, session, make_beneficiary, payment_provider, monkeypatch
):
    """No operators configured is a closed door, not an open one."""
    from app.core.config import get_settings

    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    settings = get_settings()
    monkeypatch.setattr(settings, "reconciliation_operators", None, raising=False)

    response = client.post(
        f"/api/v1/internal/reconciliations/{transfer.id}",
        headers=OPERATOR,
        json={"decision": "restore_commitment", "note": "should be refused"},
    )

    assert response.status_code in (401, 403), response.text
    assert "not configured" in response.json()["message"]
    assert _count(session, "recommit:") == 0


def test_the_open_cases_are_listed_with_their_evidence(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    unauthenticated = client.get("/api/v1/internal/reconciliations")
    assert unauthenticated.status_code in (401, 403), unauthenticated.text

    response = client.get("/api/v1/internal/reconciliations", headers=OPERATOR)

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
            # Target the revision before 0004 explicitly: "-1" now steps off 0005
            # (the dispatch claim) and would never reach the guard under test.
            [sys.executable, "-m", "alembic", "downgrade", "0003_rate_limits"],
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
            # Target the revision before 0004 explicitly: "-1" now steps off 0005
            # (the dispatch claim) and would never reach the guard under test.
            [sys.executable, "-m", "alembic", "downgrade", "0003_rate_limits"],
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


# --------------------------------------------------------------------------
# Concurrency: two decisions must not spend the same money
# --------------------------------------------------------------------------


def _three_way_setup(client, headers, make_beneficiary, provider, session):
    """One collection account, three parked transfers, funds for one of them.

    ₦20,000 arrives and is split ₦6,000 / ₦6,000 / ₦8,000. Every payout fails, so
    every commitment is reversed and the account holds ₦20,000 again. Every late
    success parks its transfer. ₦10,000 then leaves for something else, leaving
    ₦10,000 available: enough for exactly one ₦6,000 commitment, not two.
    """
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiaries = [make_beneficiary(headers) for _ in range(3)]
    amounts = [600_000, 600_000, 800_000]
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Concurrent reconciliation rule",
            "mode": "fixed",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "fixed_amount": f"{amount / 100:.2f}",
                }
                for beneficiary, amount in zip(beneficiaries, amounts, strict=True)
            ],
        },
    )
    assert rule.status_code == 201, rule.text

    provider.unknown_next = 3
    fund_salary(
        client, account["account_number"], amount_kobo=2_000_000, reference="concurrent-1"
    )
    session.expire_all()
    transfers = list(
        session.scalars(sa.select(Transfer).order_by(Transfer.amount_minor)).all()
    )
    assert len(transfers) == 3

    # Every payout fails, so every commitment is reversed.
    for transfer in transfers:
        transfer_service.apply_result(
            session,
            transfer,
            TransferResult(
                outcome=TransferOutcome.FAILED,
                provider_reference=transfer.provider_reference,
            ),
        )
    session.commit()
    session.expire_all()

    # ... and every late success parks its transfer. Each event needs its own id:
    # the same id twice is a duplicate delivery and only the first is handled.
    for index, transfer in enumerate(session.scalars(sa.select(Transfer)).all()):
        assert transfer.reversal_transaction_id is not None
        signed_paystack_webhook(
            client,
            {
                "event": "transfer.success",
                "data": {"id": 3001 + index, "reference": transfer.provider_reference},
            },
        )
    session.expire_all()
    transfers = list(
        session.scalars(sa.select(Transfer).order_by(Transfer.amount_minor)).all()
    )
    assert all(t.status is TransferStatus.RECONCILIATION_REQUIRED for t in transfers)
    assert _balance(client, headers) == 2_000_000

    # ₦10,000 leaves the account for something else.
    cycle = session.get(PayCycle, transfers[0].pay_cycle_id)
    ledger.post_transaction(
        session,
        kind=TransactionKind.SPLIT_DISBURSEMENT,
        reference="unrelated-outflow-concurrent",
        idempotency_key="unrelated-outflow-concurrent",
        description="funds left for another payout",
        postings=[
            ledger.Posting(
                account_id=transfer_service._collection_account_id(session, cycle),
                direction=EntryDirection.DEBIT,
                amount_minor=1_000_000,
            ),
            ledger.Posting(
                account_id=ledger.get_or_create_system_account(
                    session, ledger.SUSPENSE_CODE, LedgerAccountKind.SUSPENSE
                ).id,
                direction=EntryDirection.CREDIT,
                amount_minor=1_000_000,
            ),
        ],
    )
    session.commit()
    assert _balance(client, headers) == 1_000_000

    sixes = [t for t in transfers if t.amount_minor == 600_000]
    assert len(sixes) == 2
    return account, sixes, transfers


def _resolve_in_new_session(transfer_id, *, wait_for=None, signal=None, hold=None):
    """Run one decision in its own session and transaction, as a request would."""
    from app.db.session import get_session_factory

    db = get_session_factory()()
    try:
        if wait_for is not None:
            wait_for.wait(timeout=10)
        transfer = db.get(Transfer, transfer_id)
        result = transfer_service.resolve_reconciliation(
            db,
            transfer,
            decision="restore_commitment",
            operator=RECONCILIATION_OPERATOR,
            note="concurrent decision under test",
        )
        if signal is not None:
            signal.set()
        if hold is not None:
            hold.wait(timeout=10)
        db.commit()
        return str(result.status)
    except BaseException as exc:  # noqa: BLE001 - asserted by the caller
        db.rollback()
        return exc
    finally:
        db.close()


def test_two_decisions_on_one_account_cannot_both_spend_the_same_balance(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """The blocking review item, proved against two real transactions.

    Both transfers belong to the same collection account and both are parked for
    ₦6,000 while ₦10,000 is available. If the balance check and the posting were not
    one protected unit, both would pass their check and the account would go to
    minus ₦2,000. Exactly one may succeed.
    """
    _, (first, second), _ = _three_way_setup(
        client, bvn_user, make_beneficiary, payment_provider, session
    )

    import threading

    barrier = threading.Barrier(2)
    outcomes: list = []

    def decide(transfer_id):
        outcomes.append(_resolve_in_new_session(transfer_id, wait_for=barrier))

    threads = [
        threading.Thread(target=decide, args=(str(first.id),)),
        threading.Thread(target=decide, args=(str(second.id),)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    successes = [o for o in outcomes if o == "success"]
    refusals = [o for o in outcomes if isinstance(o, Conflict)]
    assert len(successes) == 1, outcomes
    assert len(refusals) == 1, outcomes

    session.expire_all()
    assert _balance(client, bvn_user) == 400_000
    assert _count(session, "recommit:") == 1
    assert ledger.assert_book_balanced(session) is None


def test_a_second_decision_waits_for_the_first_and_then_sees_the_new_balance(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Deterministic proof of serialisation, not just of the outcome.

    The first decision holds the account lock across its balance read and its
    posting. The second must block on that lock, and when it is released it must
    read the *new* balance. A check-then-post without the lock would let the second
    through with the balance it saw before the first one committed.
    """
    import threading
    import time

    _, (first, second), _ = _three_way_setup(
        client, bvn_user, make_beneficiary, payment_provider, session
    )

    locked = threading.Event()
    release = threading.Event()
    result: dict = {}

    def holder():
        result["holder"] = _resolve_in_new_session(
            str(first.id), signal=locked, hold=release
        )

    holder_thread = threading.Thread(target=holder)
    holder_thread.start()
    assert locked.wait(timeout=10), "the first decision never acquired the lock"

    started = time.monotonic()
    contender = _resolve_in_new_session(str(second.id))
    waited = time.monotonic() - started

    release.set()
    holder_thread.join(timeout=30)

    assert result["holder"] == "success", result
    assert isinstance(contender, Conflict), contender
    assert "cannot cover" in contender.message
    # It waited for the holder rather than reading around it.
    assert waited >= 0.05, waited

    session.expire_all()
    assert _balance(client, bvn_user) == 400_000
    assert _count(session, "recommit:") == 1


def test_three_decisions_at_once_never_overdraw_the_account(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """All three parked transfers race. One may win; the account never goes below zero."""
    import threading

    _, _, transfers = _three_way_setup(
        client, bvn_user, make_beneficiary, payment_provider, session
    )

    barrier = threading.Barrier(len(transfers))
    outcomes: list = []

    def decide(transfer_id):
        outcomes.append(_resolve_in_new_session(transfer_id, wait_for=barrier))

    threads = [
        threading.Thread(target=decide, args=(str(t.id),)) for t in transfers
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    successes = [o for o in outcomes if o == "success"]
    refusals = [o for o in outcomes if isinstance(o, Conflict)]
    assert len(successes) == 1, outcomes
    assert len(refusals) == 2, outcomes

    session.expire_all()
    winners = [
        t
        for t in session.scalars(sa.select(Transfer)).all()
        if t.status is TransferStatus.SUCCESS
    ]
    # Exactly one payout is booked, and the balance is what is left after it. The
    # ₦8,000 transfer is affordable too, so which one wins is a race; that only one
    # wins, and that the account never goes below zero, is the guarantee.
    assert len(winners) == 1, winners
    balance = _balance(client, bvn_user)
    assert balance == 1_000_000 - winners[0].amount_minor
    assert balance >= 0
    assert _count(session, "recommit:") == 1


def test_the_same_transfer_decided_twice_at_once_posts_one_commitment(
    client, bvn_user, session, make_beneficiary, payment_provider
):
    """Idempotency has to hold when the repeats arrive together, not in sequence."""
    import threading

    account = _setup(client, bvn_user, make_beneficiary)
    transfer = _failed_then_reversed(
        client, session, payment_provider, account["account_number"]
    )
    transfer = _late_success(client, session, transfer)

    barrier = threading.Barrier(2)
    outcomes: list = []

    def decide(transfer_id):
        outcomes.append(_resolve_in_new_session(transfer_id, wait_for=barrier))

    threads = [
        threading.Thread(target=decide, args=(str(transfer.id),)) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert outcomes == ["success", "success"], outcomes
    session.expire_all()
    assert _count(session, "recommit:") == 1
    assert _balance(client, bvn_user) == 0
    assert ledger.assert_book_balanced(session) is None


def test_the_dispatch_downgrade_refuses_while_a_claim_is_live(tmp_path):
    """A rollback must not remove the claim while a provider call may be in flight.

    The older code has no claim to respect, so dropping the columns mid-dispatch
    would let a second worker send the same payout reference.
    """
    url, env, server = _migrated_database(tmp_path, None)
    try:
        engine = sa.create_engine(url)
        with engine.begin() as connection:
            user_id = connection.execute(
                sa.text(
                    "INSERT INTO users (id, email, password_hash, full_name, status, "
                    "kyc_status, kyc_tier, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'live-claim@example.com', 'x', 'Live Claim', "
                    "'active', 'unverified', 'unverified', now(), now()) "
                    "RETURNING id"
                )
            ).scalar_one()
            connection.execute(
                sa.text(
                    "INSERT INTO transfers (id, user_id, amount_minor, provider, "
                    "status, provider_reference, attempts, created_at, "
                    "dispatch_claimed_at, dispatch_claimed_by, dispatch_claim_token) "
                    "VALUES (gen_random_uuid(), :user_id, 2000000, 'paystack', "
                    "'pending', 'pst_live_claim', 1, now(), now(), 'worker-a', "
                    "'token-in-flight')"
                ),
                {"user_id": user_id},
            )

        result = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0004_reconciliation"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
        )

        assert result.returncode != 0
        assert "refusing to downgrade" in (result.stderr + result.stdout)
        assert "still hold a dispatch claim" in (result.stderr + result.stdout)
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
            token = connection.execute(
                sa.text(
                    "SELECT dispatch_claim_token FROM transfers "
                    "WHERE provider_reference = 'pst_live_claim'"
                )
            ).scalar_one()
        assert "dispatch_claim_token" in columns
        assert token == "token-in-flight"
        engine.dispose()
    finally:
        server.cleanup()


def test_an_expired_claim_still_blocks_the_dispatch_downgrade(tmp_path):
    """Expiry does not clear a token, so an abandoned claim must still refuse.

    The lease decides when another worker may take the claim over; it never writes a
    NULL. A row left behind by a dead worker therefore keeps its token, and the guard
    has to treat that as an outstanding claim rather than let a rollback assume time
    has resolved it.
    """
    url, env, server = _migrated_database(tmp_path, None)
    try:
        engine = sa.create_engine(url)
        with engine.begin() as connection:
            user_id = connection.execute(
                sa.text(
                    "INSERT INTO users (id, email, password_hash, full_name, status, "
                    "kyc_status, kyc_tier, created_at, updated_at) VALUES "
                    "(gen_random_uuid(), 'stale-claim@example.com', 'x', 'Stale Claim', "
                    "'active', 'unverified', 'unverified', now(), now()) "
                    "RETURNING id"
                )
            ).scalar_one()
            connection.execute(
                sa.text(
                    "INSERT INTO transfers (id, user_id, amount_minor, provider, "
                    "status, provider_reference, attempts, created_at, "
                    "dispatch_claimed_at, dispatch_claimed_by, dispatch_claim_token) "
                    "VALUES (gen_random_uuid(), :user_id, 2000000, 'paystack', "
                    "'pending', 'pst_stale_claim', 1, now(), "
                    "now() - interval '1 hour', 'worker-dead', 'token-abandoned')"
                ),
                {"user_id": user_id},
            )

        result = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "0004_reconciliation"],
            capture_output=True,
            text=True,
            env=env,
            cwd=REPO_ROOT,
        )

        assert result.returncode != 0, "an expired claim must not permit a downgrade"
        output = result.stderr + result.stdout
        assert "refusing to downgrade" in output
        assert "expired or not" in output
        with engine.connect() as connection:
            token = connection.execute(
                sa.text(
                    "SELECT dispatch_claim_token FROM transfers "
                    "WHERE provider_reference = 'pst_stale_claim'"
                )
            ).scalar_one()
        assert token == "token-abandoned"
        engine.dispose()
    finally:
        server.cleanup()
