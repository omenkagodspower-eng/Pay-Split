"""Provider boundaries.

Every external dependency sits behind one of these protocols. The application
never imports a concrete provider: it asks the registry. That is what lets the
whole test suite run with no network and no sandbox keys, and what makes the
integration boundary explicit when the real keys arrive.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class TransferOutcome(StrEnum):
    SUCCESS = "success"
    PENDING = "pending"
    FAILED = "failed"


@dataclass(frozen=True)
class ResolvedAccount:
    account_number: str
    account_name: str
    bank_code: str


@dataclass(frozen=True)
class Recipient:
    recipient_code: str
    account_number: str
    bank_code: str


@dataclass(frozen=True)
class TransferResult:
    outcome: TransferOutcome
    provider_reference: str
    provider_transfer_code: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class CollectionAccountResult:
    account_number: str
    bank_name: str
    account_name: str
    provider_account_id: str
    provider_customer_code: str | None = None


@dataclass(frozen=True)
class IdentityCheckResult:
    verified: bool
    reference: str
    message: str | None = None
    detail: dict | None = None


class PaymentProvider(Protocol):
    name: str

    def resolve_account(self, account_number: str, bank_code: str) -> ResolvedAccount: ...

    def create_transfer_recipient(
        self, *, name: str, account_number: str, bank_code: str
    ) -> Recipient: ...

    def initiate_transfer(
        self,
        *,
        recipient_code: str,
        amount_minor: int,
        reference: str,
        reason: str,
    ) -> TransferResult: ...

    def verify_transfer(self, reference: str) -> TransferResult: ...

    def create_collection_account(
        self, *, email: str, full_name: str, phone: str | None
    ) -> CollectionAccountResult: ...


class KycProvider(Protocol):
    name: str

    def verify_bvn(self, bvn: str, *, full_name: str) -> IdentityCheckResult: ...

    def verify_nin(self, nin: str, *, full_name: str) -> IdentityCheckResult: ...

    def liveness_session(self, *, user_id: str, reference: str) -> dict: ...


class EmailProvider(Protocol):
    name: str

    def send(self, *, to: str, subject: str, html: str, text: str | None = None) -> str: ...
