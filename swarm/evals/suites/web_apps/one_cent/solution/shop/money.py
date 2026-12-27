"""Amounts. In the database and in the API everything is in cents."""

from decimal import ROUND_HALF_UP, Decimal


def to_cents(amount) -> int:
    """12.5, "12.50" or "12,50" -> 1250"""
    return int((Decimal(str(amount).replace(",", ".")) * 100).quantize(Decimal(1), ROUND_HALF_UP))


def line_total(price_cents: int, pieces: int) -> int:
    """From 10 pieces on: 5 % off."""
    total = Decimal(price_cents * pieces)
    if pieces >= 10:
        total = total * Decimal("0.95")
    return int(total.quantize(Decimal(1), ROUND_HALF_UP))


def show(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"
