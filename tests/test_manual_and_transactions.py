"""Manual salary distribution and the transaction history read model."""

from __future__ import annotations

from tests.conftest import wallet_id_for


def _ready(client, headers):
    """A collection account plus an active 100% wallet rule."""
    account = client.post("/api/v1/collection-account", headers=headers).json()
    savings = wallet_id_for(client, headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Manual monthly",
            "mode": "percentage",
            "activate": True,
            "items": [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
        },
    )
    assert rule.status_code == 201, rule.text
    return account


def _run(client, headers, key="run-1", amount=2_000_000):
    return client.post(
        "/api/v1/pay-cycles",
        headers={**headers, "X-Idempotency-Key": key},
        json={"amount_minor": amount},
    )


def test_manual_distribution_succeeds(client, bvn_user):
    _ready(client, bvn_user)
    response = _run(client, bvn_user)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["gross_in_minor"] == 2_000_000
    assert body["unallocated_minor"] == 0


def test_manual_distribution_requires_an_idempotency_key(client, bvn_user):
    _ready(client, bvn_user)
    response = client.post("/api/v1/pay-cycles", headers=bvn_user, json={"amount_minor": 1_000})
    assert response.status_code == 422


def test_manual_distribution_rejects_non_positive_amounts(client, bvn_user):
    _ready(client, bvn_user)
    for amount in (0, -5):
        response = _run(client, bvn_user, key=f"bad-{amount}", amount=amount)
        assert response.status_code == 422, response.text


def test_manual_distribution_requires_authentication(client):
    response = client.post(
        "/api/v1/pay-cycles",
        headers={"X-Idempotency-Key": "anon"},
        json={"amount_minor": 1_000},
    )
    assert response.status_code == 401


def test_manual_distribution_is_idempotent(client, bvn_user):
    _ready(client, bvn_user)
    first = _run(client, bvn_user, key="same-key")
    second = _run(client, bvn_user, key="same-key")
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    listed = client.get("/api/v1/pay-cycles", headers=bvn_user).json()
    assert len(listed) == 1


def test_manual_distribution_requires_a_collection_account(client, bvn_user):
    savings = wallet_id_for(client, bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "No account",
            "mode": "percentage",
            "activate": True,
            "items": [{"target_type": "wallet", "target_id": savings, "percentage": "100.00"}],
        },
    )
    assert _run(client, bvn_user).status_code == 404


def test_transactions_are_paginated(client, bvn_user):
    _ready(client, bvn_user)
    _run(client, bvn_user)
    page = client.get("/api/v1/transactions?limit=1&offset=0", headers=bvn_user)
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(body["items"]) == 1
    assert body["total"] > 1
    assert body["limit"] == 1
    second = client.get("/api/v1/transactions?limit=1&offset=1", headers=bvn_user).json()
    assert second["items"][0]["id"] != body["items"][0]["id"]


def test_transactions_are_scoped_to_the_owner(client, bvn_user, other_headers):
    _ready(client, bvn_user)
    _run(client, bvn_user)
    assert client.get("/api/v1/transactions", headers=bvn_user).json()["total"] > 0
    assert client.get("/api/v1/transactions", headers=other_headers).json()["total"] == 0


def test_receipt_balances_and_is_owner_scoped(client, bvn_user, other_headers):
    _ready(client, bvn_user)
    _run(client, bvn_user)
    entry = client.get("/api/v1/transactions", headers=bvn_user).json()["items"][0]
    receipt = client.get(f"/api/v1/transactions/{entry['id']}/receipt", headers=bvn_user)
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["balanced"] is True
    assert receipt.json()["receipt_reference"].startswith("receipt:")
    assert client.get(
        f"/api/v1/transactions/{entry['id']}/receipt", headers=other_headers
    ).status_code == 404


def test_receipt_missing_entry_is_not_found(client, bvn_user):
    _ready(client, bvn_user)
    response = client.get(
        "/api/v1/transactions/00000000-0000-4000-8000-000000000000/receipt",
        headers=bvn_user,
    )
    assert response.status_code == 404
