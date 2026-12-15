from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.models.enums import BeneficiaryStatus
from app.schemas.common import ORMModel


class BeneficiaryCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120, examples=["Chidi Okeke"])
    account_number: str = Field(min_length=6, max_length=20, examples=["0123456789"])
    bank_code: str = Field(min_length=3, max_length=16, examples=["058"])
    bank_name: str = Field(min_length=2, max_length=120, examples=["Guaranty Trust Bank"])


class BeneficiaryUpdate(BaseModel):
    name: str = Field(min_length=2, max_length=120)


class BeneficiaryOut(ORMModel):
    id: uuid.UUID
    name: str
    bank_code: str
    bank_name: str
    account_number: str
    resolved_account_name: str | None
    status: BeneficiaryStatus
    is_active: bool
    created_at: datetime
