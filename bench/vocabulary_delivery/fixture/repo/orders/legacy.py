"""The cart of the first storefront, kept for old exports."""

from __future__ import annotations


class LegacyCart:
    def __init__(self, items: list[str]) -> None:
        self.items = items
