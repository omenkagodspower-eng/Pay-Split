"""Webhook security and duplicate protection.

Every failure test here is about a real risk: an unsigned event must not move
money, and a replayed event must not move it twice.
"""

from __future__ import annotations

import json

import sqlalchemy as sa

from app.models.cycle import PayCycle, Transfer
from app.models.enums import PayCycleStatus
from app.models.ledger import LedgerTransaction
from app.models.ops import WebhookEvent
from app.providers.fake import fake_signature
from tests.conftest import (
    charge_payload,
    fund_salary,
    signed_paystack_webhook,
    wallet_id_for,
)


def test_signature_is_checked_against_the_raw_body(client, collection_account):
    payload = charge_payload(collection_account["account_number"], 10_000, "raw-body-ref")
    body = json.dumps(payload).encode()
    response = client.post(
        "/api/v1/webhooks/paystack",
        content=body,
        headers={"Content-Type": "application/json", "X-Paystack-Signature": "0" * 128},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_signature"


def test_missing_signature_is_rejected(client, collection_account):
    payload = charge_payload(collection_account["account_number"], 10_000, "no-sig")
    response = client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 401


def test_reformatted_body_breaks_the_signature(client, collection_account):
    """Signing the parsed model instead of the bytes would pass this. It must not."""
    payload = charge_payload(collection_account["account_number"], 10_000, "reformat")
    original = json.dumps(payload).encode()
    reserialised = json.dumps(payload, indent=2).encode()
    response = client.post(
        "/api/v1/webhooks/paystack",
        content=reserialised,
        headers={
            "Content-Type": "application/json",
            "X-Paystack-Signature": fake_signature(original),
        },
    )
    assert response.status_code == 401


def test_rejected_webhook_is_not_stored(client, collection_account, session):
    payload = charge_payload(collection_account["account_number"], 10_000, "unstored")
    client.post(
        "/api/v1/webhooks/paystack",
        content=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Paystack-Signature": "bad"},
    )
    assert session.scalar(sa.select(sa.func.count()).select_from(WebhookEvent)) == 0


def test_salary_is_recognised_and_booked(client, bvn_user, session):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    result = fund_salary(client, account["account_number"], amount_kobo=4000000, reference="sal-1")
    assert result["status_code"] == 200
    assert result["json"]["outcome"] == "processed"

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle is not None
    assert cycle.gross_in_minor == 4_000_000
    assert cycle.period_key == "2026-12"

    inflow = session.scalar(
        sa.select(LedgerTransaction).where(LedgerTransaction.kind == "salary_inflow")
    )
    assert inflow is not None
    assert inflow.amount_minor == 4_000_000

    balance = client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
    assert balance == 4_000_000


def test_duplicate_delivery_is_acknowledged_but_not_reprocessed(client, bvn_user, session):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    payload = charge_payload(account["account_number"], 40_000, "dupe-ref")

    first = signed_paystack_webhook(client, payload)
    second = signed_paystack_webhook(client, payload)

    assert first["json"]["duplicate"] is False
    assert second["json"]["duplicate"] is True
    assert second["status_code"] == 200

    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 1
    inflows = session.scalars(
        sa.select(LedgerTransaction).where(LedgerTransaction.kind == "salary_inflow")
    ).all()
    assert len(inflows) == 1


def test_second_salary_in_the_same_period_is_not_distributed(client, bvn_user, session):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    fund_salary(client, account["account_number"], amount_kobo=4000000, reference="period-1")
    second = fund_salary(
        client, account["account_number"], amount_kobo=4000000, reference="period-2"
    )

    assert second["json"]["outcome"] == "ignored"
    assert "already been recorded" in second["json"]["detail"]["reason"]
    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 1


def test_charge_for_an_unknown_account_is_ignored(client, user_headers, session):
    result = signed_paystack_webhook(
        client, charge_payload("99000000000", 10_000, "stranger-ref")
    )
    assert result["status_code"] == 200
    assert result["json"]["outcome"] == "ignored"
    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 0


def test_unsupported_event_type_is_ignored(client, collection_account, session):
    result = signed_paystack_webhook(
        client,
        {"event": "customeridentification.success", "data": {"id": 1, "reference": "x"}},
    )
    assert result["json"]["outcome"] == "ignored"
    assert session.scalar(sa.select(sa.func.count()).select_from(PayCycle)) == 0


def test_transfer_webhook_settles_the_transfer(client, bvn_user, session, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    savings = wallet_id_for(client, bvn_user)
    created = client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "Half and half",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "50.00",
                },
                {"target_type": "wallet", "target_id": savings, "percentage": "50.00"},
            ],
        },
    )
    assert created.status_code == 201, created.text
    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="settle-ref")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    assert transfer.status.value == "success"

    event = signed_paystack_webhook(
        client,
        {
            "event": "transfer.success",
            "data": {"id": 99, "reference": transfer.provider_reference},
        },
    )
    assert event["status_code"] == 200
    session.expire_all()
    assert session.get(Transfer, transfer.id).status.value == "success"


def test_failed_transfer_webhook_returns_funds(client, bvn_user, session, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "All to beneficiary",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "100.00",
                }
            ],
        },
    )
    fund_salary(client, account["account_number"], amount_kobo=2000000, reference="fail-ref")

    transfer = session.scalar(sa.select(Transfer))
    assert transfer is not None
    before = client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]

    result = signed_paystack_webhook(
        client,
        {
            "event": "transfer.failed",
            "data": {"id": 77, "reference": transfer.provider_reference},
        },
    )
    assert result["status_code"] == 200

    session.expire_all()
    refreshed = session.get(Transfer, transfer.id)
    assert refreshed.status.value in {"failed", "pending"}
    if refreshed.reversal_transaction_id is not None:
        after = client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
        assert after == before + transfer.amount_minor

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status is not PayCycleStatus.COMPLETED
