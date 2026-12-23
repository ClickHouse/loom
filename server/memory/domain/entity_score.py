"""The name score entity suggestions are ranked by
(docs/architecture/entity-identity.md#the-suggestion-pass).

Two names score 1.0 when their compact forms are equal (they differ only in case, `-`,
`_` or spaces), else the share of words they have in common (token Jaccard), a word being
a run of letters and digits, so "Lovelace, Ada" and "Ada Lovelace" share both. A record's
score against a set of names is the best over every pair. No model and no randomness: a
pool scores and orders the same whatever order it arrives in, ties broken by address.

Pure: no I/O.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.domain.discussion import normalize_name
from server.memory.domain.entity_kinds import EntityRecord
from server.memory.domain.graph_quality import compact_canonical

# A word: letters and digits; every separator and punctuation mark splits.
_WORD: Final = re.compile(r"[^\W_]+")


@dataclass(frozen=True, slots=True)
class Scored:
    record: EntityRecord
    score: float


def name_tokens(name: str) -> frozenset[str]:
    """The words of a name in its compared form (`normalize_name`)."""
    return frozenset(_WORD.findall(normalize_name(name)))


def _forms(names: Sequence[str]) -> list[tuple[str, frozenset[str]]]:
    return [(compact_canonical(normalize_name(n)), name_tokens(n)) for n in names]


def _score(a: list[tuple[str, frozenset[str]]], b: list[tuple[str, frozenset[str]]]) -> float:
    best = 0.0
    for compact_a, words_a in a:
        for compact_b, words_b in b:
            if compact_a and compact_a == compact_b:
                return 1.0
            union = len(words_a | words_b)
            if union:
                best = max(best, len(words_a & words_b) / union)
    return round(best, 4)


def name_score(a: Sequence[str], b: Sequence[str]) -> float:
    """The best score of a name of `a` against a name of `b`, 0.0 to 1.0, rounded to four
    places; 0.0 when either holds no name."""
    return _score(_forms(a), _forms(b))


def candidates(
    names: Sequence[str], pool: Sequence[EntityRecord], *, limit: int, floor: float
) -> list[Scored]:
    """The records of `pool` whose names score at least `floor` against `names`, best
    first and then by address, the first `limit`."""
    wanted = _forms(names)
    scored = [Scored(r, s) for r in pool if (s := _score(wanted, _forms(r.names))) >= floor]
    scored.sort(key=lambda c: (-c.score, c.record.address))
    return scored[:limit]
