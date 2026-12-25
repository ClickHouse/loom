"""The citation prior: a search's served document hits reordered by how many distinct
people and agents cited and checked each hit's document.

The prior reorders only the hits a reader already receives, after every step that drops
hits, and never changes which hits. A pinned hit (a glossary passage, a hit an open mark
ranked lower) keeps its exact slot, and a run of consecutive free hits that agree on
whether they matched the literal never mixes with another run, so a literal-first page
stays literal first. Pure: the app layer reads the counts (docs/features/knowledge.md,
"Citation prior").
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from server.core.evidence import MatchedBy

# A credited item: ("document", namespace, source_uri).
Key = tuple[str, str, str]

# The match kind a hit the prior raised carries.
REASON: Final[MatchedBy] = "citation_prior"


def reorder[H](
    hits: Sequence[H],
    counts: Mapping[Key, int],
    prior: float,
    *,
    key: Callable[[H], Key],
    score: Callable[[H], float],
    pinned: Callable[[H], bool],
    literal: Callable[[H], bool],
) -> list[tuple[H, bool]]:
    """`hits` in their new order, each with whether it carries the prior's match reason:
    a free hit whose document has a credit. A pinned hit carries none: the prior does not
    place it.

    Only free hits move, and only among the slots free hits held. A free hit's base is
    the running minimum of `score` (the score that ordered the list) down its literal run,
    floored at 0, so with no credit every hit is already in order. Each moves by
    (run, -base * (1 + prior * credits / most credits of a free hit), -credits, position):
    stable, and a tie goes to the more credited hit."""
    ranked = [(h, False) for h in hits]
    if prior <= 0:
        return ranked
    free = [i for i, h in enumerate(hits) if not pinned(h)]
    credits = {i: counts.get(key(hits[i]), 0) for i in free}
    most = max(credits.values(), default=0)
    if most <= 0:
        return ranked
    rank: dict[int, tuple[int, float, int, int]] = {}
    run, low = -1, math.inf
    last: bool | None = None
    for i in free:
        matched = literal(hits[i])
        if matched != last:
            run, last, low = run + 1, matched, math.inf
        low = min(low, score(hits[i]))
        rank[i] = (run, -max(low, 0.0) * (1 + prior * credits[i] / most), -credits[i], i)
    for slot, i in zip(free, sorted(free, key=rank.__getitem__), strict=True):
        ranked[slot] = (hits[i], credits[i] > 0)
    return ranked
