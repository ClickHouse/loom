"""Text folded as ClickHouse's `lower()` and Postgres's `lower()` under the "C" collation
fold it: ASCII letters lower-cased, every other character kept."""

from __future__ import annotations

import string
from typing import Final

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def ascii_lower(text: str) -> str:
    """`text` with its ASCII letters lower-cased alone."""
    return text.translate(_ASCII_LOWER)
