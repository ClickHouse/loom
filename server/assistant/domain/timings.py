"""The result a model reads holds nothing of the time its read took.

A read reports how long it ran: each leg of its coverage block, in milliseconds (`ms`) and,
for a vector read, as `tier` (`cold` once one of its statements took
`vector_cold_read_ms`), a memory search's fallback cascade (`fallback_elapsed_ms`), the
work ledger of a memory or code search (`retrieval_work`: the wall time of each stage and,
for a memory search, an event-loop lag sample) and each document set a statement read
(`resolve_ms`). Those values say why a read was slow and change from one call to the next,
more so under load. No answer is written from them, so the tool message leaves them out,
the ledger whole (why: docs/architecture/assistant.md#read-times). The receipt keeps the
whole result, whose leg times the answer's coverage reports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.memory.domain.prompt_fence import UNTRUSTED_KEYED_FIELDS

# Dropped wherever a result holds them, such as a memory search's keys inside
# `search.query`'s memory section. The other MCP clients' trimmed results drop both at
# every depth too.
_TIMED: Final = frozenset({"fallback_elapsed_ms", "retrieval_work"})
# What each leg of a coverage block says of the time it took.
_LEG_TIMES: Final = frozenset({"ms", "tier"})
# What each document set a statement read says of the time it took.
_DOC_SET_TIMES: Final = frozenset({"resolve_ms"})


def untimed(value: Any) -> Any:
    """`value`, a tool result or a part of one, without the time its read took, at any
    depth: `_TIMED`, `_LEG_TIMES` of each leg of a coverage block and `_DOC_SET_TIMES` of
    each document set. Every other value is kept, a key of the same name elsewhere too,
    such as a live row's `ms` column; JSON a writer shaped (a memory's value, a document's
    metadata and properties: `prompt_fence.UNTRUSTED_KEYED_FIELDS`), whose keys name
    nothing Loom serves, is kept whole. Pure: `value` is not changed."""
    if isinstance(value, list):
        return [untimed(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    out: dict[str, Any] = {}
    for key, inner in value.items():
        if key in _TIMED:
            continue
        if key in UNTRUSTED_KEYED_FIELDS:
            out[key] = inner
            continue
        if key == "coverage" and isinstance(inner, Mapping) and "legs" in inner:
            inner = {**inner, "legs": _each_without(inner["legs"], _LEG_TIMES)}
        elif key == "doc_sets":
            inner = _each_without(inner, _DOC_SET_TIMES)
        out[key] = untimed(inner)
    return out


def _each_without(items: Any, keys: frozenset[str]) -> Any:
    """Each mapping of the list `items` without `keys`; anything else as it is."""
    if not isinstance(items, list):
        return items
    return [
        {k: v for k, v in item.items() if k not in keys} if isinstance(item, Mapping) else item
        for item in items
    ]


__all__ = ["untimed"]
