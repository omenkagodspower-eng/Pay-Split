from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class MessageResponse(BaseModel):
    message: str


class ErrorResponse(BaseModel):
    code: str = Field(examples=["validation_error"])
    message: str = Field(examples=["a valid email address is required"])
    details: dict[str, Any] | None = None


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    provider_mode: str
    payment_provider_mode: str | None = None
    transfer_provider_mode: str | None = None
    kyc_provider_mode: str | None = None
    email_provider_mode: str | None = None
    database: str | None = None
