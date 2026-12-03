"""A memory's kind: the `<name>` of its `kind:<name>` tag.

A writer files what a row is (`kind:false_positive`, `kind:maintainer_preference`,
`kind:summary`) in a `kind:` tag: the key names the row and `memory_type` the plane that
retrieves it, so two rows of one type differ by kind only there. A search reads the tags
its legs selected with each hit (`_row_tags`); a hit no leg read tags for has no kind.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from server.memory.domain.decision_schema import is_whole_row

KIND_TAG_PREFIX = "kind:"
# A row that summarizes something longer, such as a pull request or a report: a reader
# takes its head and fetches the rest with the memory.get its hit's `next` names.
SUMMARY_TAG = "kind:summary"


def served_by_its_head(hit: Any) -> bool:
    """Whether `short_summaries` serves `hit` by its head: a `kind:summary` row that is not
    a decision or a constraint, which are read whole."""
    tags = getattr(hit, "_row_tags", None) or ()
    return SUMMARY_TAG in tags and not is_whole_row(
        str(getattr(hit, "memory_type", "") or ""), tags
    )


def cut_mark(call: str) -> str:
    """What ends a row served short: the call that reads its whole record."""
    return f" [cut here: {call} reads the whole record]"


def rest_call(hit: Any) -> str:
    """The call that reads the rest of a row served short (`body_truncated`, the call in
    `next`), else ""; for a hit model or its dumped dict."""
    if isinstance(hit, dict):
        truncated, call = hit.get("body_truncated"), hit.get("next")
    else:
        truncated, call = getattr(hit, "body_truncated", False), getattr(hit, "next", None)
    return str(call or "") if truncated else ""


def marked(hit: Any, limit: int) -> Any:
    """`hit` as a reader block reads it: a row served short (`rest_call`) ends with
    `cut_mark`, on a copy, its excerpt cut so the two fit in `limit` characters, the cut the
    block makes to every excerpt; any other row as it is."""
    if not (call := rest_call(hit)):
        return hit
    mark = cut_mark(call)
    excerpt = str(getattr(hit, "content_excerpt", "") or "")[: max(0, limit - len(mark))]
    return hit.model_copy(update={"content_excerpt": excerpt + mark})


def kind_tags(kinds: Iterable[str]) -> frozenset[str]:
    """The `kind:<name>` tags of `kinds`, each named with or without its prefix."""
    names = (str(k).strip().removeprefix(KIND_TAG_PREFIX).strip() for k in kinds)
    return frozenset(KIND_TAG_PREFIX + n for n in names if n)


def of_kind(hit: Any, tags: frozenset[str]) -> bool:
    """Whether the stored row behind `hit` carries one of `tags`."""
    return not tags.isdisjoint(getattr(hit, "_row_tags", None) or ())


def serve_kinds_first[HitT](
    hits: list[HitT], tags: frozenset[str], keeps_place: Callable[[HitT], bool]
) -> list[HitT]:
    """`hits` with the rows of a kind in `tags` ahead of the others, each group in its
    served order. It picks no row. A row `keeps_place` names stays where it is, and the
    rows around it fill the other positions."""
    slots = [i for i, h in enumerate(hits) if not keeps_place(h)]
    rows = [hits[i] for i in slots]
    ordered = [h for h in rows if of_kind(h, tags)] + [h for h in rows if not of_kind(h, tags)]
    out = list(hits)
    for i, h in zip(slots, ordered, strict=True):
        out[i] = h
    return out
