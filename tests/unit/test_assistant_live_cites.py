"""A `live.query` call is cited by the start of its own receipt digest: only a call that
answered (`ok` or `partial`) and carries a receipt gets a `cite` marker, the marker adds a
bounded number of characters to the result, and a cited prefix finds one call or none."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from server.assistant.domain import live_cites


def receipt_digest(op: str, rows: list[dict[str, Any]]) -> str:
    """A receipt digest as the live plane writes one: 64 lower-case hex digits."""
    return hashlib.sha256(json.dumps([op, rows], sort_keys=True).encode()).hexdigest()


def call(status: str = "ok", *, op: str = "acme-handbook/tickets/status", **extra: Any) -> dict:
    rows = [{"ticket": "T-1", "state": "open"}]
    out: dict[str, Any] = {"id": "c1", "op": op, "status": status, "rows": rows, "row_count": 1}
    if status in ("ok", "partial"):
        out["receipt"] = {"digest": receipt_digest(op, rows)}
    return {**out, **extra}


@pytest.mark.parametrize(
    ("receipt", "digest"),
    [
        ({"digest": "AB" * 32}, "ab" * 32),
        (None, ""),
        ({}, ""),
        ({"digest": "zz" * 32}, ""),
        ({"digest": "ab" * 31}, ""),
        ({"digest": 7}, ""),
        ("ab" * 32, ""),
    ],
)
def test_a_digest_is_the_call_s_receipt_digest_lower_cased_else_none(
    receipt: Any, digest: str
) -> None:
    assert live_cites.digest({"receipt": receipt}) == digest


def test_only_a_call_that_answered_with_a_receipt_is_cited() -> None:
    ok, partial = call(), call("partial", op="acme-handbook/tickets/open")
    # An answer of no rows is cited too: the citation says the operation found none.
    empty = call(op="acme-handbook/tickets/closed", rows=[], row_count=0)
    unreceipted, limited = call(receipt=None), call("rate_limited")
    result = {"request_id": "r", "calls": [ok, partial, empty, unreceipted, limited]}
    marked = live_cites.calls(live_cites.annotate(result))
    assert [c.get("cite") for c in marked] == [
        f"[live:{ok['receipt']['digest'][:12]}]",
        f"[live:{partial['receipt']['digest'][:12]}]",
        f"[live:{empty['receipt']['digest'][:12]}]",
        None,
        None,
    ]
    # The marks leave the receipt and the caller's result as they were.
    assert [live_cites.digest(c) for c in marked] == [live_cites.digest(c) for c in result["calls"]]
    assert all("cite" not in c for c in result["calls"])


def test_a_result_without_calls_is_left_as_it_is() -> None:
    result = {"error": {"code": "RATE_LIMITED", "message": "m"}}
    assert live_cites.annotate(result) is result
    assert live_cites.calls(result) == [] and live_cites.calls({"calls": "x"}) == []


def test_the_marks_add_at_most_31_characters_per_call() -> None:
    calls = [call(op=f"acme-handbook/tickets/op{i}") for i in range(10)]
    result = {"request_id": "r", "calls": calls}
    added = len(json.dumps(live_cites.annotate(result))) - len(json.dumps(result))
    assert 0 < added <= 31 * len(calls)


def test_a_prefix_finds_the_one_call_it_starts_and_no_shared_or_refused_one() -> None:
    first, second = call(), call(op="acme-handbook/tickets/open")
    pool = [first, second, call("rate_limited")]
    assert live_cites.find(pool, live_cites.digest(first)[:12]) is first
    shared = {"digest": live_cites.digest(first)[:12] + "0" * 52}
    twin = {**call(op="acme-handbook/tickets/other"), "receipt": shared}
    assert live_cites.find([*pool, twin], live_cites.digest(first)[:12]) is None
    assert live_cites.find(pool, "f" * 12) is None
    limited = {**call("rate_limited"), "receipt": {"digest": "c" * 64}}
    assert live_cites.find([limited], "c" * 12) is None
