"""Text folded as ClickHouse's `lower()` and Postgres's `lower()` under the "C" collation
fold it: ASCII letters lower-cased, every other character kept. And what a Postgres
statement adds to that fold of a value to match a name as `str.lower()` lowers the value
(`translation`)."""

from __future__ import annotations

import asyncio
import string
import sys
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


@cache
def _capitals() -> dict[str, str]:
    """For each character that a character beyond ASCII lowers to (`str.lower()`), every
    such character: the capitals `ascii_lower` keeps. `İ`, which lowers to two characters,
    is not among them. A scan of the code points, kept for the process."""
    out: dict[str, str] = {}
    for c in map(chr, range(0x80, sys.maxunicode + 1)):
        low = c.lower()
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
    """What lowers the fold under "C" of a text the rest of the way for `name`, a name in
    lower case: `(source, target, spelling)`, or None when that fold of every text
    `str.lower()` lowers to `name` is `name` itself.

    Postgres's `translate(fold, source, target)`, with `İ` in the fold replaced first by
    `DOTTED_I`, is `spelling` for each text that lowers to `name`. `source` holds each
    capital beyond ASCII that lowers to a character of `name`, once, and `target` what it
    lowers to. `Σ` lowers to either sigma, so `spelling` is `name` with the sigma within a
    word for each one that ends it, and the translation does the same to the fold. So a
    text with that translation lowers to `name`, or to `name` with a sigma in its other
    form: `str.lower()` tells the two apart."""
    spelling = name.replace(_FINAL_SIGMA, _SIGMA)
    capitals = _capitals()
    pairs = [(c, low) for low in sorted(set(spelling)) for c in capitals.get(low, "")]
    if _SIGMA in spelling:
        pairs.append((_FINAL_SIGMA, _SIGMA))
    if not pairs and DOTTED_I not in spelling:
        return None
    return "".join(c for c, _ in pairs), "".join(low for _, low in pairs), spelling
