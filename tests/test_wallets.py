from __future__ import annotations

from app.services import ledger


def test_default_wallets_exist(client, user_headers):
    response = client.get("/api/v1/wallets", headers=user_headers)
    assert response.status_code == 200
    wallets = response.json()
    assert len(wallets) == 2
    assert {wallet["kind"] for wallet in wallets} == {"main", "savings"}
    assert all(wallet["balance_minor"] == 0 for wallet in wallets)
    assert all(wallet["currency"] == "NGN" for wallet in wallets)


def test_create_savings_wallet(client, user_headers):
    response = client.post(
        "/api/v1/wallets", headers=user_headers, json={"label": "Rent", "kind": "savings"}
    )
    assert response.status_code == 201
    assert response.json()["label"] == "Rent"


def test_second_main_wallet_is_rejected(client, user_headers):
    response = client.post(
        "/api/v1/wallets", headers=user_headers, json={"label": "Another", "kind": "main"}
    )
    assert response.status_code == 409


def test_wallet_detail_and_balance(client, user_headers):
    wallet_id = client.get("/api/v1/wallets", headers=user_headers).json()[0]["id"]
    detail = client.get(f"/api/v1/wallets/{wallet_id}", headers=user_headers)
    assert detail.status_code == 200
    assert detail.json()["ledger_balance_minor"] == 0

    balance = client.get(f"/api/v1/wallets/{wallet_id}/balance", headers=user_headers)
    assert balance.status_code == 200
    assert balance.json()["balance_minor"] == 0


def test_rename_wallet(client, user_headers):
    wallet_id = client.get("/api/v1/wallets", headers=user_headers).json()[0]["id"]
    renamed = client.patch(
        f"/api/v1/wallets/{wallet_id}", headers=user_headers, json={"label": "Everyday"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["label"] == "Everyday"


def test_unknown_wallet_is_404(client, user_headers):
    assert (
        client.get(
            "/api/v1/wallets/00000000-0000-0000-0000-000000000000", headers=user_headers
        ).status_code
        == 404
    )


def test_balance_comes_from_the_ledger(client, user_headers, session):
    """A credit posted to the wallet's ledger account shows up in the API."""

    from app.models.enums import EntryDirection
    from app.models.ledger import Wallet

    wallets = client.get("/api/v1/wallets", headers=user_headers).json()
    main = next(wallet for wallet in wallets if wallet["kind"] == "main")

    wallet = session.get(Wallet, main["id"])
    suspense = ledger.get_or_create_system_account(
        session, ledger.SUSPENSE_CODE, ledger.LedgerAccountKind.SUSPENSE
    )
    ledger.post_transaction(
        session,
        kind=ledger.TransactionKind.ADJUSTMENT,
        reference="test-credit-1",
        postings=[
            ledger.Posting(suspense.id, EntryDirection.DEBIT, 5_000_00),
            ledger.Posting(wallet.ledger_account_id, EntryDirection.CREDIT, 5_000_00),
        ],
    )
    ledger.sync_wallet_balance(session, wallet)
    session.commit()

    balance = client.get(f"/api/v1/wallets/{main['id']}/balance", headers=user_headers)
    assert balance.json()["balance_minor"] == 5_000_00
