"""Currency helpers operating in integer cents."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


def split_cents(total_cents: int, n: int) -> list[int]:
    """Split `total_cents` across `n` shares so the sum equals `total_cents`."""
    if not isinstance(total_cents, int) or isinstance(total_cents, bool) or total_cents < 0:
        raise ValueError("total_cents must be a non-negative integer")
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0:
        raise ValueError("n must be a positive integer")
    base, rem = divmod(total_cents, n)
    return [base + (1 if i < rem else 0) for i in range(n)]


def apply_discount(cents: int, pct: int | float | Decimal) -> int:
    """Apply a percentage discount (0..100) to integer cents using half-up rounding."""
    if not isinstance(cents, int) or isinstance(cents, bool) or cents < 0:
        raise ValueError("cents must be a non-negative integer")
    d_pct = Decimal(str(pct))
    if d_pct < 0 or d_pct > 100:
        raise ValueError("pct must be between 0 and 100")
    discount = int((Decimal(cents) * d_pct / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return cents - discount
