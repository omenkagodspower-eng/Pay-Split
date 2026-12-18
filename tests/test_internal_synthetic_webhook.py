"""The staging-only synthetic webhook endpoint is narrow and unreachable elsewhere."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import internal_test
from app.core.config import get_settings
from app.main import create_app
from app.providers import registry

SECRET = "test-internal-secret"
TEST_KEY = "sk_test_" + "a" * 32
PATH = "/api/v1/internal/test/synthetic-charge-success"


def _build(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return create_app()


@pytest.fixture
def staging_client(monkeypatch):
    app = _build(
        monkeypatch,
        APP_ENV="staging",
        INTERNAL_JOB_SECRET=SECRET,
        PROVIDER_MODE="fake",
        PAYMENT_PROVIDER_MODE="live",
        PAYSTACK_SANDBOX_ONLY="true",
        PAYSTACK_SECRET_KEY=TEST_KEY,
        JWT_SECRET="test-jwt-secret-0123456789abcdef0123456789",
    )
    yield TestClient(app)
    get_settings.cache_clear()


@pytest.fixture
def production_client(monkeypatch):
    app = _build(
        monkeypatch,
        APP_ENV="production",
        INTERNAL_JOB_SECRET=SECRET,
        PROVIDER_MODE="fake",
        JWT_SECRET="test-jwt-secret-0123456789abcdef0123456789",
        DATABASE_URL="postgresql+psycopg://u:p@localhost:5432/db",
        MIGRATION_DATABASE_URL="postgresql+psycopg://u:p@localhost:5432/db",
    )
    yield TestClient(app)
    get_settings.cache_clear()


def test_route_does_not_exist_in_production(production_client):
    response = production_client.post(PATH, headers={"X-Internal-Secret": SECRET})
    assert response.status_code == 404


def test_missing_internal_secret_is_rejected(staging_client):
    assert staging_client.post(PATH).status_code == 403


def test_wrong_internal_secret_is_rejected(staging_client):
    assert staging_client.post(PATH, headers={"X-Internal-Secret": "nope"}).status_code == 403


def test_arbitrary_payload_cannot_be_supplied(monkeypatch, staging_client):
    captured: dict = {}

    class StubResponse:
        status_code = 200

        def json(self):
            return {"status": "ok", "processed": True}

    async def fake_post(self, url, content=None, headers=None, **kwargs):
        captured["content"] = content
        captured["url"] = url
        return StubResponse()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)

    attacker = {
        "event": "charge.success",
        "data": {
            "id": 424242,
            "reference": "attacker-controlled",
            "amount": 999999999,
            "dedicated_account": {"account_number": "0000000000"},
        },
    }
    response = staging_client.post(PATH, headers={"X-Internal-Secret": SECRET}, json=attacker)

    assert response.status_code == 200
    assert captured["url"] == internal_test.webhook_path()
    assert captured["content"] == internal_test.STAGE1_BODY
    assert b"attacker-controlled" not in captured["content"]
    assert b"424242" not in captured["content"]
    assert b"0000000000" not in captured["content"]
    assert response.json()["status_code"] == 200


def test_signature_is_accepted_by_the_real_verifier(staging_client):
    provider = registry.get_payment_provider()
    signature = internal_test.sign_stage1_body()
    assert provider.verify_webhook(internal_test.STAGE1_BODY, signature) is True
    assert provider.verify_webhook(internal_test.STAGE1_BODY, "0" * 128) is False


def test_route_is_excluded_from_openapi(staging_client):
    spec = staging_client.get("/openapi.json").json()
    assert not any("synthetic-charge-success" in path for path in spec.get("paths", {}))


def test_response_never_contains_the_secret_or_signature(staging_client, monkeypatch):
    class StubResponse:
        status_code = 200

        def json(self):
            return {"status": "ok"}

    async def fake_post(self, url, content=None, headers=None, **kwargs):
        return StubResponse()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)

    signature = internal_test.sign_stage1_body()
    body = staging_client.post(PATH, headers={"X-Internal-Secret": SECRET}).text
    assert TEST_KEY not in body
    assert signature not in body


def test_webhook_path_resolves_to_a_mounted_post_route(staging_client):
    expected = internal_test.webhook_path()
    assert expected == "/api/v1/webhooks/paystack"
    mounted = [
        route
        for route in staging_client.app.routes
        if getattr(route, "path", None) == expected
        and "POST" in getattr(route, "methods", set())
    ]
    assert mounted, f"no POST route is mounted at {expected}"


def test_webhook_path_follows_the_configured_api_prefix(monkeypatch):
    monkeypatch.setenv("API_V1_PREFIX", "/api/v2")
    get_settings.cache_clear()
    try:
        assert internal_test.webhook_path() == "/api/v2/webhooks/paystack"
    finally:
        get_settings.cache_clear()
