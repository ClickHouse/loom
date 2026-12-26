"""A `live.query` call is cited by the start of its own receipt digest: only a call that
answered (`ok` or `partial`) and carries a receipt gets a `cite` marker, a page read's
calls that answered take the marker of the call whose stored rows they read, the marker
adds a bounded number of characters to the result, and a cited prefix matches the
distinct digests that start with it, the same call run twice being one."""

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


def test_a_page_read_s_calls_that_answered_take_the_marker_of_the_call_they_read() -> None:
    stored = "[live:" + "a" * 12 + "]"
    page = {"id": "handle", "op": "acme-handbook/tickets/status", "status": "ok", "rows": []}
    skipped = {**page, "status": "skipped", "reason": "budget"}
    # A call with a receipt of its own keeps its own marker.
    own = call()
    result = {"request_id": "r", "calls": [page, skipped, own]}
    marked = live_cites.calls(live_cites.annotate(result, paged=stored))
    assert [c.get("cite") for c in marked] == [
        stored,
        None,
        f"[live:{live_cites.digest(own)[:12]}]",
    ]
    # The marker names no call a citation verifies against: that is the call it read.
    assert not live_cites.succeeded(marked[0])
    # Without the call it read, a page's calls take no marker.
    assert "cite" not in live_cites.calls(live_cites.annotate(result))[0]


@pytest.mark.parametrize(
    ("handle", "found"),
    [({"id": "lh_1", "expires_at": "x"}, "lh_1"), (None, ""), ({}, ""), ({"id": 7}, ""), ("h", "")],
)
def test_a_handle_id_is_that_of_the_handle_storing_the_call_s_rest(handle: Any, found: str) -> None:
    assert live_cites.handle_id({"handle": handle}) == found


def test_a_result_without_calls_is_left_as_it_is() -> None:
    result = {"error": {"code": "RATE_LIMITED", "message": "m"}}
    assert live_cites.annotate(result) is result
    assert live_cites.calls(result) == [] and live_cites.calls({"calls": "x"}) == []


def test_the_marks_add_at_most_31_characters_per_call() -> None:
    calls = [call(op=f"acme-handbook/tickets/op{i}") for i in range(10)]
    result = {"request_id": "r", "calls": calls}
    added = len(json.dumps(live_cites.annotate(result))) - len(json.dumps(result))
    assert 0 < added <= 31 * len(calls)


def test_a_prefix_matches_the_digests_it_starts_and_no_refused_call() -> None:
    first, second = call(), call(op="acme-handbook/tickets/open")
    pool = [first, second, call("rate_limited")]
    prefix = live_cites.digest(first)[:12]
    assert live_cites.matches(pool, prefix) == {live_cites.digest(first): first}
    shared = {"digest": prefix + "0" * 52}
    twin = {**call(op="acme-handbook/tickets/other"), "receipt": shared}
    # Two digests under one prefix: the citation names no one call.
    assert len(live_cites.matches([*pool, twin], prefix)) == 2
    assert live_cites.matches(pool, "f" * 12) == {}
    limited = {**call("rate_limited"), "receipt": {"digest": "c" * 64}}
    assert live_cites.matches([limited], "c" * 12) == {}


def test_the_same_call_run_twice_is_one_digest_and_the_first_call_is_kept() -> None:
    # The same operation, parameters and rows, read again later: the same receipt digest.
    first, again = call(as_of="2026-03-02T09:30:00Z"), call(as_of="2026-03-02T09:31:00Z")
    found = live_cites.matches([first, again], live_cites.digest(first)[:12])
    assert list(found.values()) == [first]
