from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, Field, model_validator

from app.models.enums import SplitRuleMode, SplitTargetType
from app.schemas.common import ORMModel


class RuleItemIn(BaseModel):
    target_type: SplitTargetType
    target_id: uuid.UUID
    fixed_amount: Decimal | None = Field(
        default=None, gt=0, max_digits=15, decimal_places=2, examples=["25000.00"]
    )
    percentage: Decimal | None = Field(
        default=None, gt=0, le=100, max_digits=5, decimal_places=2, examples=["40.00"]
    )

    @model_validator(mode="after")
    def _exactly_one_amount(self) -> RuleItemIn:
        if (self.fixed_amount is None) == (self.percentage is None):
            raise ValueError("provide exactly one of fixed_amount or percentage")
        return self


class RuleCreate(BaseModel):
    name: str = Field(min_length=2, max_length=120, examples=["Monthly salary split"])
    mode: SplitRuleMode
    priority: int = Field(default=0, ge=0)
    activate: bool = False
    items: list[RuleItemIn] = Field(min_length=1)


class RuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    mode: SplitRuleMode | None = None
    priority: int | None = Field(default=None, ge=0)
    items: list[RuleItemIn] | None = None


class RuleItemOut(ORMModel):
    id: uuid.UUID
    position: int
    target_type: SplitTargetType
    beneficiary_id: uuid.UUID | None
    wallet_id: uuid.UUID | None
    fixed_amount_minor: int | None
    percentage_bp: int | None


class RuleOut(ORMModel):
    id: uuid.UUID
    name: str
    mode: SplitRuleMode
    priority: int
    is_active: bool
    version: int
    created_at: datetime
    items: list[RuleItemOut]


class SplitPreviewRequest(BaseModel):
    gross_amount: Decimal = Field(gt=0, max_digits=15, decimal_places=2, examples=["450000.00"])


class AllocationOut(BaseModel):
    target_type: SplitTargetType
    target_id: uuid.UUID
    amount_minor: int
    amount: Decimal


class SplitPreviewOut(BaseModel):
    gross_minor: int
    allocated_minor: int
    unallocated_minor: int
    allocations: list[AllocationOut]
