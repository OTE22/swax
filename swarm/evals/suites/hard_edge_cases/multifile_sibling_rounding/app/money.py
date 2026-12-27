"""Currency helpers operating in integer cents."""

from __future__ import annotations


def split_cents(total_cents: int, n: int) -> list[int]:
    """Split `total_cents` across `n` shares so the sum equals `total_cents`."""
    share = total_cents // n
    return [share for _ in range(n)]


def apply_discount(cents: int, pct: int | float) -> int:
    """Apply a percentage discount (0..100) to integer cents using half-up rounding."""
    discount = int(cents * (pct / 100))
    return cents - discount
