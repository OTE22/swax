"""Amounts. In the database and in the API everything is in cents."""


def to_cents(amount) -> int:
    """12.5, "12.50" or "12,50" -> 1250"""
    return int(float(str(amount).replace(",", ".")) * 100)


def line_total(price_cents: int, pieces: int) -> int:
    """From 10 pieces on: 5 % off."""
    total = price_cents * pieces
    if pieces >= 10:
        total = total * 0.95
    return int(total)


def show(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"
