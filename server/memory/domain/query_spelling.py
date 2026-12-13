"""The corpus spelling of a query word written all-lowercase. Pure.

A word is a maximal run of `[A-Za-z0-9_]`, the same rule the lookup
(`server.memory.store.query_spellings`) uses to sample and count, so
`datalakecatalog2` and `datalakecatalog_x` are words of their own, never
`datalakecatalog` with a suffix."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

WORD_PATTERN = r"[A-Za-z0-9_]+"
_WORD_RE = re.compile(WORD_PATTERN)
MIN_WORD_LEN = 4
MAX_CANDIDATES = 8
MIN_ROWS = 2
LEAD = 2
# The lookup counts at most COUNT_CAP rows holding an identifier spelling of a
# word, and at most plain_cap(n) plain uses of it; past either cap the
# word is rewritten or kept as typed as pick_spellings decides on the capped
# counts (`server.memory.store.query_spellings`).
COUNT_CAP = 64  # not a setting: the votes a decision reads; the lookup timeout bounds cost
# The share of memory_search_spelling_lookup_timeout_s the identifier read may
# run (0.15 s of the default 0.4 s), rows the plain reads may read (256
# granules) and rows of key columns one version check may read, whatever the
# size of the namespace or the table.
CASED_READ_SHARE = 0.375
READ_ROWS_BOUND = 65_536
KEY_ROWS_BOUND = 262_144


def spelling_candidates(query: str, *, max_words: int) -> list[str]:
    """The query's words of `MIN_WORD_LEN`+ lowercase letters and nothing
    else, in order and deduplicated, when the query has at most `max_words`
    words; [] otherwise. A word with a capital, a digit or an underscore is
    taken as typed."""
    words = _WORD_RE.findall(query or "")
    if not words or max_words <= 0 or len(words) > max_words:
        return []
    out: list[str] = []
    for w in words:
        if len(w) >= MIN_WORD_LEN and w.isalpha() and w.islower() and w not in out:
            out.append(w)
    return out[:MAX_CANDIDATES]


def pick_spellings(tokens: Iterable[str], rows: Mapping[str, int]) -> dict[str, str]:
    """token -> the identifier spelling most rows use (a capital past the
    first letter: `DataLakeCatalog`, `PREWHERE`), when it clearly leads: at
    least `MIN_ROWS` rows, and `LEAD` times the rows that write the word
    plainly, in lowercase or with a leading capital. A word capitalised
    only because it opens a sentence ("What") is never a rewrite, and a
    closer split keeps the word as typed. `rows` maps each spelling to the
    rows that use it.

    The counts may be capped: at most COUNT_CAP rows of identifier
    spellings and plain_cap(n) plain uses, n the best spelling's count.
    Under the cap the decision is the one full counts give. At the cap a
    plain count under plain_cap(n) still leads 2:1, so the word is
    rewritten; one that reaches it keeps the word as typed. A plain count
    raised to plain_cap(n) by a refused read can only keep a word as typed.
    A stopped identifier read lowers the counts. That can keep a word as
    typed, and a rewrite it still makes the full counts make too, though to
    a spelling that can differ from theirs when two identifier spellings of
    the word compete."""
    out: dict[str, str] = {}
    for tok in tokens:
        plain = rows.get(tok, 0) + rows.get(tok.capitalize(), 0)
        cased = {s: n for s, n in rows.items() if s.lower() == tok and _is_identifier_case(s)}
        if not cased:
            continue
        best, n = max(cased.items(), key=lambda kv: (kv[1], kv[0]))
        if n >= MIN_ROWS and n >= LEAD * plain:
            out[tok] = best
    return out


def plain_cap(n: int) -> int:
    """The fewest plain uses that keep a word as typed against `n` rows of
    its best identifier spelling: one past n / LEAD."""
    return n // LEAD + 1


def _is_identifier_case(spelling: str) -> bool:
    return any(c.isupper() for c in spelling[1:])


def apply_spellings(text: str, spellings: Mapping[str, str]) -> str:
    """`text` with each whole word found in `spellings` replaced by its
    spelling; every other character is kept."""
    if not spellings:
        return text
    return _WORD_RE.sub(lambda m: spellings.get(m.group(0), m.group(0)), text)
