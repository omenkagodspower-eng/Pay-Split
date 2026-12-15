"""Shared request dependencies."""

from __future__ import annotations

import uuid

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AuthenticationError, KycRequired, PermissionDenied
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.enums import KycTier, UserStatus
from app.models.user import User
from app.services import rate_limit

_bearer = HTTPBearer(auto_error=False)

TIER_ORDER = {KycTier.NONE: 0, KycTier.BVN: 1, KycTier.FULL: 2}


def client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else None


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    session: Session = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise AuthenticationError("authentication is required")
    payload = decode_access_token(credentials.credentials)
    try:
        user_id = uuid.UUID(str(payload.get("sub")))
    except (TypeError, ValueError) as exc:
        raise AuthenticationError("token subject is invalid") from exc

    user = session.get(User, user_id)
    if user is None:
        raise AuthenticationError("token subject no longer exists")
    if user.status is not UserStatus.ACTIVE:
        raise PermissionDenied("this account is not active")
    return user


def require_kyc(min_tier: KycTier):
    """Dependency factory: refuse a route unless the user's tier is sufficient."""

    def _dependency(user: User = Depends(get_current_user)) -> User:
        if TIER_ORDER[user.kyc_tier] < TIER_ORDER[min_tier]:
            raise KycRequired(
                "identity verification is required for this operation",
                required_tier=min_tier.value,
                current_tier=user.kyc_tier.value,
            )
        return user

    return _dependency


def limit_by_ip(scope: str, *, limit_setting: str):
    """Dependency factory: throttle a route by caller address.

    The limit is read from settings at request time, so a deployment can change it
    without a code change and the test suite can switch it off.
    """

    def _dependency(request: Request) -> None:
        limit = int(getattr(get_settings(), limit_setting))
        rate_limit.enforce(
            key=f"{scope}:ip:{client_ip(request) or 'unknown'}",
            limit=limit,
        )

    return _dependency


def limit_by_user(scope: str, *, limit_setting: str):
    """Dependency factory: throttle a route per authenticated user."""

    def _dependency(user: User = Depends(get_current_user)) -> None:
        limit = int(getattr(get_settings(), limit_setting))
        rate_limit.enforce(key=f"{scope}:user:{user.id}", limit=limit)

    return _dependency
