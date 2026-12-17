"""Test harness.

The suite runs against a real PostgreSQL server (bundled by the ``pgserver``
wheel), not SQLite, because the schema depends on behaviour SQLite does not have:
``FOR UPDATE SKIP LOCKED``, strict numeric types and JSONB. Providers are the
deterministic fakes, so no network access and no sandbox keys are needed.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import uuid
from collections.abc import Iterator

import pytest


def _start_database() -> str:
    """Use a provided test database (CI) or start a throwaway one (local)."""
    provided = os.environ.get("PAYSPLIT_TEST_DATABASE_URL")
    if provided:
        _start_database.server = None  # type: ignore[attr-defined]
        return provided

    import pgserver

    pgdata = tempfile.mkdtemp(prefix="paysplit-pg-")
    server = pgserver.get_server(pgdata)
    uri = server.get_uri()
    url = re.sub(r":@", "@", uri).replace("postgresql://", "postgresql+psycopg://", 1)
    _start_database.server = server  # type: ignore[attr-defined]
    return url


DATABASE_URL = _start_database()
INTERNAL_JOB_SECRET = "test-internal-job-secret"
# Two reconciliation operators with distinct tokens, so a test can prove the
# identity comes from the credential and not from the request body.
RECONCILIATION_OPERATOR = "lead-engineer"
RECONCILIATION_OPERATOR_TOKEN = "test-reconciliation-token-lead-engineer"
SECOND_OPERATOR = "ceo"
SECOND_OPERATOR_TOKEN = "test-reconciliation-token-ceo"
os.environ.update(
    {
        "APP_ENV": "test",
        "DATABASE_URL": DATABASE_URL,
        "JWT_SECRET": "test-secret-key-that-is-long-enough-for-validation",
        "PROVIDER_MODE": "fake",
        "ACCESS_TOKEN_MINUTES": "15",
        "REFRESH_TOKEN_DAYS": "30",
        "INTERNAL_JOB_SECRET": INTERNAL_JOB_SECRET,
        "RECONCILIATION_OPERATORS": (
            f"{RECONCILIATION_OPERATOR}:{RECONCILIATION_OPERATOR_TOKEN},"
            f"{SECOND_OPERATOR}:{SECOND_OPERATOR_TOKEN}"
        ),
        "RATE_LIMIT_ENABLED": "false",
    }
)

import sqlalchemy as sa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db.base import Base  # noqa: E402
from app.db.session import get_engine, get_session_factory, reset_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.providers.registry import (  # noqa: E402
    get_email_provider,
    get_payment_provider,
    reset_providers,
)


@pytest.fixture(scope="session", autouse=True)
def _schema() -> Iterator[None]:
    reset_engine()
    engine = get_engine()
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)
    server = getattr(_start_database, "server", None)
    if server is not None:
        server.cleanup()


TABLE_ORDER = [
    "audit_log",
    "outbox_messages",
    "webhook_events",
    "jobs",
    "transfers",
    "pay_cycles",
    "split_rule_items",
    "split_rules",
    "beneficiaries",
    "collection_accounts",
    "ledger_entries",
    "ledger_transactions",
    "wallets",
    "kyc_verifications",
    "limits_config",
    "password_reset_tokens",
    "refresh_tokens",
    "ledger_accounts",
    "rate_limit_counters",
    "users",
]


# pgserver logs from an atexit hook after pytest has closed its capture stream.
# That emit failure prints a traceback that reads like a test failure, so emit
# errors are silenced for the harness. This affects the test process only.
logging.raiseExceptions = False
logging.getLogger("pgserver").setLevel(logging.CRITICAL)
logging.getLogger("pgserver.postgres_server").setLevel(logging.CRITICAL)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset_providers()
    engine = get_engine()
    with engine.begin() as connection:
        connection.execute(
            sa.text(f"TRUNCATE {', '.join(TABLE_ORDER)} RESTART IDENTITY CASCADE")
        )
    yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def session() -> Iterator[Session]:
    factory = get_session_factory()
    db = factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def payment_provider():
    return get_payment_provider()


@pytest.fixture
def email_provider():
    return get_email_provider()


VALID_PASSWORD = "CorrectHorse1"


def register(client: TestClient, email: str | None = None, **overrides) -> dict:
    payload = {
        "email": email or f"user-{uuid.uuid4().hex[:8]}@example.com",
        "password": VALID_PASSWORD,
        "full_name": "Ada Obi",
        "phone": "+2348012345678",
    }
    payload.update(overrides)
    response = client.post("/api/v1/auth/register", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def auth_headers(client: TestClient, email: str | None = None) -> dict[str, str]:
    address = email or f"user-{uuid.uuid4().hex[:8]}@example.com"
    register(client, address)
    response = client.post(
        "/api/v1/auth/login", json={"email": address, "password": VALID_PASSWORD}
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def user_headers(client: TestClient) -> dict[str, str]:
    return auth_headers(client)


@pytest.fixture
def other_headers(client: TestClient) -> dict[str, str]:
    return auth_headers(client)


@pytest.fixture
def make_beneficiary(client: TestClient):
    def _make(headers: dict[str, str], **overrides) -> dict:
        payload = {
            "name": "Chidi Okeke",
            "account_number": f"012345{uuid.uuid4().int % 1000:03d}",
            "bank_code": "058",
            "bank_name": "Guaranty Trust Bank",
        }
        payload.update(overrides)
        response = client.post("/api/v1/beneficiaries", json=payload, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    return _make


@pytest.fixture
def savings_wallet_id(client: TestClient, user_headers: dict[str, str]) -> str:
    response = client.get("/api/v1/wallets", headers=user_headers)
    assert response.status_code == 200
    for wallet in response.json():
        if wallet["kind"] == "savings":
            return wallet["id"]
    raise AssertionError("savings wallet missing")


# ---------------------------------------------------------------------------
# Helpers for the payment, webhook and execution flows
# ---------------------------------------------------------------------------

import json  # noqa: E402

from app.providers.fake import FAKE_BVN, FAKE_NIN, fake_signature  # noqa: E402


def signed_paystack_webhook(client: TestClient, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    response = client.post(
        "/api/v1/webhooks/paystack",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Paystack-Signature": fake_signature(body),
        },
    )
    return {"status_code": response.status_code, "json": response.json()}


def signed_dojah_webhook(client: TestClient, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    response = client.post(
        "/api/v1/webhooks/dojah",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Dojah-Signature": fake_signature(body),
        },
    )
    return {"status_code": response.status_code, "json": response.json()}


@pytest.fixture
def collection_account(client: TestClient, user_headers: dict[str, str]) -> dict:
    response = client.post("/api/v1/collection-account", headers=user_headers)
    assert response.status_code == 201, response.text
    return response.json()


def charge_payload(account_number: str, amount_kobo: int, reference: str, **extra) -> dict:
    """A charge.success event shaped the way Paystack sends it (amount in kobo)."""
    data = {
        "id": abs(hash(reference)) % 10**9,
        "reference": reference,
        "amount": amount_kobo,
        "paid_at": "2026-12-15T09:00:00.000Z",
        "status": "success",
        "customer": {"email": "ada@example.com", "customer_code": "CUS_test"},
        "authorization": {"receiver_bank_account_number": account_number},
        "dedicated_account": {"account_number": account_number},
    }
    data.update(extra)
    return {"event": "charge.success", "data": data}


def fund_salary(
    client: TestClient,
    account_number: str,
    amount_kobo: int = 4_000_000,
    reference: str = "salary-ref-1",
) -> dict:
    return signed_paystack_webhook(client, charge_payload(account_number, amount_kobo, reference))


@pytest.fixture
def bvn_user(client: TestClient) -> dict[str, str]:
    """A user verified to the BVN tier (the minimum that may disburse)."""
    headers = auth_headers(client)
    response = client.post(
        "/api/v1/kyc/verifications/bvn", headers=headers, json={"bvn": FAKE_BVN}
    )
    assert response.status_code == 201, response.text
    return headers


@pytest.fixture
def full_user(client: TestClient) -> dict[str, str]:
    """A user verified to the full tier: BVN, NIN and liveness."""
    headers = auth_headers(client)
    assert (
        client.post(
            "/api/v1/kyc/verifications/bvn", headers=headers, json={"bvn": FAKE_BVN}
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/api/v1/kyc/verifications/nin", headers=headers, json={"nin": FAKE_NIN}
        ).status_code
        == 201
    )
    session_response = client.post("/api/v1/kyc/verifications/liveness", headers=headers)
    assert session_response.status_code == 201, session_response.text
    reference = session_response.json()["reference"]
    result = signed_dojah_webhook(
        client,
        {"event": "kyc.liveness", "data": {"reference": reference, "status": "success"}},
    )
    assert result["status_code"] == 200, result
    return headers


def wallet_id_for(client: TestClient, headers: dict[str, str], kind: str = "savings") -> str:
    """The wallet id belonging to *this* user, not whichever fixture ran first."""
    for wallet in client.get("/api/v1/wallets", headers=headers).json():
        if wallet["kind"] == kind:
            return wallet["id"]
    raise AssertionError(f"{kind} wallet missing")
