"""Split calculation.

Pure functions only: no database, no network. The engine answers one question -
given an amount and a validated rule, how much goes where - and it answers it so
that the parts always add up to the whole, to the kobo.

Percentages are basis points (1% = 100 bp), so the exact share of an amount is
``gross * bp // 10000`` with an integer remainder. The remainders are distributed
one kobo at a time to the largest fractional parts (largest remainder method),
which guarantees ``sum(shares) == gross`` with no drift.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from app.core.errors import InsufficientFunds, ValidationError
from app.models.enums import SplitRuleMode, SplitTargetType

BASIS_POINTS = 10_000


@dataclass(frozen=True)
class SplitItem:
    key: str
    target_type: SplitTargetType
    target_id: uuid.UUID
    label: str | None = None
    fixed_amount_minor: int | None = None
    percentage_bp: int | None = None


@dataclass(frozen=True)
class Allocation:
    key: str
    target_type: SplitTargetType
    target_id: uuid.UUID
    amount_minor: int
    label: str | None = None


@dataclass(frozen=True)
class SplitPlan:
    gross_minor: int
    allocations: list[Allocation] = field(default_factory=list)
    unallocated_minor: int = 0

    @property
    def allocated_minor(self) -> int:
        return sum(allocation.amount_minor for allocation in self.allocations)

    def check(self) -> None:
        """Invariant: allocated + unallocated == gross, exactly."""
        if self.allocated_minor + self.unallocated_minor != self.gross_minor:
            raise ValidationError(
                "split plan does not reconcile",
                gross=self.gross_minor,
                allocated=self.allocated_minor,
                unallocated=self.unallocated_minor,
            )


def validate_items(mode: SplitRuleMode, items: list[SplitItem]) -> None:
    """Reject rule configurations that could not be executed unambiguously."""
    if not items:
        raise ValidationError("a split rule needs at least one destination")

    targets = [(item.target_type, item.target_id) for item in items]
    if len(set(targets)) != len(targets):
        raise ValidationError("the same destination appears more than once in the rule")

    keys = [item.key for item in items]
    if len(set(keys)) != len(keys):
        raise ValidationError("rule item keys must be unique")

    if mode is SplitRuleMode.FIXED:
        for item in items:
            if item.fixed_amount_minor is None:
                raise ValidationError("fixed rules require a fixed amount for every destination")
            if item.percentage_bp is not None:
                raise ValidationError("a fixed rule cannot contain a percentage")
            if item.fixed_amount_minor <= 0:
                raise ValidationError("fixed amounts must be greater than zero")
    elif mode is SplitRuleMode.PERCENTAGE:
        total_bp = 0
        for item in items:
            if item.percentage_bp is None:
                raise ValidationError(
                    "percentage rules require a percentage for every destination"
                )
            if item.fixed_amount_minor is not None:
                raise ValidationError("a percentage rule cannot contain a fixed amount")
            if not 0 < item.percentage_bp <= BASIS_POINTS:
                raise ValidationError("percentages must be greater than 0 and at most 100")
            total_bp += item.percentage_bp
        if total_bp != BASIS_POINTS:
            raise ValidationError(
                "percentages must add up to exactly 100",
                total_percentage=total_bp / 100,
            )
    else:  # pragma: no cover - enum is exhaustive
        raise ValidationError("unsupported split mode")


def _allocate_percentage(gross_minor: int, items: list[SplitItem]) -> list[Allocation]:
    bases: dict[str, int] = {}
    remainders: dict[str, int] = {}
    for item in items:
        assert item.percentage_bp is not None
        numerator = gross_minor * item.percentage_bp
        bases[item.key] = numerator // BASIS_POINTS
        remainders[item.key] = numerator % BASIS_POINTS

    leftover = gross_minor - sum(bases.values())
    if leftover:
        # Largest remainder first; ties resolved by key so the result is stable.
        order = sorted(items, key=lambda item: (-remainders[item.key], item.key))
        for item in order[:leftover]:
            bases[item.key] += 1

    return [
        Allocation(
            key=item.key,
            target_type=item.target_type,
            target_id=item.target_id,
            amount_minor=bases[item.key],
            label=item.label,
        )
        for item in items
    ]


def _allocate_fixed(gross_minor: int, items: list[SplitItem]) -> list[Allocation]:
    total = 0
    for item in items:
        assert item.fixed_amount_minor is not None
        total += item.fixed_amount_minor
    if total > gross_minor:
        raise InsufficientFunds(
            "configured fixed amounts exceed the available salary",
            required_minor=total,
            available_minor=gross_minor,
        )
    return [
        Allocation(
            key=item.key,
            target_type=item.target_type,
            target_id=item.target_id,
            amount_minor=item.fixed_amount_minor or 0,
            label=item.label,
        )
        for item in items
    ]


def calculate(
    gross_minor: int,
    mode: SplitRuleMode,
    items: list[SplitItem],
    *,
    allow_zero: bool = False,
) -> SplitPlan:
    """Compute the allocation for one salary inflow."""
    if gross_minor < 0:
        raise ValidationError("gross amount cannot be negative")
    if gross_minor == 0 and not allow_zero:
        raise ValidationError("there is nothing to split")
    validate_items(mode, items)

    if mode is SplitRuleMode.PERCENTAGE:
        allocations = _allocate_percentage(gross_minor, items)
        unallocated = gross_minor - sum(a.amount_minor for a in allocations)
    else:
        allocations = _allocate_fixed(gross_minor, items)
        unallocated = gross_minor - sum(a.amount_minor for a in allocations)

    # A destination that rounds to zero would create a meaningless transfer.
    allocations = [a for a in allocations if a.amount_minor > 0]

    plan = SplitPlan(
        gross_minor=gross_minor, allocations=allocations, unallocated_minor=unallocated
    )
    plan.check()
    return plan
