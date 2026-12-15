from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel


class CollectionAccountOut(BaseModel):
    id: str
    account_number: str | None
    bank_name: str | None
    account_name: str | None
    currency: str
    is_active: bool
    balance_minor: int
    created_at: datetime
