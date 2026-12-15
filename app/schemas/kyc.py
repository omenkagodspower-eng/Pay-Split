from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.models.enums import KycCheckType, KycStatus, KycTier
from app.schemas.common import ORMModel


class BvnRequest(BaseModel):
    bvn: str = Field(min_length=11, max_length=11, examples=["22222222222"])


class NinRequest(BaseModel):
    nin: str = Field(min_length=11, max_length=11, examples=["70123456789"])


class KycAttemptOut(ORMModel):
    id: str
    check_type: KycCheckType
    status: KycStatus
    bvn_last4: str | None = None
    nin_last4: str | None = None
    failure_reason: str | None = None
    verified_at: datetime | None = None
    created_at: datetime


class LivenessSessionOut(BaseModel):
    reference: str
    widget_url: str | None = None
    status: KycStatus


class KycStatusOut(BaseModel):
    tier: KycTier
    status: KycStatus
    checks: dict[str, bool]
    daily_limit_minor: int
    per_transaction_limit_minor: int
    can_disburse: bool
