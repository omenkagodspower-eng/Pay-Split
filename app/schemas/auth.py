from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from app.models.enums import KycStatus, KycTier, UserStatus
from app.schemas.common import ORMModel


class RegisterRequest(BaseModel):
    email: EmailStr = Field(examples=["ada@example.com"])
    password: str = Field(min_length=10, max_length=200, examples=["CorrectHorse1"])
    full_name: str = Field(min_length=2, max_length=200, examples=["Ada Obi"])
    phone: str | None = Field(default=None, max_length=32, examples=["+2348012345678"])


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=10)


class LogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=10)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirm(BaseModel):
    token: str = Field(min_length=10)
    new_password: str = Field(min_length=10, max_length=200)


class UserOut(ORMModel):
    id: uuid.UUID
    email: str
    full_name: str
    phone: str | None
    status: UserStatus
    kyc_status: KycStatus
    kyc_tier: KycTier
    created_at: datetime
