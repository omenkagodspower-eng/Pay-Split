"""String enums persisted as VARCHAR with a check constraint."""

from __future__ import annotations

from enum import StrEnum

import sqlalchemy as sa


class UserStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class KycStatus(StrEnum):
    UNVERIFIED = "unverified"
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"


class KycCheckType(StrEnum):
    BVN = "bvn"
    NIN = "nin"
    LIVENESS = "liveness"


class KycTier(StrEnum):
    NONE = "none"
    BVN = "bvn"
    FULL = "full"


class WalletKind(StrEnum):
    MAIN = "main"
    SAVINGS = "savings"


class WalletStatus(StrEnum):
    ACTIVE = "active"
    FROZEN = "frozen"


class LedgerAccountKind(StrEnum):
    COLLECTION = "collection"
    WALLET = "wallet"
    SUSPENSE = "suspense"
    FEES = "fees"


class EntryDirection(StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"


class TransactionKind(StrEnum):
    SALARY_INFLOW = "salary_inflow"
    SPLIT_DISBURSEMENT = "split_disbursement"
    WALLET_TRANSFER = "wallet_transfer"
    ADJUSTMENT = "adjustment"


class TransactionStatus(StrEnum):
    PENDING = "pending"
    POSTED = "posted"
    REVERSED = "reversed"


class BeneficiaryStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    INVALID = "invalid"


class SplitRuleMode(StrEnum):
    FIXED = "fixed"
    PERCENTAGE = "percentage"


class SplitTargetType(StrEnum):
    BENEFICIARY = "beneficiary"
    WALLET = "wallet"


class PayCycleStatus(StrEnum):
    PENDING = "pending"
    EXECUTING = "executing"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"


class TransferStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    FAILED = "failed"
    REVERSED = "reversed"
    # A provider answer contradicts the ledger and the funds position could not be
    # established. Nothing moves automatically from here; a human decides.
    RECONCILIATION_REQUIRED = "reconciliation_required"


class WebhookStatus(StrEnum):
    RECEIVED = "received"
    PROCESSED = "processed"
    IGNORED = "ignored"
    FAILED = "failed"


def enum_column(enum_cls: type[StrEnum], name: str, length: int = 32) -> sa.Enum:
    """Persist the enum *value* (lowercase, API-facing) rather than its name.

    Storing values keeps the database readable and keeps check constraints that
    reference a literal (``target_type = 'beneficiary'``) correct.
    """
    return sa.Enum(
        enum_cls,
        native_enum=False,
        length=length,
        name=name,
        values_callable=lambda members: [member.value for member in members],
    )
