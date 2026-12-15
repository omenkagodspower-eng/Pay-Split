"""Provider boundaries.

Every external dependency sits behind one of these protocols. The application
never imports a concrete provider: it asks the registry. That is what lets the
whole test suite run with no network and no sandbox keys, and what makes the
integration boundary explicit when the real keys arrive.

Two rules the interfaces enforce by design:

* ``initiate_transfer`` returning is not the same as money arriving. The result
  says ``success``, ``pending``, ``failed`` or ``unknown``, and only the first is
  treated as settled.
* ``unknown`` is not a failure. A timeout means we do not know whether the
  provider received the instruction, so it is never retried blindly: it is
  verified first, under the same reference.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class TransferOutcome(StrEnum):
    SUCCESS = "success"
    PENDING = "pending"
    FAILED = "failed"
    # The provider did not give a usable answer (timeout, 5xx, connection reset).
    # The money may or may not have moved, so this must be verified, never retried.
    UNKNOWN = "unknown"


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


class ProviderUnavailable(Exception):
    """The provider could not be reached or did not answer in time."""


class ProviderRejected(Exception):
    """The provider answered and refused the request."""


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

    def available_balance(self) -> int | None:
        """Cash the provider actually holds, in minor units.

        ``None`` means the balance could not be established, which is different
        from zero: a caller must not treat an unknown balance as funded, and must
        not treat it as empty either. Used before any commitment is restored.
        """
        ...

    def create_collection_account(
        self, *, email: str, full_name: str, phone: str | None
    ) -> CollectionAccountResult: ...

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool:
        """Check a webhook signature against the *raw* request body."""
        ...


class KycProvider(Protocol):
    name: str

    def verify_bvn(self, bvn: str, *, full_name: str) -> IdentityCheckResult: ...

    def verify_nin(self, nin: str, *, full_name: str) -> IdentityCheckResult: ...

    def liveness_session(self, *, user_id: str, reference: str) -> dict: ...

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> bool: ...


class EmailProvider(Protocol):
    name: str

    def send(self, *, to: str, subject: str, html: str, text: str | None = None) -> str: ...
