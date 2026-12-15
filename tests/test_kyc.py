"""Identity verification.

The tests that matter most here are the negative ones: a user must not become
verified, and must not become able to disburse, because of anything they can send
in a request body.
"""

from __future__ import annotations

import sqlalchemy as sa

from app.models.kyc import KycVerification
from app.providers.fake import FAKE_BVN, FAKE_NIN
from tests.conftest import auth_headers, signed_dojah_webhook


def test_new_user_is_unverified_and_cannot_disburse(client, user_headers):
    response = client.get("/api/v1/kyc/status", headers=user_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["tier"] == "none"
    assert body["status"] == "unverified"
    assert body["can_disburse"] is False
    assert body["daily_limit_minor"] == 0
    assert body["checks"] == {"bvn": False, "nin": False, "liveness": False}


def test_bvn_verification_moves_the_tier(client, user_headers):
    response = client.post(
        "/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": FAKE_BVN}
    )
    assert response.status_code == 201, response.text
    attempt = response.json()
    assert attempt["status"] == "verified"
    assert attempt["check_type"] == "bvn"
    # Only the last four digits are ever returned.
    assert attempt["bvn_last4"] == FAKE_BVN[-4:]

    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["tier"] == "bvn"
    assert status["can_disburse"] is True
    assert status["daily_limit_minor"] == 50_000_00


def test_wrong_bvn_does_not_verify(client, user_headers):
    response = client.post(
        "/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": "12345678901"}
    )
    assert response.status_code == 201
    assert response.json()["status"] == "failed"

    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["tier"] == "none"
    assert status["can_disburse"] is False


def test_bvn_must_be_eleven_digits(client, user_headers):
    short = client.post(
        "/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": "1234567890"}
    )
    assert short.status_code == 422
    letters = client.post(
        "/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": "abcdefghijk"}
    )
    assert letters.status_code == 422


def test_client_cannot_claim_verification(client, user_headers):
    """Extra fields asserting success must have no effect."""
    response = client.post(
        "/api/v1/kyc/verifications/bvn",
        headers=user_headers,
        json={"bvn": "12345678901", "verified": True, "kyc_tier": "full", "status": "verified"},
    )
    assert response.status_code == 201
    assert response.json()["status"] == "failed"
    assert client.get("/api/v1/kyc/status", headers=user_headers).json()["tier"] == "none"


def test_full_tier_requires_all_three_checks(client, user_headers):
    client.post("/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": FAKE_BVN})
    assert client.get("/api/v1/kyc/status", headers=user_headers).json()["tier"] == "bvn"

    client.post("/api/v1/kyc/verifications/nin", headers=user_headers, json={"nin": FAKE_NIN})
    # BVN and NIN alone are not the full tier.
    assert client.get("/api/v1/kyc/status", headers=user_headers).json()["tier"] == "bvn"

    session = client.post("/api/v1/kyc/verifications/liveness", headers=user_headers)
    assert session.status_code == 201
    reference = session.json()["reference"]

    result = signed_dojah_webhook(
        client,
        {"event": "kyc.liveness", "data": {"reference": reference, "status": "success"}},
    )
    assert result["status_code"] == 200
    assert result["json"]["detail"]["verified"] is True

    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["tier"] == "full"
    assert status["daily_limit_minor"] == 5_000_000_00


def test_unsigned_liveness_callback_is_rejected(client, user_headers):
    session = client.post("/api/v1/kyc/verifications/liveness", headers=user_headers)
    reference = session.json()["reference"]

    body = (
        b'{"event":"kyc.liveness","data":{"reference":"'
        + reference.encode()
        + b'","status":"success"}}'
    )
    response = client.post(
        "/api/v1/webhooks/dojah",
        content=body,
        headers={"Content-Type": "application/json", "X-Dojah-Signature": "deadbeef"},
    )
    assert response.status_code == 401

    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["checks"]["liveness"] is False
    assert status["tier"] == "none"


def test_failed_liveness_does_not_verify(client, user_headers):
    session = client.post("/api/v1/kyc/verifications/liveness", headers=user_headers)
    reference = session.json()["reference"]
    signed_dojah_webhook(
        client,
        {"event": "kyc.liveness", "data": {"reference": reference, "status": "failed"}},
    )
    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["checks"]["liveness"] is False


def test_repeated_liveness_callback_is_idempotent(client, user_headers):
    session = client.post("/api/v1/kyc/verifications/liveness", headers=user_headers)
    reference = session.json()["reference"]
    payload = {"event": "kyc.liveness", "data": {"reference": reference, "status": "success"}}
    first = signed_dojah_webhook(client, payload)
    second = signed_dojah_webhook(client, payload)
    assert first["json"]["duplicate"] is False
    assert second["json"]["duplicate"] is True


def test_attempts_are_recorded_without_storing_identifiers(client, user_headers, session):
    client.post("/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": FAKE_BVN})
    client.post("/api/v1/kyc/verifications/bvn", headers=user_headers, json={"bvn": "12345678901"})

    history = client.get("/api/v1/kyc/verifications", headers=user_headers).json()
    assert len(history) == 2
    assert {item["status"] for item in history} == {"verified", "failed"}

    rows = session.scalars(sa.select(KycVerification)).all()
    for row in rows:
        # The full BVN is nowhere: only a keyed hash and the last four.
        assert row.identifier_hash is not None
        assert len(row.identifier_hash) == 64
        assert row.bvn_last4 in {FAKE_BVN[-4:], "8901"}
        assert FAKE_BVN not in (row.identifier_hash or "")
        assert row.provider_payload is not None
        assert FAKE_BVN not in str(row.provider_payload)


def test_provider_failure_never_grants_access(client, user_headers, monkeypatch):
    from app.services import kyc_service

    class BrokenProvider:
        name = "broken"

        def verify_bvn(self, bvn, *, full_name):
            raise RuntimeError("provider unreachable")

    session_factory = __import__("app.db.session", fromlist=["get_session_factory"])
    db = session_factory.get_session_factory()()
    try:
        user = db.scalar(sa.select(__import__("app.models.user", fromlist=["User"]).User))
        assert user is not None
        try:
            kyc_service.verify_bvn(db, user, FAKE_BVN, provider=BrokenProvider())
        except Exception as exc:
            assert exc.__class__.__name__ == "ProviderError"
        else:  # pragma: no cover
            raise AssertionError("provider failure must not verify the user")
        db.rollback()
    finally:
        db.close()

    status = client.get("/api/v1/kyc/status", headers=user_headers).json()
    assert status["tier"] == "none"


def test_kyc_status_is_per_user(client):
    verified = auth_headers(client)
    client.post("/api/v1/kyc/verifications/bvn", headers=verified, json={"bvn": FAKE_BVN})
    other = auth_headers(client)
    assert client.get("/api/v1/kyc/status", headers=other).json()["tier"] == "none"
    assert client.get("/api/v1/kyc/status", headers=verified).json()["tier"] == "bvn"
