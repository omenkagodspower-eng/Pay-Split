"""Monetary values.

Money is an integer number of minor units (kobo) everywhere: in the database, in
the domain layer and on the wire. Decimal is used only to parse a human amount on
the way in and to render one on the way out. Floats are never used for money.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

MINOR_UNITS_PER_MAJOR = 100
CURRENCY = "NGN"
MAX_AMOUNT_MINOR = 10**15


class MoneyError(ValueError):
    """Raised when a value cannot be represented exactly as money."""


def to_minor(value: str | int | Decimal) -> int:
    """Parse a major-unit amount into kobo, rejecting any fractional kobo."""
    if isinstance(value, bool):
        raise MoneyError("boolean is not a monetary amount")
    if isinstance(value, int):
        return value * MINOR_UNITS_PER_MAJOR
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:  # pragma: no cover - defensive
        raise MoneyError(f"invalid amount: {value!r}") from exc
    if not amount.is_finite():
        raise MoneyError("amount must be finite")
    scaled = amount * MINOR_UNITS_PER_MAJOR
    if scaled != scaled.to_integral_value():
        raise MoneyError("amount may not have more than 2 decimal places")
    return int(scaled)


def to_major(amount_minor: int) -> Decimal:
    """Render kobo as a major-unit Decimal with two places."""
    return (Decimal(amount_minor) / MINOR_UNITS_PER_MAJOR).quantize(Decimal("0.01"))


def format_money(amount_minor: int, currency: str = CURRENCY) -> str:
    return f"{currency} {to_major(amount_minor):,.2f}"


def assert_positive(amount_minor: int, field: str = "amount") -> int:
    if amount_minor <= 0:
        raise MoneyError(f"{field} must be greater than zero")
    if amount_minor > MAX_AMOUNT_MINOR:
        raise MoneyError(f"{field} exceeds the maximum supported value")
    return amount_minor
