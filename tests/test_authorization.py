from __future__ import annotations

from tests.conftest import auth_headers


def test_wallet_isolation(client, make_beneficiary):
    owner = auth_headers(client)
    stranger = auth_headers(client)

    wallet_id = client.get("/api/v1/wallets", headers=owner).json()[0]["id"]

    assert client.get(f"/api/v1/wallets/{wallet_id}", headers=stranger).status_code == 404
    assert (
        client.patch(
            f"/api/v1/wallets/{wallet_id}", json={"label": "Stolen"}, headers=stranger
        ).status_code
        == 404
    )

    beneficiary = make_beneficiary(owner)
    assert (
        client.get(
            f"/api/v1/beneficiaries/{beneficiary['id']}", headers=stranger
        ).status_code
        == 404
    )

    rule = client.post(
        "/api/v1/split-rules",
        headers=owner,
        json={
            "name": "Owner rule",
            "mode": "percentage",
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "100.00",
                }
            ],
        },
    )
    assert rule.status_code == 201, rule.text
    assert (
        client.get(f"/api/v1/split-rules/{rule.json()['id']}", headers=stranger).status_code
        == 404
    )


def test_protected_endpoints_require_authentication(client):
    for method, path in (
        ("get", "/api/v1/wallets"),
        ("get", "/api/v1/beneficiaries"),
        ("get", "/api/v1/split-rules"),
        ("get", "/api/v1/auth/me"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 401, path
