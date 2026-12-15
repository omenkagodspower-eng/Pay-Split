from __future__ import annotations


def percentage_rule(name: str, *targets) -> dict:
    return {
        "name": name,
        "mode": "percentage",
        "items": [
            {"target_type": target_type, "target_id": target_id, "percentage": pct}
            for target_type, target_id, pct in targets
        ],
    }


def test_create_fixed_rule_and_activate(client, user_headers, make_beneficiary):
    beneficiary = make_beneficiary(user_headers)
    response = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json={
            "name": "Rent and family",
            "mode": "fixed",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "fixed_amount": "150000.00",
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["mode"] == "fixed"
    assert body["is_active"] is True
    assert body["items"][0]["fixed_amount_minor"] == 15_000_000


def test_percentage_rule_requires_one_hundred_percent(
    client, user_headers, make_beneficiary, savings_wallet_id
):
    beneficiary = make_beneficiary(user_headers)
    response = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule(
            "Short",
            ("beneficiary", beneficiary["id"], "40.00"),
            ("wallet", savings_wallet_id, "50.00"),
        ),
    )
    assert response.status_code == 422
    assert "100" in response.json()["message"]


def test_duplicate_destination_in_rule_is_rejected(
    client, user_headers, make_beneficiary
):
    beneficiary = make_beneficiary(user_headers)
    response = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule(
            "Twice",
            ("beneficiary", beneficiary["id"], "50.00"),
            ("beneficiary", beneficiary["id"], "50.00"),
        ),
    )
    assert response.status_code == 422


def test_rule_cannot_target_another_users_beneficiary(
    client, user_headers, other_headers, make_beneficiary
):
    foreign = make_beneficiary(other_headers)
    response = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule("Foreign", ("beneficiary", foreign["id"], "100.00")),
    )
    assert response.status_code == 422


def test_only_one_rule_can_be_active(
    client, user_headers, make_beneficiary, savings_wallet_id
):
    beneficiary = make_beneficiary(user_headers)
    first = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json={**percentage_rule("First", ("wallet", savings_wallet_id, "100.00")),
              "activate": True},
    )
    assert first.status_code == 201, first.text

    second = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule("Second", ("beneficiary", beneficiary["id"], "100.00")),
    )
    assert second.status_code == 201

    conflict = client.post(
        f"/api/v1/split-rules/{second.json()['id']}/activate", headers=user_headers
    )
    assert conflict.status_code == 409

    client.post(f"/api/v1/split-rules/{first.json()['id']}/deactivate", headers=user_headers)
    activated = client.post(
        f"/api/v1/split-rules/{second.json()['id']}/activate", headers=user_headers
    )
    assert activated.status_code == 200
    assert activated.json()["is_active"] is True


def test_update_rule_replaces_items(client, user_headers, make_beneficiary, savings_wallet_id):
    beneficiary = make_beneficiary(user_headers)
    created = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule("Update me", ("wallet", savings_wallet_id, "100.00")),
    ).json()

    updated = client.patch(
        f"/api/v1/split-rules/{created['id']}",
        headers=user_headers,
        json={
            "items": percentage_rule(
                "Update me",
                ("beneficiary", beneficiary["id"], "60.00"),
                ("wallet", savings_wallet_id, "40.00"),
            )["items"]
        },
    )
    assert updated.status_code == 200, updated.text
    body = updated.json()
    assert len(body["items"]) == 2
    assert body["version"] == 2


def test_preview_reconciles_to_the_gross(client, user_headers, make_beneficiary, savings_wallet_id):
    beneficiary = make_beneficiary(user_headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json=percentage_rule(
            "Preview",
            ("beneficiary", beneficiary["id"], "33.33"),
            ("wallet", savings_wallet_id, "66.67"),
        ),
    ).json()

    preview = client.post(
        f"/api/v1/split-rules/{rule['id']}/preview",
        headers=user_headers,
        json={"gross_amount": "123456.78"},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["gross_minor"] == 12_345_678
    assert body["allocated_minor"] + body["unallocated_minor"] == body["gross_minor"]
    assert sum(a["amount_minor"] for a in body["allocations"]) == body["allocated_minor"]


def test_active_rule_cannot_be_deleted(client, user_headers, savings_wallet_id):
    rule = client.post(
        "/api/v1/split-rules",
        headers=user_headers,
        json={**percentage_rule("Active", ("wallet", savings_wallet_id, "100.00")),
              "activate": True},
    ).json()
    assert (
        client.delete(f"/api/v1/split-rules/{rule['id']}", headers=user_headers).status_code
        == 409
    )

    client.post(f"/api/v1/split-rules/{rule['id']}/deactivate", headers=user_headers)
    assert (
        client.delete(f"/api/v1/split-rules/{rule['id']}", headers=user_headers).status_code
        == 200
    )


def test_available_targets_lists_owned_objects(client, user_headers, make_beneficiary):
    make_beneficiary(user_headers)
    response = client.get("/api/v1/split-rules/targets/available", headers=user_headers)
    assert response.status_code == 200
    body = response.json()
    assert len(body["beneficiaries"]) == 1
    assert len(body["wallets"]) == 2
