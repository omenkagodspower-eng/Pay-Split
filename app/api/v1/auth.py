from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.orm import Session

from app.api.deps import client_ip, get_current_user, limit_by_ip
from app.core.config import get_settings
from app.db.session import get_db
from app.models.user import User
from app.schemas.auth import (
    LoginRequest,
    LogoutRequest,
    PasswordResetConfirm,
    PasswordResetRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserOut,
)
from app.schemas.common import MessageResponse
from app.services import audit, auth_service, rate_limit

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(limit_by_ip("register", limit_setting="rate_limit_register_per_window"))],
)
def register(payload: RegisterRequest, session: Session = Depends(get_db)) -> User:
    user = auth_service.register_user(
        session,
        email=payload.email,
        password=payload.password,
        full_name=payload.full_name,
        phone=payload.phone,
    )
    audit.record_audit(
        session, action="user.register", entity_type="user", actor_user_id=user.id,
        entity_id=user.id,
    )
    return user


@router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(limit_by_ip("login", limit_setting="rate_limit_login_per_window"))],
)
def login(
    payload: LoginRequest, request: Request, session: Session = Depends(get_db)
) -> TokenResponse:
    # Throttled per account as well as per address: a distributed attempt on one
    # account should not succeed by spreading itself across many addresses.
    rate_limit.enforce(
        key=f"login:email:{payload.email.strip().lower()}",
        limit=get_settings().rate_limit_login_email_per_window,
    )
    user = auth_service.authenticate(
        session, email=payload.email, password=payload.password
    )
    tokens = auth_service.issue_tokens(
        session,
        user,
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )
    audit.record_audit(
        session,
        action="user.login",
        entity_type="user",
        actor_user_id=user.id,
        entity_id=user.id,
        ip_address=client_ip(request),
    )
    return tokens


@router.post("/refresh", response_model=TokenResponse)
def refresh(
    payload: RefreshRequest, request: Request, session: Session = Depends(get_db)
) -> TokenResponse:
    _, tokens = auth_service.rotate_refresh_token(
        session,
        payload.refresh_token,
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )
    return tokens


@router.post("/logout", response_model=MessageResponse)
def logout(payload: LogoutRequest, session: Session = Depends(get_db)) -> MessageResponse:
    auth_service.revoke_refresh_token(session, payload.refresh_token)
    return MessageResponse(message="signed out")


@router.post(
    "/password-reset/request",
    response_model=MessageResponse,
    dependencies=[
        Depends(limit_by_ip("reset", limit_setting="rate_limit_password_reset_per_window"))
    ],
)
def request_password_reset(
    payload: PasswordResetRequest, session: Session = Depends(get_db)
) -> MessageResponse:
    auth_service.request_password_reset(session, payload.email)
    return MessageResponse(
        message="if an account exists for that address, a reset link has been sent"
    )


@router.post("/password-reset/confirm", response_model=MessageResponse)
def confirm_password_reset(
    payload: PasswordResetConfirm, session: Session = Depends(get_db)
) -> MessageResponse:
    user = auth_service.confirm_password_reset(
        session, token=payload.token, new_password=payload.new_password
    )
    audit.record_audit(
        session,
        action="user.password_reset",
        entity_type="user",
        actor_user_id=user.id,
        entity_id=user.id,
    )
    return MessageResponse(message="password updated; all sessions were signed out")


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> User:
    return user
