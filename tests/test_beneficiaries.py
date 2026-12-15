from __future__ import annotations


def test_create_beneficiary_resolves_account_name(client, user_headers, make_beneficiary):
    beneficiary = make_beneficiary(user_headers, account_number="0123456789")
    assert beneficiary["status"] == "active"
    assert beneficiary["resolved_account_name"] == "TEST ACCOUNT 6789"
    assert beneficiary["is_active"] is True


def test_unresolvable_account_is_rejected(client, user_headers):
    response = client.post(
        "/api/v1/beneficiaries",
        headers=user_headers,
        json={
            "name": "Bad Account",
            "account_number": "012340000",
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
        },
    )
    assert response.status_code == 502
    assert response.json()["code"] == "provider_error"


def test_invalid_account_number_is_rejected(client, user_headers):
    response = client.post(
        "/api/v1/beneficiaries",
        headers=user_headers,
        json={
            "name": "Short",
            "account_number": "123",
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
        },
    )
    assert response.status_code == 422


def test_duplicate_beneficiary_is_rejected(client, user_headers, make_beneficiary):
    make_beneficiary(user_headers, account_number="0111111111")
    duplicate = client.post(
        "/api/v1/beneficiaries",
        headers=user_headers,
        json={
            "name": "Same Again",
            "account_number": "0111111111",
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
        },
    )
    assert duplicate.status_code == 409


def test_list_update_and_deactivate(client, user_headers, make_beneficiary):
    created = make_beneficiary(user_headers)
    assert len(client.get("/api/v1/beneficiaries", headers=user_headers).json()) == 1

    renamed = client.patch(
        f"/api/v1/beneficiaries/{created['id']}",
        headers=user_headers,
        json={"name": "Chidi O."},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Chidi O."

    removed = client.delete(
        f"/api/v1/beneficiaries/{created['id']}", headers=user_headers
    )
    assert removed.status_code == 200

    remaining = client.get(
        "/api/v1/beneficiaries", headers=user_headers, params={"active_only": True}
    ).json()
    assert remaining == []


def test_beneficiary_in_use_cannot_be_deleted(client, user_headers, make_beneficiary):
    beneficiary = make_beneficiary(user_headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json={
            "name": "Uses beneficiary",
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

    blocked = client.delete(
        f"/api/v1/beneficiaries/{beneficiary['id']}", headers=user_headers
    )
    assert blocked.status_code == 409
