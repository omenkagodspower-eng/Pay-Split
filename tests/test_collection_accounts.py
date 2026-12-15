"""Dedicated collection accounts."""

from __future__ import annotations

import sqlalchemy as sa

from app.models.collection import CollectionAccount
from tests.conftest import auth_headers


def test_creating_an_account_returns_a_usable_number(client, user_headers):
    response = client.post("/api/v1/collection-account", headers=user_headers)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["account_number"].startswith("99")
    assert body["bank_name"] == "Test Bank"
    assert body["currency"] == "NGN"
    assert body["balance_minor"] == 0


def test_creation_is_idempotent(client, user_headers, session, payment_provider):
    first = client.post("/api/v1/collection-account", headers=user_headers).json()
    second = client.post("/api/v1/collection-account", headers=user_headers).json()
    assert first["id"] == second["id"]
    assert first["account_number"] == second["account_number"]
    # The provider was asked exactly once: a retry must not open a second account.
    assert len(payment_provider.collection_calls) == 1

    rows = session.scalars(sa.select(CollectionAccount)).all()
    assert len(rows) == 1


def test_account_is_backed_by_a_ledger_account(client, user_headers, session):
    client.post("/api/v1/collection-account", headers=user_headers)
    account = session.scalar(sa.select(CollectionAccount))
    assert account is not None
    assert account.ledger_account_id is not None


def test_missing_account_is_a_404(client, user_headers):
    response = client.get("/api/v1/collection-account", headers=user_headers)
    assert response.status_code == 404


def test_accounts_are_per_user(client):
    first = auth_headers(client)
    second = auth_headers(client)
    a = client.post("/api/v1/collection-account", headers=first).json()
    b = client.post("/api/v1/collection-account", headers=second).json()
    assert a["account_number"] != b["account_number"]
    assert client.get("/api/v1/collection-account", headers=first).json()["id"] == a["id"]


def test_collection_account_requires_authentication(client):
    assert client.post("/api/v1/collection-account").status_code == 401
