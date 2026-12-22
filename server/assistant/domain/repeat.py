"""When an answer's tool call repeats an earlier one, and what a wider search adds to the
hits an earlier one returned. A repeat costs nothing: the model is pointed at the call
that already ran. Pure (docs/architecture/assistant.md#repeats)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Final

from server.assistant.domain.searched import SEARCH_FILTERS, page_handle, search_filters

# The arguments a search widens by: a call that differs from an earlier one only by a
# larger value of one returns just the hits the earlier ones did not.
WIDEN_FIELDS: Final = ("top_k", "limit")
WIDENABLE_OPS: Final = frozenset({"search.query", "memory.search", "knowledge.search"})
# The arguments whose text is compared as words: case and spacing do not change a search.
_FOLDED: Final = frozenset({"query", "question"})
# Where a result lists its hits: at its top level, and in each `search.query` section.
_HIT_LISTS: Final = ("results", "hits")
_SECTIONS: Final = ("memory", "knowledge", "conversations", "tracker", "catalog")


def repeat_key(op: str, arguments: Mapping[str, Any]) -> str:
    """The key two calls of `op` share when they send the same request: a digest of the
    arguments as sent, after the dropped, forced and capped ones, with `query` and
    `question` casefolded and their whitespace collapsed, None values left out and a
    search's filters as it applies them (`search_filters`). Every filter, range, cursor
    and reply budget is in it. A page of a search's hits runs no search and reads what the
    reply that named it parked, so it is keyed by its handle alone; a blank `page` runs the
    search, so it is left out."""
    if handle := page_handle(arguments):
        sent: dict[str, Any] = {"page": handle}
    else:
        filters = SEARCH_FILTERS.get(op, ())
        sent = {
            k: " ".join(v.casefold().split()) if k in _FOLDED and isinstance(v, str) else v
            for k, v in arguments.items()
            if v is not None and k not in filters and k != "page"
        }
        sent |= search_filters(op, arguments)
    return _digest([op, sent])


def sent_key(op: str, arguments: Mapping[str, Any]) -> str:
    """The key of a call of `op` by its `arguments` exactly as sent, nothing folded or left
    out, and never a `repeat_key`: the key a call the op refused holds, since `repeat_key`
    folds values the op refuses (a blank `since`, a `date` it does not take) into the key
    of the call without them. Only an identical resend repeats the refusal; its correction
    is sent."""
    return _digest(["sent", op, dict(arguments)])


def widen_key(
    op: str, arguments: Mapping[str, Any], defaults: Mapping[str, Any]
) -> tuple[str, int] | None:
    """The key of the call without its width (`WIDEN_FIELDS`) and the width: the one the
    call names, else the one `op` runs a call naming none at (`defaults`, by field). None
    for a call of any other op and for a page."""
    if op not in WIDENABLE_OPS or page_handle(arguments):
        return None
    width = next(
        (v for f in WIDEN_FIELDS if type(v := arguments.get(f, defaults.get(f))) is int), None
    )
    if width is None:
        return None
    rest = {k: v for k, v in arguments.items() if k not in WIDEN_FIELDS}
    return repeat_key(op, rest), width


def hit_ids(result: Mapping[str, Any]) -> frozenset[str]:
    """The identity of each hit `result` returned, as `unseen` compares them."""
    return frozenset(i for hit in _hits(result) if (i := _identity(hit)))


def unseen(result: Mapping[str, Any], seen: frozenset[str]) -> tuple[dict[str, Any], int]:
    """`result` without the hits whose identity is in `seen`, and how many it left out."""
    removed = 0

    def kept(hits: list[Any]) -> list[Any]:
        nonlocal removed
        out = [h for h in hits if not (isinstance(h, Mapping) and _identity(h) in seen)]
        removed += len(hits) - len(out)
        return out

    out = dict(result)
    for name in _HIT_LISTS:
        if isinstance(hits := out.get(name), list):
            out[name] = kept(hits)
    for name in _SECTIONS:
        section = out.get(name)
        if isinstance(section, Mapping) and isinstance(hits := section.get("results"), list):
            out[name] = {**section, "results": kept(hits)}
    return out, removed


def _digest(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _hits(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    lists = [result.get(name) for name in _HIT_LISTS]
    lists += [s.get("results") for n in _SECTIONS if isinstance(s := result.get(n), Mapping)]
    return [h for hits in lists if isinstance(hits, list) for h in hits if isinstance(h, Mapping)]


def _identity(hit: Mapping[str, Any]) -> str:
    """A hit's identity: its `ref` (a `search.query` hit), else its memory key and
    version, else its document address, section and chunk; '' for none."""
    if ref := hit.get("ref"):
        return str(ref)
    if key := hit.get("memory_key") or hit.get("key"):
        return f"{key}@{hit.get('version')}"
    if uri := hit.get("source_uri"):
        return f"{uri}#{hit.get('section') or ''}#{hit.get('chunk_idx', '')}"
    return ""


__all__ = [
    "WIDENABLE_OPS",
    "WIDEN_FIELDS",
    "hit_ids",
    "repeat_key",
    "sent_key",
    "unseen",
    "widen_key",
]
