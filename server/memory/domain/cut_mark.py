"""The cut mark: what ends a reader's text for a row served short (`body_truncated`: a
summary served by its head, or a `bodies` `unit` or `source` body left out), whatever its
kind. It names the call in the row's `next` that reads the whole record, or nothing where
no call reads it (`rest_mark`, `marked`).
"""

from __future__ import annotations

from typing import Any


def cut_mark(call: str) -> str:
    """What ends a row served short: the call that reads its whole record, or the cut alone
    where no call reads it (a record, or a shared row other than a governed definition,
    whose call under memory.search is the `memory.search` hint; search.query empties it)."""
    return f" [cut here: {call} reads the whole record]" if call else " [cut here]"


def served_short(hit: Any) -> bool:
    """Whether `hit`, a hit model or its dumped dict, is served short (`body_truncated`)."""
    if isinstance(hit, dict):
        return bool(hit.get("body_truncated"))
    return bool(getattr(hit, "body_truncated", False))


def rest_call(hit: Any) -> str:
    """The call that reads the rest of a row served short (the call in `next`), else "": a
    record or a shared row served short has none, except a governed definition under
    memory.search, whose `next` is the `memory.search` hint (search.query empties it). For
    a hit model or its dumped dict."""
    if not served_short(hit):
        return ""
    call = hit.get("next") if isinstance(hit, dict) else getattr(hit, "next", None)
    return str(call or "")


def rest_mark(hit: Any) -> str:
    """What ends a row served short in a reader's text, `cut_mark` of its `rest_call`; ""
    for any other row."""
    return cut_mark(rest_call(hit)) if served_short(hit) else ""


def marked(hit: Any, limit: int) -> Any:
    """`hit` as a reader block reads it: a row served short ends with `rest_mark`, on a copy,
    its excerpt cut so the two fit in `limit` characters, the cut the block makes to every
    excerpt; any other row as it is."""
    if not (mark := rest_mark(hit)):
        return hit
    excerpt = str(getattr(hit, "content_excerpt", "") or "")[: max(0, limit - len(mark))]
    return hit.model_copy(update={"content_excerpt": excerpt + mark})
