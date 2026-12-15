"""The read side of the API: history, detail and reconciliation.

These are the endpoints a client and the demonstration actually call, so they get
their own tests rather than being exercised only as a side effect of execution.
"""

from __future__ import annotations

from tests.conftest import auth_headers, fund_salary, wallet_id_for


def _cycle_with_split(client, headers, make_beneficiary, amount_kobo=2_000_000):
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    savings = wallet_id_for(client, headers)
    rule = client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "Monthly",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "60.00",
                },
                {"target_type": "wallet", "target_id": savings, "percentage": "40.00"},
            ],
        },
    )
    assert rule.status_code == 201, rule.text
    fund_salary(client, account["account_number"], amount_kobo=amount_kobo, reference="api-1")
    return account


def test_cycle_history_shows_the_split(client, bvn_user, make_beneficiary):
    _cycle_with_split(client, bvn_user, make_beneficiary)

    cycles = client.get("/api/v1/pay-cycles", headers=bvn_user).json()
    assert len(cycles) == 1
    cycle = cycles[0]
    assert cycle["period_key"] == "2026-12"
    assert cycle["status"] == "completed"
    assert cycle["gross_in_minor"] == 2_000_000
    assert cycle["distributed_minor"] == 2_000_000
    assert cycle["unallocated_minor"] == 0
    assert len(cycle["transfers"]) == 1
    transfer = cycle["transfers"][0]
    assert transfer["amount_minor"] == 1_200_000
    assert transfer["status"] == "success"
    assert transfer["provider_reference"].startswith("pst_")
    assert transfer["attempts"] == 1


def test_a_single_cycle_can_be_fetched(client, bvn_user, make_beneficiary):
    _cycle_with_split(client, bvn_user, make_beneficiary)
    cycle_id = client.get("/api/v1/pay-cycles", headers=bvn_user).json()[0]["id"]

    response = client.get(f"/api/v1/pay-cycles/{cycle_id}", headers=bvn_user)
    assert response.status_code == 200
    assert response.json()["id"] == cycle_id


def test_another_users_cycle_is_not_found(client, bvn_user, make_beneficiary):
    _cycle_with_split(client, bvn_user, make_beneficiary)
    cycle_id = client.get("/api/v1/pay-cycles", headers=bvn_user).json()[0]["id"]

    stranger = auth_headers(client)
    assert client.get(f"/api/v1/pay-cycles/{cycle_id}", headers=stranger).status_code == 404
    assert (
        client.get(
            f"/api/v1/pay-cycles/{cycle_id}/reconciliation", headers=stranger
        ).status_code
        == 404
    )


def test_reconciliation_endpoint_proves_the_numbers(client, bvn_user, make_beneficiary):
    _cycle_with_split(client, bvn_user, make_beneficiary)
    cycle_id = client.get("/api/v1/pay-cycles", headers=bvn_user).json()[0]["id"]

    body = client.get(
        f"/api/v1/pay-cycles/{cycle_id}/reconciliation", headers=bvn_user
    ).json()
    assert body["balanced"] is True
    assert body["gross_minor"] == 2_000_000
    assert body["distributed_minor"] == 2_000_000
    assert body["collection_balance_minor"] == 0
    assert body["expected_collection_balance_minor"] == 0


def test_transfer_history_lists_payouts(client, bvn_user, make_beneficiary):
    _cycle_with_split(client, bvn_user, make_beneficiary)
    transfers = client.get("/api/v1/transfers", headers=bvn_user).json()
    assert len(transfers) == 1
    assert transfers[0]["status"] == "success"


def test_a_fixed_rule_reports_what_it_left_behind(client, bvn_user, make_beneficiary):
    account = client.post("/api/v1/collection-account", headers=bvn_user).json()
    beneficiary = make_beneficiary(bvn_user)
    client.post(
        "/api/v1/split-rules",
        headers=bvn_user,
        json={
            "name": "Fixed rent",
            "mode": "fixed",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "fixed_amount": "5000.00",
                }
            ],
        },
    )
    fund_salary(client, account["account_number"], amount_kobo=2_000_000, reference="api-2")

    cycle = client.get("/api/v1/pay-cycles", headers=bvn_user).json()[0]
    assert cycle["distributed_minor"] == 500_000
    assert cycle["unallocated_minor"] == 1_500_000
    assert (
        client.get("/api/v1/collection-account", headers=bvn_user).json()["balance_minor"]
        == 1_500_000
    )
