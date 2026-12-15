"""Registration, login, token rotation and password reset."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AuthenticationError, Conflict, ValidationError
from app.core.security import (
    create_access_token,
    generate_opaque_token,
    hash_opaque_token,
    hash_password,
    password_needs_rehash,
    verify_password,
)
from app.models.enums import UserStatus
from app.models.ops import OutboxMessage
from app.models.user import PasswordResetToken, RefreshToken, User
from app.services import wallet_service

PASSWORD_MIN_LENGTH = 10
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int


def normalize_email(email: str) -> str:
    value = email.strip().lower()
    if not _EMAIL_RE.match(value) or len(value) > 320:
        raise ValidationError("a valid email address is required")
    return value


def validate_password(password: str) -> None:
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValidationError(
            f"password must be at least {PASSWORD_MIN_LENGTH} characters"
        )
    if len(password) > 200:
        raise ValidationError("password is too long")
    if password.lower() == password or password.upper() == password:
        raise ValidationError("password must mix upper and lower case")
    if not any(char.isdigit() for char in password):
        raise ValidationError("password must contain at least one digit")


def register_user(
    session: Session,
    *,
    email: str,
    password: str,
    full_name: str,
    phone: str | None = None,
) -> User:
    normalized = normalize_email(email)
    validate_password(password)
    name = full_name.strip()
    if len(name) < 2:
        raise ValidationError("full name is required")

    existing = session.scalar(sa.select(User).where(User.email == normalized))
    if existing is not None:
        raise Conflict("an account with this email already exists")

    user = User(
        email=normalized,
        password_hash=hash_password(password),
        full_name=name,
        phone=phone.strip() if phone else None,
    )
    session.add(user)
    session.flush()
    wallet_service.create_default_wallets(session, user)

    from app.services import ledger as ledger_service

    ledger_service.create_account(
        session,
        ledger_service.collection_account_code(user.id),
        ledger_service.LedgerAccountKind.COLLECTION,
        owner_user_id=user.id,
    )
    return user


def authenticate(session: Session, *, email: str, password: str) -> User:
    normalized = email.strip().lower()
    user = session.scalar(sa.select(User).where(User.email == normalized))
    # Always run a verification so a missing account and a wrong password take
    # the same time.
    password_hash = user.password_hash if user else hash_password("placeholder-password-1")
    valid = verify_password(password, password_hash)
    if user is None or not valid:
        raise AuthenticationError("email or password is incorrect")
    if user.status is not UserStatus.ACTIVE:
        raise AuthenticationError("this account is not active")
    if password_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = datetime.now(UTC)
    session.flush()
    return user


def _issue_refresh_token(
    session: Session,
    user: User,
    *,
    user_agent: str | None,
    ip_address: str | None,
    replaces: RefreshToken | None = None,
) -> str:
    settings = get_settings()
    raw = generate_opaque_token()
    token = RefreshToken(
        user_id=user.id,
        token_hash=hash_opaque_token(raw),
        expires_at=datetime.now(UTC) + timedelta(days=settings.refresh_token_days),
        user_agent=(user_agent or "")[:300] or None,
        ip_address=ip_address,
    )
    session.add(token)
    session.flush()
    if replaces is not None:
        replaces.revoked_at = datetime.now(UTC)
        replaces.replaced_by_id = token.id
    return raw


def issue_tokens(
    session: Session,
    user: User,
    *,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> TokenPair:
    settings = get_settings()
    refresh = _issue_refresh_token(
        session, user, user_agent=user_agent, ip_address=ip_address
    )
    return TokenPair(
        access_token=create_access_token(user.id),
        refresh_token=refresh,
        expires_in=settings.access_token_minutes * 60,
    )


def rotate_refresh_token(
    session: Session,
    raw_token: str,
    *,
    user_agent: str | None = None,
    ip_address: str | None = None,
) -> tuple[User, TokenPair]:
    settings = get_settings()
    token_hash = hash_opaque_token(raw_token)
    token = session.scalar(
        sa.select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    )
    if token is None:
        raise AuthenticationError("refresh token is not recognised")

    now = datetime.now(UTC)
    if token.revoked_at is not None:
        # Reuse of a rotated token means it leaked: revoke the whole family.
        session.execute(
            sa.update(RefreshToken)
            .where(RefreshToken.user_id == token.user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        # Commit the family revocation before raising: the request handler will
        # roll back, and a rollback must not undo a security response.
        session.commit()
        raise AuthenticationError("refresh token has already been used")

    if token.expires_at <= now:
        raise AuthenticationError("refresh token has expired")

    user = session.get(User, token.user_id)
    if user is None or user.status is not UserStatus.ACTIVE:
        raise AuthenticationError("this account is not active")

    refresh = _issue_refresh_token(
        session, user, user_agent=user_agent, ip_address=ip_address, replaces=token
    )
    return user, TokenPair(
        access_token=create_access_token(user.id),
        refresh_token=refresh,
        expires_in=settings.access_token_minutes * 60,
    )


def revoke_refresh_token(session: Session, raw_token: str) -> None:
    token = session.scalar(
        sa.select(RefreshToken).where(RefreshToken.token_hash == hash_opaque_token(raw_token))
    )
    if token is not None and token.revoked_at is None:
        token.revoked_at = datetime.now(UTC)
        session.flush()


def revoke_all_sessions(session: Session, user: User) -> int:
    now = datetime.now(UTC)
    result = session.execute(
        sa.update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    return int(result.rowcount or 0)


def request_password_reset(session: Session, email: str) -> None:
    """Always succeeds from the caller's point of view.

    Returning a different result for a known and an unknown address would turn
    this endpoint into an account enumeration oracle.
    """
    settings = get_settings()
    normalized = email.strip().lower()
    user = session.scalar(sa.select(User).where(User.email == normalized))
    if user is None or user.status is not UserStatus.ACTIVE:
        return

    raw = generate_opaque_token()
    session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=hash_opaque_token(raw),
            expires_at=datetime.now(UTC) + timedelta(minutes=settings.password_reset_minutes),
        )
    )
    session.add(
        OutboxMessage(
            channel="email",
            template="password_reset",
            recipient=user.email,
            subject="Reset your PaySplit password",
            context={
                "full_name": user.full_name,
                "token": raw,
                "expires_minutes": settings.password_reset_minutes,
            },
        )
    )
    session.flush()


def confirm_password_reset(session: Session, *, token: str, new_password: str) -> User:
    validate_password(new_password)
    token_hash = hash_opaque_token(token)
    row = session.scalar(
        sa.select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
    )
    now = datetime.now(UTC)
    if row is None or row.used_at is not None:
        raise ValidationError("this reset link is not valid")
    if row.expires_at <= now:
        raise ValidationError("this reset link has expired")

    user = session.get(User, row.user_id)
    if user is None:
        raise ValidationError("this reset link is not valid")

    user.password_hash = hash_password(new_password)
    row.used_at = now
    revoke_all_sessions(session, user)
    session.flush()
    return user


def get_user(session: Session, user_id: uuid.UUID) -> User | None:
    return session.get(User, user_id)
