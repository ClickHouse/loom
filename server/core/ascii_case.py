"""Text folded as ClickHouse's `lower()` and Postgres's `lower()` under the "C" collation
fold it: ASCII letters lower-cased, every other character kept. Text lowered as
ClickHouse's `lowerUTF8` lowers it (`lower_utf8`), and what a Postgres statement adds to the
fold under "C" of a value to match a name as `lower_utf8` lowers the value
(`translation`)."""

from __future__ import annotations

import asyncio
import string
import sys
import unicodedata
from functools import cache
from typing import Final

from server.core.single_flight import SingleFlight

_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# The one character beyond ASCII that `str.lower()` lowers into ASCII, to `k`.
KELVIN_SIGN: Final = "\u212a"
# What `İ` lowers to: the one character `str.lower()` turns into two.
DOTTED_I: Final = "i\u0307"
# The sigma within a word and the one that ends it: `str.lower()` lowers `Σ` to either,
# by the letters around it.
_SIGMA: Final = "σ"
_FINAL_SIGMA: Final = "ς"


def ascii_lower(text: str) -> str:
    """`text` with its ASCII letters lower-cased alone."""
    return text.translate(_ASCII_LOWER)


# The capitals ClickHouse's `lowerUTF8` lowers and `str.lower()` keeps, each with what it
# lowers to: letters of Unicode data newer than this Python's. An entry this Python lowers
# itself is left out, so its own data decides it.
_NEWER_LOWER: Final = str.maketrans(
    {
        chr(capital): chr(low)
        for capital, low in (
            (0x1C89, 0x1C8A),
            (0xA7CB, 0x0264),
            (0xA7CC, 0xA7CD),
            (0xA7CE, 0xA7CF),
            (0xA7D2, 0xA7D3),
            (0xA7D4, 0xA7D5),
            (0xA7DA, 0xA7DB),
            (0xA7DC, 0x019B),
            *((c, c + 0x20) for c in range(0x10D50, 0x10D66)),
            *((c, c + 0x1B) for c in range(0x16EA0, 0x16EB9)),
        )
        if chr(capital).lower() == chr(capital)
    }
)


def lower_utf8(text: str) -> str:
    """`text` lowered as ClickHouse's `lowerUTF8` lowers it: by `str.lower()`, then each
    capital of `_NEWER_LOWER` to what it lowers to. A read under the Postgres authority
    that must reach what a ClickHouse read folded with `lowerUTF8` on both sides reaches
    folds with this. The two agree on each character, and on a whole text that
    `sigma_settled` holds for."""
    return text.lower().translate(_NEWER_LOWER)


# The characters this Python assigns whose casing Unicode data newer than its own reads
# otherwise, as `lowerUTF8` does: U+0295 is no longer a cased letter, and U+1171E no longer
# a mark that casing ignores.
_RECASED: Final = frozenset("\u0295\U0001171e")


def sigma_settled(text: str) -> bool:
    """Whether `lower_utf8` lowers each `Σ` of `text` to the sigma `lowerUTF8` lowers it
    to. Which sigma a capital lowers to turns on whether a cased letter comes before it
    and none after it, past the characters casing ignores (combining marks among them).
    Python reads a character its Unicode data does not assign, a letter or mark of newer
    data, and one of `_RECASED`, otherwise than `lowerUTF8` does, so a text that holds
    `Σ` and such a character is not settled."""
    return "Σ" not in text or not any(
        c in _RECASED or unicodedata.category(c) == "Cn" for c in text
    )


@cache
def _capitals() -> dict[str, str]:
    """For each character that a character beyond ASCII lowers to (`lower_utf8`), every
    such character: the capitals `ascii_lower` keeps. `İ`, which lowers to two characters,
    is not among them. A scan of the code points, kept for the process."""
    out: dict[str, str] = {}
    for c in map(chr, range(0x80, sys.maxunicode + 1)):
        low = lower_utf8(c)
        if low != c and len(low) == 1:
            out[low] = out.get(low, "") + c
    return out


# The build of `_capitals` that runs on an event loop: the callers that arrive there while
# it does wait for it.
_BUILD: SingleFlight[None, dict[str, str]] = SingleFlight()


async def translation_ready() -> None:
    """Builds the table `translation` reads (`_capitals`) in a worker thread, once for the
    process: the scan reads every code point, which a caller on the event loop would hold
    the loop for, and the callers that arrive on that loop while it runs wait for that one
    scan. A build that fails is not kept: the next caller scans. A caller on the loop
    awaits this before it calls `translation`; once the table is built it hops to no
    thread."""
    if not _capitals.cache_info().currsize:
        await _BUILD.run(None, lambda: asyncio.to_thread(_capitals))


def translation(name: str) -> tuple[str, str, str] | None:
    """What lowers the fold under "C" of a text the rest of the way for `name`, a name as
    `lower_utf8` lowers it: `(source, target, spelling)`, or None when that fold of every
    text `lower_utf8` lowers to `name` is `name` itself.

    Postgres's `translate(fold, source, target)`, with `İ` in the fold replaced first by
    `DOTTED_I`, is `spelling` for each text that lowers to `name`. `source` holds each
    capital beyond ASCII that lowers to a character of `name`, once, and `target` what it
    lowers to. `Σ` lowers to either sigma, so `spelling` is `name` with the sigma within a
    word for each one that ends it, and the translation does the same to the fold. So a
    text with that translation lowers to `name`, or to `name` with a sigma in its other
    form: `lower_utf8` tells the two apart for a text and a name `sigma_settled` holds
    for."""
    spelling = name.replace(_FINAL_SIGMA, _SIGMA)
    capitals = _capitals()
    pairs = [(c, low) for low in sorted(set(spelling)) for c in capitals.get(low, "")]
    if _SIGMA in spelling:
        pairs.append((_FINAL_SIGMA, _SIGMA))
    if not pairs and DOTTED_I not in spelling:
        return None
    return "".join(c for c, _ in pairs), "".join(low for _, low in pairs), spelling
