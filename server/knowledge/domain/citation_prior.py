"""The citation prior: a search's served document hits reordered by the distinct citers
of each hit's document, its citation credits (docs/architecture/read-receipts.md,
"Citation credits").

The prior reorders only the hits a reader already receives, after every step that drops
hits, and never changes which hits. A pinned hit keeps its exact slot: one another step
placed (a glossary passage, a hit an open mark ranked lower or a live document replaces),
and a noise section, whether the noise filter moved it or not. The free hits move only
within their run: consecutive free hits, with no pinned hit between them, in one part of
the partition the served order keeps (the literal matches first and, when the search
demoted them, the passages bots or agents wrote last). So no hit crosses a pinned one or
a part's edge. Pure: the app layer reads the counts and names the parts
(docs/features/knowledge.md, "Citation prior").
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Mapping, Sequence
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
    level: Callable[[H], Hashable | None],
    pinned: Callable[[H], bool],
    part: Callable[[H], Hashable],
    k: float,
) -> list[tuple[H, bool]]:
    """`hits` in their new order, each with whether it carries the prior's match reason:
    a free hit whose document has a credit. A pinned hit carries none: the prior does not
    place it.

    Only free hits move, and only within their run: consecutive free hits, with no pinned
    hit between them, of one `part` (a block the served order keeps whole). A free hit is
    weighed by its place in its run, from 1, as reciprocal-rank fusion with `k` weighs a
    rank (`search.fuse_rrf`): 1 / (k + place), which falls down the served order whatever
    scale ordered it, a reranker's that gives no score or a negative one included.
    Consecutive hits of equal `level` (the value that ordered them; None ties none) share
    the first one's place. Each moves by
    (run, -weight * (1 + prior * credits / most credits of a free hit), -credits, position):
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
    run, seen, place, prev = -1, 0, 0, -1
    last: Hashable = None
    above: Hashable | None = None
    for i in free:
        block, at = part(hits[i]), level(hits[i])
        if block != last or i != prev + 1:  # another part, or a pinned hit between
            run, last, seen, above = run + 1, block, 0, None
        seen, prev = seen + 1, i
        if at is None or at != above:
            place = seen
        above = at
        weight = (1 + prior * credits[i] / most) / (k + place)
        rank[i] = (run, -weight, -credits[i], i)
    for slot, i in zip(free, sorted(free, key=rank.__getitem__), strict=True):
        ranked[slot] = (hits[i], credits[i] > 0)
    return ranked
