"""Text folded as ClickHouse's `lower()` and Postgres's `lower()` under the "C" collation
fold it: ASCII letters lower-cased, every other character kept; and the LIKE pattern that
matches that fold of each text `str.lower()` lowers to a name (`like_pattern`)."""

from __future__ import annotations

import string
from typing import Final

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# What `İ` lowers to: the one character `str.lower()` turns into two.
_DOTTED_I: Final = "i\u0307"


def ascii_lower(text: str) -> str:
    """`text` with its ASCII letters lower-cased alone."""
    return text.translate(_ASCII_LOWER)


def like_pattern(name: str) -> str | None:
    """A LIKE pattern matched by the fold under "C" (`pg_registry.folded`) of every text
    that `str.lower()` lowers to `name`, or None when that fold is always `name` itself.
    `k` (which the Kelvin sign lowers to) and each character beyond ASCII that has an upper
    case stand for any one character (`_`), since a character beyond ASCII may lower to
    them. The `i̇` that `İ` lowers to stands for any run (`%`), and every other character
    stands for itself."""
    if _DOTTED_I not in name and not any(map(_lowered_from_wide, name)):
        return None
    return "%".join("".join(map(_like_char, part)) for part in name.split(_DOTTED_I))


def _lowered_from_wide(c: str) -> bool:
    """Whether a character beyond ASCII, kept by the fold under "C", may lower to `c`."""
    return c == "k" or (not c.isascii() and c.upper() != c)


def _like_char(c: str) -> str:
    """The character `c` of a name in its LIKE pattern (`like_pattern`)."""
    if _lowered_from_wide(c):
        return "_"
    return f"\\{c}" if c in "\\%_" else c
