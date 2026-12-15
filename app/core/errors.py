"""Domain errors and their HTTP representation."""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    status_code = 400
    code = "domain_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class ValidationError(DomainError):
    status_code = 422
    code = "validation_error"


class AuthenticationError(DomainError):
    status_code = 401
    code = "authentication_failed"


class PermissionDenied(DomainError):
    status_code = 403
    code = "permission_denied"


class NotFound(DomainError):
    status_code = 404
    code = "not_found"


class Conflict(DomainError):
    status_code = 409
    code = "conflict"


class RateLimited(DomainError):
    status_code = 429
    code = "rate_limited"

    @property
    def headers(self) -> dict[str, str] | None:
        retry_after = self.details.get("retry_after_seconds")
        return {"Retry-After": str(retry_after)} if retry_after else None


class ProviderError(DomainError):
    status_code = 502
    code = "provider_error"


class KycRequired(DomainError):
    status_code = 403
    code = "kyc_required"


class LimitExceeded(DomainError):
    status_code = 422
    code = "limit_exceeded"


class InsufficientFunds(DomainError):
    status_code = 422
    code = "insufficient_funds"
