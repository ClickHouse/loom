"""The citable calls of a `live.query` result. A call that answered rows is cited by the
first 12 hex digits of its own receipt digest, `[live:<12 hex>]`, which the live plane
computes over the operation, its bound parameters and the whole result: a citation names
what ran, never what the model asked for. Pure: the receipts belong to the app layer."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

# Every status a live call answers with (`server.live.api.models.CallStatus`).
LIVE_CALL_STATUSES: Final = (
    "ok",
    "partial",
    "cut_off",
    "rate_limited",
    "refused",
    "unavailable",
    "not_found",
    "skipped",
)
# The hex digits of a receipt digest a citation writes: the grammar's minimum.
CITE_LEN: Final = 12
_HEX64: Final = re.compile(r"[0-9a-f]{64}")


def calls(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The per-call answers of one `live.query` result, in request order; [] when it has
    none."""
    found = result.get("calls")
    return [c for c in found if isinstance(c, dict)] if isinstance(found, list) else []


def digest(call: Mapping[str, Any]) -> str:
    """The call's own receipt digest, lower-cased; "" when the call has none or it is not
    64 hex digits."""
    receipt = call.get("receipt")
    value = receipt.get("digest") if isinstance(receipt, Mapping) else None
    if not isinstance(value, str):
        return ""
    value = value.lower()
    return value if _HEX64.fullmatch(value) else ""


def succeeded(call: Mapping[str, Any]) -> bool:
    """Whether a citation may name the call: it answered rows (`ok` or `partial`) and
    carries a receipt digest."""
    return call.get("status") in ("ok", "partial") and digest(call) != ""


def annotate(result: dict[str, Any]) -> dict[str, Any]:
    """`result` with each successful call given its `cite` marker; every other call is
    left as it is. `cite` is not part of the digest, which reads `receipt.digest` alone."""
    found = result.get("calls")
    if not isinstance(found, list):
        return result
    cited = [
        {**c, "cite": f"[live:{digest(c)[:CITE_LEN]}]"}
        if isinstance(c, dict) and succeeded(c)
        else c
        for c in found
    ]
    return {**result, "calls": cited}


def find(receipt_calls: Sequence[Mapping[str, Any]], prefix: str) -> Mapping[str, Any] | None:
    """The one successful call whose digest starts with `prefix`; None when none or
    several do."""
    hits = [c for c in receipt_calls if succeeded(c) and digest(c).startswith(prefix)]
    return hits[0] if len(hits) == 1 else None
