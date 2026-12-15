from __future__ import annotations

import sqlalchemy as sa

from app.models.ops import OutboxMessage
from app.services import auth_service
from tests.conftest import VALID_PASSWORD, register


def test_register_creates_user_with_wallets(client):
    body = register(client, "ada@example.com")
    assert body["email"] == "ada@example.com"
    assert body["kyc_tier"] == "none"
    assert body["kyc_status"] == "unverified"

    login = client.post(
        "/api/v1/auth/login", json={"email": "ada@example.com", "password": VALID_PASSWORD}
    )
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    wallets = client.get("/api/v1/wallets", headers=headers).json()
    assert {wallet["kind"] for wallet in wallets} == {"main", "savings"}


def test_register_rejects_duplicate_email(client):
    register(client, "dupe@example.com")
    response = client.post(
        "/api/v1/auth/register",
        json={
            "email": "dupe@example.com",
            "password": VALID_PASSWORD,
            "full_name": "Someone Else",
        },
    )
    assert response.status_code == 409
    assert response.json()["code"] == "conflict"


def test_register_rejects_weak_password(client):
    response = client.post(
        "/api/v1/auth/register",
        json={"email": "weak@example.com", "password": "short", "full_name": "Ada Obi"},
    )
    assert response.status_code == 422


def test_login_rejects_wrong_password_and_unknown_email(client):
    register(client, "known@example.com")
    wrong = client.post(
        "/api/v1/auth/login",
        json={"email": "known@example.com", "password": "WrongPassword1"},
    )
    unknown = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": VALID_PASSWORD},
    )
    assert wrong.status_code == 401
    assert unknown.status_code == 401
    assert wrong.json()["message"] == unknown.json()["message"]


def test_me_requires_a_valid_token(client):
    assert client.get("/api/v1/auth/me").status_code == 401
    bad = client.get(
        "/api/v1/auth/me", headers={"Authorization": "Bearer not-a-real-token"}
    )
    assert bad.status_code == 401


def test_refresh_rotates_and_detects_reuse(client):
    register(client, "rotate@example.com")
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "rotate@example.com", "password": VALID_PASSWORD},
    ).json()

    rotated = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
    )
    assert rotated.status_code == 200
    assert rotated.json()["refresh_token"] != login["refresh_token"]

    # Replaying the consumed token is treated as theft and kills the family.
    replay = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
    )
    assert replay.status_code == 401

    after = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": rotated.json()["refresh_token"]}
    )
    assert after.status_code == 401


def test_logout_revokes_refresh_token(client):
    register(client, "logout@example.com")
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "logout@example.com", "password": VALID_PASSWORD},
    ).json()
    assert client.post(
        "/api/v1/auth/logout", json={"refresh_token": login["refresh_token"]}
    ).status_code == 200
    assert client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
    ).status_code == 401


def test_password_reset_flow(client, session):
    register(client, "reset@example.com")

    unknown = client.post(
        "/api/v1/auth/password-reset/request", json={"email": "nobody@example.com"}
    )
    assert unknown.status_code == 200

    request = client.post(
        "/api/v1/auth/password-reset/request", json={"email": "reset@example.com"}
    )
    assert request.status_code == 200

    message = session.scalar(
        sa.select(OutboxMessage).where(OutboxMessage.template == "password_reset")
    )
    assert message is not None
    token = message.context["token"]

    confirmed = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "BrandNewPass9"},
    )
    assert confirmed.status_code == 200

    assert client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": VALID_PASSWORD},
    ).status_code == 401
    assert client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "BrandNewPass9"},
    ).status_code == 200

    reused = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": token, "new_password": "AnotherPass9"},
    )
    assert reused.status_code == 422


def test_password_reset_revokes_existing_sessions(client, session):
    register(client, "revoke@example.com")
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "revoke@example.com", "password": VALID_PASSWORD},
    ).json()

    client.post("/api/v1/auth/password-reset/request", json={"email": "revoke@example.com"})
    message = session.scalar(
        sa.select(OutboxMessage).where(OutboxMessage.template == "password_reset")
    )
    client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": message.context["token"], "new_password": "AnotherPass9"},
    )
    assert client.post(
        "/api/v1/auth/refresh", json={"refresh_token": login["refresh_token"]}
    ).status_code == 401


def test_password_hashing_is_argon2(client, session):
    from app.models.user import User

    register(client, "hash@example.com")
    user = session.scalar(sa.select(User).where(User.email == "hash@example.com"))
    assert user is not None
    assert user.password_hash.startswith("$argon2id$")
    assert VALID_PASSWORD not in user.password_hash


def test_validate_password_rules():
    from app.core.errors import ValidationError

    for bad in ("short1A", "alllowercase1", "ALLUPPERCASE1", "NoDigitsHereAtAll"):
        try:
            auth_service.validate_password(bad)
        except ValidationError:
            continue
        raise AssertionError(f"password {bad!r} should have been rejected")
