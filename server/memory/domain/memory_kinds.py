"""A memory's kind: the `<name>` of its `kind:<name>` tag.

A writer files what a row is (`kind:false_positive`, `kind:maintainer_preference`,
`kind:summary`) in a `kind:` tag: the key names the row and `memory_type` the plane that
retrieves it, so two rows of one type differ by kind only there. A search reads the tags
its legs selected with each hit (`_row_tags`); a hit no leg read tags for has no kind.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

KIND_TAG_PREFIX = "kind:"
# A row that summarizes something longer, such as a pull request or a report: a reader
# takes its head and fetches the rest with memory.get.
SUMMARY_TAG = "kind:summary"


def kind_tags(kinds: Iterable[str]) -> frozenset[str]:
    """The `kind:<name>` tags of `kinds`, each named with or without its prefix."""
    names = (str(k).strip().removeprefix(KIND_TAG_PREFIX).strip() for k in kinds)
    return frozenset(KIND_TAG_PREFIX + n for n in names if n)


def of_kind(hit: Any, tags: frozenset[str]) -> bool:
    """Whether the stored row behind `hit` carries one of `tags`."""
    return not tags.isdisjoint(getattr(hit, "_row_tags", None) or ())


def kinds_lead[HitT](
    hits: list[HitT], tags: frozenset[str], movable: Callable[[HitT], bool] = lambda h: True
) -> list[HitT]:
    """`hits` with the rows of a kind in `tags` ahead of the others, each group in its
    incoming order. A row `movable` refuses keeps its position, and the rows around it
    fill the other positions."""
    if not tags:
        return hits
    slots = [i for i, h in enumerate(hits) if movable(h)]
    rows = [hits[i] for i in slots]
    ordered = [h for h in rows if of_kind(h, tags)] + [h for h in rows if not of_kind(h, tags)]
    out = list(hits)
    for i, h in zip(slots, ordered, strict=True):
        out[i] = h
    return out


def kinds_window[HitT](ranked: list[HitT], top_k: int, tags: frozenset[str]) -> list[HitT]:
    """The `top_k` rows of `ranked` to serve, the rows of a kind in `tags` taking their
    places first, in rank order. The window keeps rank order, so the confidence gates
    read its best match first."""
    if not tags:
        return ranked[:top_k]
    lead = [i for i, h in enumerate(ranked) if of_kind(h, tags)]
    rest = [i for i, h in enumerate(ranked) if not of_kind(h, tags)]
    return [ranked[i] for i in sorted((lead + rest)[:top_k])]
