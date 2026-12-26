"""The parts of a composite read that a `live.query` result holds, as an answer's evidence.

A call of `<namespace>/composite/<name>` answers each part as its own op's answer
(`PART_OPS`) under the part's own receipt digest. A part that answered (`ok` or
`partial`) and kept its result is evidence: a search or fetch part as the read it ran, a
query or live part's rows under the cite marker its receipt digest gives. A part that
answered nothing (not found, skipped, refused, unavailable, cut off), or whose result the
reply budget left out, is none, so nothing of a part outside the asker's reach can
verify a citation. Pure: the receipts belong to the app layer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final

from server.knowledge.domain.composites import PART_OPS

# The statuses of a part whose result is evidence.
USABLE: Final = ("ok", "partial")
# The part kinds whose rows are cited by the part's own marker.
ROW_KINDS: Final = frozenset({"query", "live"})
# The part kinds read as the direct read they ran.
READ_KINDS: Final = frozenset({"search", "fetch"})
_HEX64: Final = re.compile(r"[0-9a-f]{64}")


def composite_calls(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The calls of one `live.query` result that ran a composite read: those carrying
    `composite` and a list of `parts`."""
    found = result.get("calls")
    return [
        c
        for c in (found if isinstance(found, list) else ())
        if isinstance(c, Mapping)
        and isinstance(c.get("composite"), Mapping)
        and isinstance(c.get("parts"), list)
    ]


def usable_parts(call: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The parts of a composite call that are evidence: of a known kind, answered `ok` or
    `partial`, with a result."""
    parts = call.get("parts")
    return [
        p
        for p in (parts if isinstance(parts, list) else ())
        if isinstance(p, Mapping)
        and p.get("kind") in PART_OPS
        and p.get("status") in USABLE
        and isinstance(p.get("result"), Mapping)
    ]


def part_op(part: Mapping[str, Any]) -> str:
    """The op a usable part ran."""
    return PART_OPS[part["kind"]]


def part_digest(part: Mapping[str, Any]) -> str:
    """The part's own receipt digest, lower-cased; "" when it has none or it is not 64
    hex digits."""
    value = part.get("receipt")
    if not isinstance(value, str):
        return ""
    value = value.lower()
    return value if _HEX64.fullmatch(value) else ""


def read_bodies(part: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """What a usable search or fetch part read, each as its op answers one direct read: a
    search part's result whole; a fetch part's result, or each document of a fetch of
    several (`items`), so each is matched as a read of one document is. A graph the fetch
    walked stays out of every body: a node it names was not read. [] for a part of
    another kind."""
    if part.get("kind") not in READ_KINDS:
        return []
    result = part["result"]
    items = result.get("items") if part["kind"] == "fetch" else None
    if isinstance(items, list):
        return [item for item in items if isinstance(item, Mapping)]
    return [{k: v for k, v in result.items() if k != "graph"}]


def row_calls(call: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each usable query or live part of a composite call that carries a receipt digest,
    shaped as a live call a citation names (`live_cites`): the composite's address as
    `op`, the part's id as `part`, its status, its digest as `receipt.digest`, its rows,
    their columns and constants, and what a citation of it shows: when the rows were read
    (`as_of`), the live source, whether they were cut, and the composite's approved
    digest as `operation_digest`. A part's digest covers its op, its id, its request and
    its result, so two parts never share one."""
    composite = call.get("composite")
    approved = composite.get("digest") if isinstance(composite, Mapping) else None
    out: list[dict[str, Any]] = []
    for part in usable_parts(call):
        if part["kind"] not in ROW_KINDS or not (digest := part_digest(part)):
            continue
        result = part["result"]
        rows = result.get("rows")
        count = result.get("row_count")
        if not isinstance(count, int):
            count = len(rows) if isinstance(rows, list) else 0
        out.append(
            {
                "id": call.get("id"),
                "op": call.get("op"),
                "part": part.get("id"),
                "status": part["status"],
                "receipt": {"digest": digest},
                "columns": result.get("columns"),
                "rows": rows,
                "constants": result.get("constants"),
                "row_count": count,
                "truncated": result.get("truncated") is True or bool(result.get("cut")),
                "as_of": result.get("as_of"),
                "source": result.get("source"),
                "operation_digest": approved if isinstance(approved, str) else None,
            }
        )
    return out


def mark_parts(call: Mapping[str, Any], cite_of: Callable[[str], str]) -> dict[str, Any]:
    """`call` with each usable query or live part given the `cite` marker `cite_of`
    answers for its digest; every other part as it is."""
    parts = call.get("parts")
    cited = {
        id(p): cite_of(digest)
        for p in usable_parts(call)
        if p["kind"] in ROW_KINDS and (digest := part_digest(p))
    }
    return {
        **call,
        "parts": [
            {**p, "cite": cited[id(p)]} if id(p) in cited else p
            for p in (parts if isinstance(parts, list) else ())
        ],
    }


def offered(cards: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The approved composite reads among catalogue `cards`, as served: each card of type
    `composite` whose view names the `live.query` call that runs it. The catalogue holds
    a card only for an approved version, in a namespace its reader reads."""
    return [
        card
        for card in cards
        if card.get("type") == "composite"
        and isinstance(view := card.get("composite"), Mapping)
        and isinstance(example := view.get("example"), Mapping)
        and isinstance(example.get("op"), str)
    ]


__all__ = [
    "READ_KINDS",
    "ROW_KINDS",
    "USABLE",
    "composite_calls",
    "mark_parts",
    "offered",
    "part_digest",
    "part_op",
    "read_bodies",
    "row_calls",
    "usable_parts",
]
