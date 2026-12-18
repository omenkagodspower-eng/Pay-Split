"""Application configuration.

Every secret is supplied by the environment. The application refuses to start
without the values it cannot safely invent, so a misconfigured deployment fails
at boot instead of at the first payment.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.db.urls import to_psycopg3


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    app_env: Literal["development", "test", "staging", "production"] = "development"
    # Staging must prove which Neon endpoint it is pointed at before Alembic runs.
    # Both are declared rather than inferred: a hostname says which endpoint it is,
    # never which environment the operator intended it to be.
    db_target_host: str | None = None
    production_db_host: str | None = None
    app_name: str = "PaySplit API"
    api_v1_prefix: str = "/api/v1"

    database_url: str = Field(..., description="SQLAlchemy URL for PostgreSQL")
    migration_database_url: str | None = Field(
        default=None,
        description=(
            "SQLAlchemy URL for Alembic: the direct, non-pooler endpoint. "
            "Required in production, where a pooled URL cannot hold the lock."
        ),
    )
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_echo: bool = False

    # The readiness probe's bounds. Both are small on purpose: the probe runs inside a
    # health check, so a slow database must not hold the answer open. Two seconds is
    # libpq's own minimum for connect_timeout, and it is sized for a single-host Neon
    # pooled URL. A multi-host string is refused rather than multiplied by this value.
    health_connect_timeout_s: int = Field(default=2, ge=2)
    health_probe_timeout_ms: int = Field(default=1500, ge=100, le=5000)

    jwt_secret: str = Field(..., min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 15
    refresh_token_days: int = 30
    password_reset_minutes: int = 30

    provider_mode: Literal["fake", "live"] = "fake"

    # Per-provider overrides. Unset means "inherit PROVIDER_MODE", which is what keeps
    # every existing deployment behaving exactly as it did before these existed.
    payment_provider_mode: Literal["fake", "live"] | None = None
    kyc_provider_mode: Literal["fake", "live"] | None = None
    email_provider_mode: Literal["fake", "live"] | None = None
    # A real customer email is an external side effect. Sandbox testing must not be
    # able to cause one by flipping the payment mode.
    email_allow_real_send: bool = False

    # Transfers are the only path that moves money out of the platform. A staging run
    # may need the real Paystack adapter for collection (webhook signatures, account
    # lookups) while never sending an outbound transfer. Unset inherits the payment
    # mode, so an existing deployment behaves exactly as it did before this existed.
    paystack_transfer_mode: Literal["fake", "live", "mock"] | None = None

    paystack_secret_key: str | None = None
    paystack_webhook_secret: str | None = None
    paystack_base_url: str = "https://api.paystack.co"
    paystack_sandbox_only: bool = False
    """When true, refuse a live Paystack key: sandbox testing only.

    Paystack serves test and live from one hostname, so the key prefix is the only
    thing that decides whether money moves. Off by default: an existing deployment
    that has never set it behaves exactly as before.
    """

    dojah_app_id: str | None = None
    dojah_secret_key: str | None = None
    dojah_base_url: str = "https://sandbox.dojah.io"

    resend_api_key: str | None = None
    email_from: str = "PaySplit <no-reply@paysplit.example>"

    internal_job_secret: str | None = None

    # Who may make a reconciliation decision. A comma-separated list of
    # `name:token` pairs, so the identity comes from the credential the caller
    # holds rather than from a name they typed. Separate from
    # INTERNAL_JOB_SECRET on purpose: the cron tick may run work, but it may not
    # decide that money moved.
    reconciliation_operators: str | None = None

    # Payout retry policy. A transfer is retried only after its outcome has been
    # verified, and always under the same provider reference.
    transfer_max_attempts: int = 3
    transfer_retry_backoff_seconds: int = 60
    # How long one worker's claim to call the provider for a transfer lasts. A worker
    # that dies mid-send leaves the claim behind; once it expires the transfer is
    # dispatchable again. It must be longer than a provider call, not shorter.
    transfer_dispatch_lease_seconds: int = 120
    # A late success is parked until its funds position can be verified. Checking
    # again is free and cannot pay anyone, so it retries far longer than a send
    # does, backing off to an hourly ceiling before a human takes over.
    reconciliation_max_attempts: int = 24
    reconciliation_max_backoff_seconds: int = 3600
    # A cycle claimed by a worker that never reported back is recovered after this.
    job_stale_seconds: int = 300

    # How long a webhook delivery owns an event before another delivery may take it
    # over. Long enough to outlast a slow provider call, short enough that a worker
    # that died mid-flight does not strand the event.
    webhook_claim_lease_seconds: int = Field(default=300, ge=30, le=3600)
    # Salary inflows larger than this are held for manual review instead of split.
    max_split_amount_minor: int = 50_000_000_00

    # Rate limiting. Disabled in the test environment so a suite that logs in
    # repeatedly does not trip over its own guard; the limiter is tested directly.
    rate_limit_enabled: bool = True
    rate_limit_login_per_window: int = 10
    rate_limit_login_email_per_window: int = 5
    rate_limit_register_per_window: int = 10
    rate_limit_password_reset_per_window: int = 5
    rate_limit_kyc_per_window: int = 20
    rate_limit_window_seconds: int = 900

    log_level: str = "INFO"

    cors_origins: list[str] = Field(default_factory=list)

    @field_validator("database_url", "migration_database_url", mode="before")
    @classmethod
    def _use_the_psycopg3_dialect(cls, value: object) -> object:
        """Route every PostgreSQL URL to Psycopg 3, the driver this project installs.

        A bare ``postgresql://`` URL is read by SQLAlchemy as psycopg2, which is not
        a dependency here. Neon issues exactly that scheme, so an un-normalised URL
        from the dashboard crashed the boot. Normalising here means the application
        engine, the readiness probe, the migration engine and the identity check all
        inherit the same dialect without each one remembering to ask.
        """
        if isinstance(value, str):
            return to_psycopg3(value)
        return value

    @field_validator("database_url")
    @classmethod
    def _no_connect_timeout_in_the_url(cls, value: str) -> str:
        """Refuse a URL that carries its own connect_timeout.

        psycopg merges the URL's conninfo with the keyword arguments the probe passes,
        so a duplicate would make it impossible to say which bound is in force. The
        probe's two seconds has to be the only one.
        """
        lowered = value.lower()
        if "connect_timeout" in lowered:
            raise ValueError(
                "DATABASE_URL must not set connect_timeout; the readiness probe sets it"
            )
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def is_staging(self) -> bool:
        return self.app_env == "staging"

    @property
    def reconciliation_operator_tokens(self) -> dict[str, str]:
        """Parse RECONCILIATION_OPERATORS into {operator name: token}.

        A malformed entry is dropped rather than guessed at, so a typo locks the
        endpoint instead of quietly widening it.
        """
        tokens: dict[str, str] = {}
        for entry in (self.reconciliation_operators or "").split(","):
            name, _, token = entry.partition(":")
            name, token = name.strip(), token.strip()
            if len(name) >= 2 and len(token) >= 24:
                tokens[name] = token
        return tokens

    @field_validator(
        "payment_provider_mode", "kyc_provider_mode", "email_provider_mode", mode="before"
    )
    @classmethod
    def _blank_override_means_inherit(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def effective_payment_mode(self) -> str:
        return self.payment_provider_mode or self.provider_mode

    @property
    def effective_kyc_mode(self) -> str:
        return self.kyc_provider_mode or self.provider_mode

    @property
    def effective_email_mode(self) -> str:
        return self.email_provider_mode or self.provider_mode

    @property
    def effective_transfer_mode(self) -> str:
        """The adapter mode for outbound transfers only.

        ``mock`` and ``fake`` both select the fake adapter, so no outbound request can
        be made even while collection runs against the real Paystack API.
        """
        if self.paystack_transfer_mode in ("mock", "fake"):
            return "fake"
        return self.effective_payment_mode

    def require_sandbox_providers(self) -> None:
        """Refuse any configuration that could reach a live external system while
        the operator believes they are testing."""
        self.require_sandbox_paystack()
        if not self.paystack_sandbox_only:
            return
        if self.effective_kyc_mode == "live":
            host = (urlsplit(self.dojah_base_url).hostname or "").lower()
            if host != "sandbox.dojah.io":
                raise RuntimeError(
                    "PAYSTACK_SANDBOX_ONLY=true requires DOJAH_BASE_URL to be "
                    "https://sandbox.dojah.io while KYC runs live"
                )
        if self.effective_email_mode == "live" and not self.email_allow_real_send:
            raise RuntimeError(
                "PAYSTACK_SANDBOX_ONLY=true refuses live email unless "
                "EMAIL_ALLOW_REAL_SEND=true"
            )

    def require_sandbox_paystack(self) -> None:
        """Fail closed when sandbox-only is set and the key is not a test key.

        Runs before the real Paystack adapter is constructed. Nothing here ever puts
        the key itself into a message, so the error is safe to log.
        """
        if not self.paystack_sandbox_only:
            return
        # The payment override decides which adapter is built, so the guard must
        # follow it: PROVIDER_MODE=fake with PAYMENT_PROVIDER_MODE=live still selects
        # the real Paystack adapter and still needs the key checked.
        if self.effective_payment_mode != "live":
            return
        key = self.paystack_secret_key or ""
        if not key:
            raise RuntimeError(
                "PAYSTACK_SANDBOX_ONLY=true requires PAYSTACK_SECRET_KEY to hold a "
                "test key beginning with sk_test_"
            )
        if key.startswith("sk_live_"):
            raise RuntimeError(
                "PAYSTACK_SANDBOX_ONLY=true refuses a live Paystack key; a live key "
                "moves real money. Use a key beginning with sk_test_."
            )
        if not key.startswith("sk_test_"):
            raise RuntimeError(
                "PAYSTACK_SANDBOX_ONLY=true requires a Paystack key beginning with "
                "sk_test_; the supplied key has an unrecognised format"
            )

    def require_live_providers(self) -> None:
        """Fail fast when live mode is requested without the keys it needs."""
        if self.provider_mode != "live":
            return
        missing = [
            name
            for name, value in (
                ("PAYSTACK_SECRET_KEY", self.paystack_secret_key),
                ("PAYSTACK_WEBHOOK_SECRET", self.paystack_webhook_secret),
                ("DOJAH_APP_ID", self.dojah_app_id),
                ("DOJAH_SECRET_KEY", self.dojah_secret_key),
                ("RESEND_API_KEY", self.resend_api_key),
            )
            if not value
        ]
        if missing:
            raise RuntimeError(
                "PROVIDER_MODE=live requires: " + ", ".join(missing)
            )
        if not self.internal_job_secret:
            raise RuntimeError("PROVIDER_MODE=live requires INTERNAL_JOB_SECRET")
        if not self.reconciliation_operator_tokens:
            raise RuntimeError(
                "PROVIDER_MODE=live requires RECONCILIATION_OPERATORS "
                "(at least one name:token pair)"
            )


    @field_validator("migration_database_url")
    @classmethod
    def _migration_url_is_direct(cls, value: str | None) -> str | None:
        """Refuse a migration URL that points at a transaction pooler.

        Session-level advisory locks belong to a connection. A pooler in transaction
        mode may hand the next statement a different connection, so the lock would be
        neither held nor released where the migration believes it is, and the
        serialisation it exists to provide would be imaginary.
        """
        if value is None:
            return None
        if "connect_timeout" in value.lower():
            raise ValueError(
                "MIGRATION_DATABASE_URL must not set connect_timeout; the migration "
                "lock bounds its own wait"
            )
        host = (urlsplit(value).hostname or "").lower()
        if "-pooler" in host:
            raise ValueError(
                "MIGRATION_DATABASE_URL must use the direct endpoint, not the "
                f"transaction pooler ({host}); a session-level advisory lock cannot "
                "be held through a pooler"
            )
        return value

    @model_validator(mode="after")
    def _production_requires_a_migration_url(self) -> Settings:
        """Production must migrate on a direct connection, so the URL is required.

        Falling back to the application URL in production would put the migration
        lock on the pooler and quietly remove the protection, so the failure is
        raised at startup instead.
        """
        if self.is_production and not self.migration_database_url:
            raise ValueError(
                "MIGRATION_DATABASE_URL is required when APP_ENV=production: "
                "migrations must run on the direct endpoint, not the pooler"
            )
        return self

    @property
    def migration_url(self) -> str:
        """The URL Alembic uses: always the direct endpoint, never a pooler.

        Outside production the application URL is an acceptable fallback, because a
        local database has nothing pooled in front of it. A pooled fallback is refused
        in every environment: the session-level advisory lock would be taken on one
        server connection and released on another, so two concurrent runs would each
        believe they were the only one migrating.
        """
        if self.migration_database_url:
            return self.migration_database_url
        host = (urlsplit(self.database_url).hostname or "").lower()
        if "-pooler" in host:
            raise RuntimeError(
                "MIGRATION_DATABASE_URL is required when DATABASE_URL uses a "
                f"transaction pooler ({host}): a session-level advisory lock cannot be "
                "held through a pooler. Point MIGRATION_DATABASE_URL at the direct "
                "host for the same database."
            )
        return self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
