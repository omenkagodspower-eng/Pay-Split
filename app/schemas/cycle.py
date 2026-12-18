from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.models.enums import PayCycleStatus, TransferStatus


class TransferOut(BaseModel):
    id: str
    beneficiary_id: str | None
    amount_minor: int
    status: TransferStatus
    provider_reference: str
    provider_transfer_code: str | None
    attempts: int
    last_error: str | None
    created_at: datetime


class PayCycleOut(BaseModel):
    id: str
    period_key: str
    status: PayCycleStatus
    gross_in_minor: int
    distributed_minor: int
    unallocated_minor: int
    attempts: int
    failure_reason: str | None
    executed_at: datetime | None
    created_at: datetime
    transfers: list[TransferOut] = []


class ReconciliationOut(BaseModel):
    cycle_id: str
    gross_minor: int
    distributed_minor: int
    collection_balance_minor: int
    expected_collection_balance_minor: int
    balanced: bool


class TickOut(BaseModel):
    worker: str
    cycles_recovered: int
    jobs_recovered: int
    cycles_processed: int
    cycles_failed: int
    transfers_processed: int
    emails_sent: int
    emails_failed: int
    rate_limit_rows_purged: int = 0


class WebhookAck(BaseModel):
    status: str
    duplicate: bool = False
    detail: dict | None = None


class TransferReconciliationOut(BaseModel):
    transfer_id: str
    status: TransferStatus
    amount_minor: int
    provider_reference: str
    detail: dict | None
    changed: bool


class TransferReconciliationIn(BaseModel):
    """No operator field: the name comes from the authenticated token.

    Accepting a name here would let any caller attribute a financial decision to
    somebody else.
    """

    decision: Literal["restore_commitment", "leave_unresolved"]
    note: str = Field(min_length=4, max_length=500)


class ManualCycleIn(BaseModel):
    """A manually triggered salary run, in minor units."""

    amount_minor: int = Field(gt=0, le=10_000_000_000, description="gross salary in kobo")


class TransactionOut(BaseModel):
    id: str
    transaction_id: str
    reference: str
    description: str | None
    kind: str
    status: str
    direction: str
    amount_minor: int
    currency: str
    account_code: str
    posted_at: datetime | None
    created_at: datetime


class TransactionPage(BaseModel):
    items: list[TransactionOut]
    total: int
    limit: int
    offset: int


class ReceiptOut(BaseModel):
    entry: TransactionOut
    receipt_reference: str
    postings: list[dict]
    balanced: bool
