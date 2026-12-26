"""The citable calls of a `live.query` result. A call that answered (`ok` or `partial`)
is cited by the first 12 hex digits of its own receipt digest, `[live:<12 hex>]`, which
the live plane computes over the operation, its bound parameters and the whole result: a
citation names what ran, never what the model asked for. A page read of a call's stored
result carries no receipt, and its rows are cited by that call's marker. A composite
call carries no receipt of its own: each query or live part that answered is cited by
its own receipt digest (`composite_parts.row_calls`). Pure: the receipts belong to the
app layer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.assistant.domain import composite_parts

# The hex digits of a receipt digest a citation writes: the grammar's minimum.
CITE_LEN: Final = 12
# The statuses of a call that answered; every other is a refusal of the call.
_ANSWERED: Final = ("ok", "partial")


def calls(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The per-call answers of one `live.query` result, in request order; [] when it has
    none."""
    found = result.get("calls")
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def cited_calls(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The calls a live citation may name in one `live.query` result: each call
    (`calls`), then each query or live part of its composite calls, shaped as a call
    (`composite_parts.row_calls`)."""
    parts = [
        row
        for call in composite_parts.composite_calls(result)
        for row in composite_parts.row_calls(call)
    ]
    return [*calls(result), *parts]


def digest(call: Mapping[str, Any]) -> str:
    """The call's own receipt digest, lower-cased; "" when the call has none or it is not
    64 hex digits."""
    receipt = call.get("receipt")
    return composite_parts.receipt_digest(
        receipt.get("digest") if isinstance(receipt, Mapping) else None
    )


def handle_id(call: Mapping[str, Any]) -> str:
    """The id of the handle that stores the rest of the call's result; "" when it has
    none."""
    handle = call.get("handle")
    value = handle.get("id") if isinstance(handle, Mapping) else None
    return value if isinstance(value, str) else ""


def succeeded(call: Mapping[str, Any]) -> bool:
    """Whether a citation may name the call: it answered (`ok` or `partial`, with rows or
    none) and carries a receipt digest, which an estimate, reading no rows, does not."""
    return call.get("status") in _ANSWERED and digest(call) != ""


def annotate(result: dict[str, Any], *, paged: str = "") -> dict[str, Any]:
    """`result` with each successful call given its `cite` marker, and each query or live
    part of a composite call that answered given its own. A page read of a stored result
    answers calls with no receipt: with `paged`, the marker of the call whose stored rows
    it read, each of them that answered takes that marker, as that call's digest covers
    every row it read, the stored ones included. Every other call is left as it is.
    `cite` is not part of the digest, which reads `receipt.digest` alone."""
    found = result.get("calls")
    if not isinstance(found, list):
        return result
    return {**result, "calls": [_marked(c, paged) for c in found]}


def _marked(call: Any, paged: str) -> Any:
    if not isinstance(call, dict) or call.get("status") not in _ANSWERED:
        return call
    if isinstance(call.get("composite"), Mapping):
        return _marked_parts(call)
    if own := digest(call):
        return {**call, "cite": _cite(own)}
    return {**call, "cite": paged} if paged else call


def _marked_parts(call: dict[str, Any]) -> dict[str, Any]:
    """A composite call with each usable query or live part that carries a receipt digest
    given its own marker; every other part as it is."""
    rows = {
        id(p): _cite(own)
        for p in composite_parts.usable_parts(call)
        if p["kind"] in composite_parts.ROW_KINDS and (own := composite_parts.part_digest(p))
    }
    if not rows:
        return call
    return {
        **call,
        "parts": [{**p, "cite": rows[id(p)]} if id(p) in rows else p for p in call["parts"]],
    }


def _cite(own: str) -> str:
    """The marker a citation of the call or part whose receipt digest is `own` writes."""
    return f"[live:{own[:CITE_LEN]}]"


def matches(
    receipt_calls: Sequence[Mapping[str, Any]], prefix: str
) -> dict[str, Mapping[str, Any]]:
    """The first successful call of each digest that starts with `prefix`, by digest: one
    entry is the call a citation names, none or several are no call. The same operation
    run again with the same parameters and rows has the same digest, so it is one entry."""
    found: dict[str, Mapping[str, Any]] = {}
    for c in receipt_calls:
        if succeeded(c) and (d := digest(c)).startswith(prefix):
            found.setdefault(d, c)
    return found
