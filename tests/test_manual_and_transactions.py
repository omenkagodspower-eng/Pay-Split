"""Manual distribution over verified cycles, plus transaction history and receipts.

The security property under test: the manual route can only distribute money that
an inbound payment already recorded. It accepts no amount and posts no credit.
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa

from app.models.collection import CollectionAccount
from app.models.cycle import PayCycle
from app.models.enums import PayCycleStatus
from app.models.ledger import LedgerTransaction
from app.services import collection_service
from tests.conftest import wallet_id_for


def _rule(client, headers):
    savings = wallet_id_for(client, headers)
    response = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Manual monthly",
            "mode": "percentage",
            "activate": True,
            "items": [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
        },
    )
    assert response.status_code == 201, response.text


def _inbound(session, client, headers, amount=2_000_000):
    """A cycle funded by a recorded inbound payment, still pending."""
    client.post("/api/v1/collection-account", headers=headers)
    _rule(client, headers)
    account = session.scalar(sa.select(CollectionAccount))
    assert account is not None
    result = collection_service.record_inflow(
        session,
        account=account,
        amount_minor=amount,
        provider_reference="inbound-ref-1",
        paid_at=datetime.now(UTC),
    )
    session.commit()
    return account, result.cycle


def _execute(client, headers, cycle_id):
    return client.post(f"/api/v1/pay-cycles/{cycle_id}/execute", headers=headers)


def test_manual_execution_distributes_a_verified_cycle(client, session, bvn_user):
    _, cycle = _inbound(session, client, bvn_user)
    response = _execute(client, bvn_user, cycle.id)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["gross_in_minor"] == 2_000_000
    assert body["unallocated_minor"] == 0


def test_manual_route_cannot_create_money(client, session, bvn_user):
    """The old amount-accepting path must be gone and must post nothing."""
    client.post("/api/v1/collection-account", headers=bvn_user)
    _rule(client, bvn_user)
    session.expire_all()
    transactions_before = session.scalar(
        sa.select(sa.func.count()).select_from(LedgerTransaction)
    )
    cycles_before = session.scalar(sa.select(sa.func.count()).select_from(PayCycle))

    response = client.post(
        "/api/v1/pay-cycles",
        headers={**bvn_user, "X-Idempotency-Key": "create-money"},
        json={"amount_minor": 999_999_999},
    )
    assert response.status_code in (404, 405)

    session.expire_all()
    transactions_after = session.scalar(
        sa.select(sa.func.count()).select_from(LedgerTransaction)
    )
    cycles_after = session.scalar(sa.select(sa.func.count()).select_from(PayCycle))
    assert transactions_after == transactions_before
    assert cycles_after == cycles_before


def test_manual_execution_rejects_an_unverified_cycle(client, session, bvn_user):
    """A cycle with no posted salary inflow must never be distributed."""
    client.post("/api/v1/collection-account", headers=bvn_user)
    _rule(client, bvn_user)
    account = session.scalar(sa.select(CollectionAccount))
    fabricated = PayCycle(
        user_id=account.user_id,
        period_key="2026-12",
        status=PayCycleStatus.PENDING,
        collection_account_id=account.id,
        gross_in_minor=500_000,
    )
    session.add(fabricated)
    session.commit()

    response = _execute(client, bvn_user, fabricated.id)
    assert response.status_code == 409, response.text
    session.expire_all()
    assert session.get(PayCycle, fabricated.id).status == PayCycleStatus.PENDING


def test_manual_execution_rejects_another_users_cycle(client, session, bvn_user, other_headers):
    _, cycle = _inbound(session, client, bvn_user)
    assert _execute(client, other_headers, cycle.id).status_code == 404
    session.expire_all()
    assert session.get(PayCycle, cycle.id).status == PayCycleStatus.PENDING
    assert _execute(client, bvn_user, cycle.id).status_code == 200


def test_manual_execution_rejects_an_already_executed_cycle(client, session, bvn_user):
    _, cycle = _inbound(session, client, bvn_user)
    assert _execute(client, bvn_user, cycle.id).status_code == 200
    session.expire_all()
    assert _execute(client, bvn_user, cycle.id).status_code == 409


def test_manual_execution_requires_authentication(client, session, bvn_user):
    _, cycle = _inbound(session, client, bvn_user)
    assert client.post(f"/api/v1/pay-cycles/{cycle.id}/execute").status_code == 401


def test_manual_execution_rejects_an_unknown_cycle(client, bvn_user):
    response = _execute(client, bvn_user, "00000000-0000-4000-8000-000000000000")
    assert response.status_code == 404


def test_transactions_are_paginated(client, session, bvn_user):
    _, cycle = _inbound(session, client, bvn_user)
    assert _execute(client, bvn_user, cycle.id).status_code == 200
    page = client.get("/api/v1/transactions?limit=1&offset=0", headers=bvn_user)
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(body["items"]) == 1
    assert body["total"] > 1
    second = client.get("/api/v1/transactions?limit=1&offset=1", headers=bvn_user).json()
    assert second["items"][0]["id"] != body["items"][0]["id"]


def test_transactions_are_scoped_to_the_owner(client, session, bvn_user, other_headers):
    _, cycle = _inbound(session, client, bvn_user)
    assert _execute(client, bvn_user, cycle.id).status_code == 200
    assert client.get("/api/v1/transactions", headers=bvn_user).json()["total"] > 0
    assert client.get("/api/v1/transactions", headers=other_headers).json()["total"] == 0


def test_receipt_balances_and_is_owner_scoped(client, session, bvn_user, other_headers):
    _, cycle = _inbound(session, client, bvn_user)
    assert _execute(client, bvn_user, cycle.id).status_code == 200
    entry = client.get("/api/v1/transactions", headers=bvn_user).json()["items"][0]
    receipt = client.get(f"/api/v1/transactions/{entry['id']}/receipt", headers=bvn_user)
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["balanced"] is True
    assert receipt.json()["receipt_reference"].startswith("receipt:")
    assert client.get(
        f"/api/v1/transactions/{entry['id']}/receipt", headers=other_headers
    ).status_code == 404


def test_receipt_missing_entry_is_not_found(client, bvn_user):
    response = client.get(
        "/api/v1/transactions/00000000-0000-4000-8000-000000000000/receipt",
        headers=bvn_user,
    )
    assert response.status_code == 404
