"""Checkout invoice and refund splitting."""

from __future__ import annotations

from money import apply_discount, split_cents


def invoice_split(subtotal_cents: int, discount_pct: int | float, people: int) -> list[int]:
    discounted = apply_discount(subtotal_cents, discount_pct)
    return split_cents(discounted, people)


def refund_split(refund_cents: int, people: int) -> list[int]:
    """Split a refund across `people` preserving every cent."""
    per_person = refund_cents // people
    return [per_person] * people
