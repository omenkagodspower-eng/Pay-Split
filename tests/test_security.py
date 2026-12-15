"""Security review: throttling, error disclosure, log hygiene, authorization.

The limiter is switched off for the rest of the suite (a suite that logs in fifty
times would otherwise trip its own guard), so these tests turn it back on for the
duration of one test and assert it actually stops something.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.logging import JsonFormatter
from app.main import app
from app.models.ops import RateLimitCounter
from app.services import rate_limit
from tests.conftest import VALID_PASSWORD, auth_headers


@pytest.fixture
def limiter_on(monkeypatch):
    """Enable the limiter for one test, then restore the suite default."""
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    get_settings.cache_clear()


def _register(client, email="ada@example.com") -> dict[str, str]:
    client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": VALID_PASSWORD, "full_name": "Ada Obi"},
    )
    response = client.post(
        "/api/v1/auth/login", json={"email": email, "password": VALID_PASSWORD}
    )
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# --------------------------------------------------------------------------- #
# Rate limiting
# --------------------------------------------------------------------------- #


def test_login_is_throttled_per_account(client, limiter_on, monkeypatch):
    _register(client)
    monkeypatch.setenv("RATE_LIMIT_LOGIN_EMAIL_PER_WINDOW", "3")
    get_settings.cache_clear()

    codes = []
    for _ in range(5):
        codes.append(
            client.post(
                "/api/v1/auth/login",
                json={"email": "ada@example.com", "password": "WrongPassword1"},
            ).status_code
        )

    # The helper's own successful login already spent one of the three, so two
    # rejected attempts remain before the budget is gone.
    assert codes.count(401) == 2
    assert codes[-1] == 429
    blocked = client.post(
        "/api/v1/auth/login",
        json={"email": "ada@example.com", "password": "WrongPassword1"},
    )
    assert blocked.json()["code"] == "rate_limited"
    assert "retry_after_seconds" in blocked.json()["details"]
    assert int(blocked.headers["Retry-After"]) >= 1


def test_the_correct_password_is_also_blocked_once_the_budget_is_spent(
    client, limiter_on, monkeypatch
):
    """Otherwise an attacker learns the password by watching which attempt changes
    the response from 429 back to 200."""
    _register(client)
    monkeypatch.setenv("RATE_LIMIT_LOGIN_EMAIL_PER_WINDOW", "2")
    get_settings.cache_clear()

    for _ in range(3):
        client.post(
            "/api/v1/auth/login",
            json={"email": "ada@example.com", "password": "WrongPassword1"},
        )

    response = client.post(
        "/api/v1/auth/login",
        json={"email": "ada@example.com", "password": VALID_PASSWORD},
    )
    assert response.status_code == 429


def test_registration_is_throttled_per_address(client, limiter_on, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_REGISTER_PER_WINDOW", "2")
    get_settings.cache_clear()

    codes = [
        client.post(
            "/api/v1/auth/register",
            json={
                "email": f"user{index}@example.com",
                "password": VALID_PASSWORD,
                "full_name": "Ada Obi",
            },
        ).status_code
        for index in range(4)
    ]
    assert codes[:2] == [201, 201]
    assert codes[2] == 429


def test_kyc_checks_are_throttled_per_user(client, limiter_on, monkeypatch):
    """Each KYC attempt is a paid provider call, so the budget is per user."""
    headers = auth_headers(client)
    monkeypatch.setenv("RATE_LIMIT_KYC_PER_WINDOW", "2")
    get_settings.cache_clear()

    codes = [
        client.post(
            "/api/v1/kyc/verifications/bvn",
            headers=headers,
            json={"bvn": "12345678901"},
        ).status_code
        for _ in range(4)
    ]
    assert codes[:2] == [201, 201]
    assert codes[2] == 429


def test_counters_survive_a_new_session(client, limiter_on, monkeypatch, session):
    """In the database, not in memory: a restart must not clear the budget."""
    monkeypatch.setenv("RATE_LIMIT_LOGIN_EMAIL_PER_WINDOW", "1")
    get_settings.cache_clear()
    _register(client)
    client.post(
        "/api/v1/auth/login",
        json={"email": "ada@example.com", "password": "WrongPassword1"},
    )
    session.expire_all()
    rows = session.scalars(sa.select(RateLimitCounter)).all()
    assert any("login:email:ada@example.com" in row.key for row in rows)


def test_old_counters_are_purged(session):
    stale = RateLimitCounter(
        key="login:ip:1.2.3.4",
        window_start=datetime.now(UTC) - timedelta(days=3),
        count=99,
    )
    session.add(stale)
    session.flush()

    removed = rate_limit.purge_older_than(session, hours=24)
    assert removed >= 1
    remaining = session.scalars(
        sa.select(RateLimitCounter).where(RateLimitCounter.key == "login:ip:1.2.3.4")
    ).all()
    assert remaining == []


# --------------------------------------------------------------------------- #
# Error disclosure
# --------------------------------------------------------------------------- #


def test_an_unhandled_error_leaks_nothing(client, monkeypatch):
    """A crash must not hand the caller a stack trace, a DSN or a query."""
    from app.api.v1 import pay_cycles

    def explode(*args, **kwargs):
        raise RuntimeError("postgres password=hunter2 host=internal-db")

    # /transfers always calls the service, even with no data, so the failure is
    # reached rather than short-circuited by a 404.
    monkeypatch.setattr(pay_cycles.transfer_service, "list_transfers", explode)

    headers = auth_headers(client)
    strict = TestClient(app, raise_server_exceptions=False)
    response = strict.get("/api/v1/transfers", headers=headers)

    body = response.json()
    assert response.status_code == 500
    assert body["code"] == "internal_error"
    assert body["message"] == "an unexpected error occurred"
    assert "hunter2" not in json.dumps(body)
    assert "internal-db" not in json.dumps(body)
    assert "Traceback" not in json.dumps(body)
    assert body["request_id"]
    assert response.headers["X-Request-Id"] == body["request_id"]


def test_every_response_carries_a_request_id(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["X-Request-Id"]


def test_domain_errors_keep_their_shape(client):
    response = client.get("/api/v1/wallets", headers={"Authorization": "Bearer nonsense"})
    assert response.status_code == 401
    body = response.json()
    assert set(body) <= {"code", "message", "details"}
    assert body["code"] == "authentication_failed"


def test_unknown_route_is_a_clean_404(client):
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404


def test_health_reports_the_database(client):
    body = client.get("/health/ready").json()
    assert body["status"] == "ok"
    assert body["database"] == "reachable"


# --------------------------------------------------------------------------- #
# Log hygiene
# --------------------------------------------------------------------------- #


def _format(record_kwargs: dict) -> dict:
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="paysplit.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=record_kwargs.pop("message", "event"),
        args=(),
        exc_info=None,
    )
    record.extra_fields = record_kwargs
    return json.loads(formatter.format(record))


def test_logs_redact_secrets_by_key_fragment():
    payload = _format(
        {
            "paystack_secret_key": "sk_test_abcdefgh12345",
            "authorization": "Bearer abc.def.ghi",
            "x-paystack-signature": "deadbeef",
            "amount_minor": 4_000_000,
        }
    )
    assert payload["paystack_secret_key"] == "***"
    assert payload["authorization"] == "***"
    assert payload["x-paystack-signature"] == "***"
    # Ordinary operational data is not redacted into uselessness.
    assert payload["amount_minor"] == 4_000_000


def test_logs_redact_identity_and_payment_data():
    payload = _format(
        {
            "bvn": "22222222222",
            "nested": {"nin": "70123456789", "beneficiary_account_number": "0123456789"},
            "phone": "+2348012345678",
        }
    )
    assert payload["bvn"] == "***"
    assert payload["nested"]["nin"] == "***"
    assert payload["nested"]["beneficiary_account_number"] == "***"
    assert payload["phone"] == "***"


def test_logs_scrub_credentials_inside_free_text():
    payload = _format({"message": "provider rejected key sk_live_abc12345678 for ada"})
    assert "sk_live_abc12345678" not in payload["message"]
    assert "***" in payload["message"]


# --------------------------------------------------------------------------- #
# Authorization boundaries
# --------------------------------------------------------------------------- #


def test_one_users_resources_are_invisible_to_another(client):
    owner = auth_headers(client)
    other = auth_headers(client)

    wallet = client.post("/api/v1/wallets", headers=owner, json={"label": "Rent"}).json()
    assert "id" in wallet, wallet
    beneficiary = client.post(
        "/api/v1/beneficiaries",
        headers=owner,
        json={
            "name": "Chidi Okeke",
            "account_number": "0123456789",
            "bank_code": "058",
            "bank_name": "GTBank",
        },
    ).json()

    # 404, not 403: a 403 would confirm the resource exists.
    assert client.get(f"/api/v1/wallets/{wallet['id']}", headers=other).status_code == 404
    assert client.patch(
        f"/api/v1/wallets/{wallet['id']}", headers=other, json={"label": "Mine"}
    ).status_code == 404
    assert (
        client.get(f"/api/v1/beneficiaries/{beneficiary['id']}", headers=other).status_code
        == 404
    )
    assert client.get("/api/v1/wallets", headers=other).json() != []


def test_an_unverified_user_cannot_be_paid_out(client, session, make_beneficiary):
    """The KYC boundary is enforced in the engine, not only in a route guard."""
    headers = auth_headers(client)
    account = client.post("/api/v1/collection-account", headers=headers).json()
    beneficiary = make_beneficiary(headers)
    client.post(
        "/api/v1/split-rules",
        headers=headers,
        json={
            "name": "All out",
            "mode": "percentage",
            "activate": True,
            "items": [
                {
                    "target_type": "beneficiary",
                    "target_id": beneficiary["id"],
                    "percentage": "100.00",
                }
            ],
        },
    )
    from tests.conftest import fund_salary

    fund_salary(client, account["account_number"], amount_kobo=1_000_000, reference="sec-1")

    from app.models.cycle import PayCycle

    cycle = session.scalar(sa.select(PayCycle))
    assert cycle.status.value == "failed"
    assert "disbursement blocked" in cycle.failure_reason


def test_internal_jobs_are_not_reachable_without_the_secret(client):
    assert client.post("/api/v1/internal/jobs/tick").status_code == 403
    assert client.get("/api/v1/internal/jobs/status").status_code == 403
