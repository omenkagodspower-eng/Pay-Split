"""The calculator is pure, so it is tested without a database."""

from __future__ import annotations

import uuid

import pytest

from app.core.errors import InsufficientFunds, ValidationError
from app.models.enums import SplitRuleMode, SplitTargetType
from app.services import split_engine
from app.services.split_engine import SplitItem


def item(key: str, *, bp: int | None = None, fixed: int | None = None) -> SplitItem:
    return SplitItem(
        key=key,
        target_type=SplitTargetType.BENEFICIARY,
        target_id=uuid.uuid4(),
        percentage_bp=bp,
        fixed_amount_minor=fixed,
    )


def test_percentage_split_is_exact():
    items = [item("a", bp=6000), item("b", bp=4000)]
    plan = split_engine.calculate(450_000_00, SplitRuleMode.PERCENTAGE, items)
    assert plan.allocated_minor == 450_000_00
    assert plan.unallocated_minor == 0
    assert [a.amount_minor for a in plan.allocations] == [270_000_00, 180_000_00]
    plan.check()


def test_rounding_never_loses_or_invents_a_kobo():
    # 100 kobo split three ways cannot divide evenly; the parts must still sum.
    items = [item("a", bp=3333), item("b", bp=3333), item("c", bp=3334)]
    plan = split_engine.calculate(100, SplitRuleMode.PERCENTAGE, items)
    assert sum(a.amount_minor for a in plan.allocations) == 100
    assert plan.unallocated_minor == 0
    plan.check()


@pytest.mark.parametrize("gross", [1, 7, 99, 101, 1_234_567, 999_999_99])
def test_percentage_reconciles_for_awkward_amounts(gross):
    items = [item("a", bp=3333), item("b", bp=3333), item("c", bp=3334)]
    plan = split_engine.calculate(gross, SplitRuleMode.PERCENTAGE, items)
    assert plan.allocated_minor + plan.unallocated_minor == gross
    plan.check()


def test_rounding_is_deterministic_for_ties():
    items = [item("b", bp=2500), item("a", bp=2500), item("c", bp=2500), item("d", bp=2500)]
    first = split_engine.calculate(101, SplitRuleMode.PERCENTAGE, items)
    second = split_engine.calculate(101, SplitRuleMode.PERCENTAGE, items)
    assert [a.amount_minor for a in first.allocations] == [
        a.amount_minor for a in second.allocations
    ]


def test_fixed_split_leaves_the_remainder_in_the_collection_account():
    items = [item("a", fixed=10_000_00), item("b", fixed=5_000_00)]
    plan = split_engine.calculate(450_000_00, SplitRuleMode.FIXED, items)
    assert plan.allocated_minor == 15_000_00
    assert plan.unallocated_minor == 435_000_00
    plan.check()


def test_fixed_split_cannot_exceed_the_salary():
    items = [item("a", fixed=10_000_00), item("b", fixed=5_000_00)]
    with pytest.raises(InsufficientFunds):
        split_engine.calculate(9_000_00, SplitRuleMode.FIXED, items)


def test_percentages_must_total_one_hundred():
    with pytest.raises(ValidationError):
        split_engine.calculate(
            100_00, SplitRuleMode.PERCENTAGE, [item("a", bp=5000), item("b", bp=4000)]
        )


def test_duplicate_destination_is_rejected():
    shared = SplitItem(
        key="a",
        target_type=SplitTargetType.BENEFICIARY,
        target_id=uuid.uuid4(),
        percentage_bp=5000,
    )
    twin = SplitItem(
        key="b",
        target_type=SplitTargetType.BENEFICIARY,
        target_id=shared.target_id,
        percentage_bp=5000,
    )
    with pytest.raises(ValidationError):
        split_engine.calculate(100_00, SplitRuleMode.PERCENTAGE, [shared, twin])


def test_empty_rule_is_rejected():
    with pytest.raises(ValidationError):
        split_engine.calculate(100_00, SplitRuleMode.PERCENTAGE, [])


def test_zero_amount_allocations_are_dropped():
    items = [item("a", bp=9999), item("b", bp=1)]
    plan = split_engine.calculate(1, SplitRuleMode.PERCENTAGE, items)
    assert sum(a.amount_minor for a in plan.allocations) == 1
    assert all(a.amount_minor > 0 for a in plan.allocations)
