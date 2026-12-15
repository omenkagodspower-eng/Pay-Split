from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.core.money import to_major
from app.models.enums import WalletKind, WalletStatus
from app.schemas.common import ORMModel


class WalletCreate(BaseModel):
    label: str = Field(min_length=2, max_length=80, examples=["Rent savings"])
    kind: WalletKind = WalletKind.SAVINGS


class WalletUpdate(BaseModel):
    label: str = Field(min_length=2, max_length=80)


class WalletOut(ORMModel):
    id: uuid.UUID
    kind: WalletKind
    label: str
    status: WalletStatus
    currency: str
    balance_minor: int
    created_at: datetime

    @property
    def balance_display(self) -> str:
        return str(to_major(self.balance_minor))


class WalletDetailOut(WalletOut):
    """Balance is computed live from the ledger for this representation."""

    ledger_balance_minor: int
