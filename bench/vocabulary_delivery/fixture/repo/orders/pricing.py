"""Discounts applied before an invoice is issued."""

from __future__ import annotations


def apply_discount(total_cents: int, percent: int) -> int:
    return total_cents - total_cents * percent // 100
