"""A turn's failures short of its end: a document that fails alone and the reason it is
counted under, the outage that ends a turn, the cursor a turn keeps on a page whose
document may read at the next pass, and the upstream's rate limit, which ends the turn
and commits nothing of the page it met."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from loom_source_worker import sync
from loom_source_worker.sync import CONSECUTIVE_TRANSIENT_MAX, SyncLimits, TurnReport
from loom_source_worker.sync_types import ReaderError
from mapped_fakes import (
    Caller,
    PageTools,
    errored,
    structured,
    tool_call,
    tool_mapping,
    tool_reader,
)
from test_sync_budget import _Shares, _Slow
from test_sync_budget import _turn as _paced_turn
from test_sync_engine import HOLD_PASSES, _Backend, _Clock, _Server, _turn, _Upstream

# The answer a fetch of a removed document gets.
_GONE = {"is_error": True, "text_prefix": "Not found"}
# Uploads enough for one turn to read the hundred documents through.
_WHOLE = SyncLimits(documents_per_turn=200)


def _hundred() -> _Upstream:
    """A hundred documents, ten a page, one of which, `doc-037`, times out."""
    upstream = _Upstream({f"doc-{n:03d}": f"text {n}" for n in range(100)}, page_size=10)
    upstream.fails = {"doc-037": "timeout"}
    return upstream


def _ended(report: TurnReport) -> tuple[str, str, bool, int, int, dict[str, int]]:
    counts = report.counts
    return (
        report.listing,
        report.error,
        report.held,
        counts["uploaded"],
        counts["failed"],
        report.failed_reasons,
    )


async def test_a_document_that_times_out_costs_itself_and_holds_the_cursor_three_passes() -> None:
    """Fails when a fetch past its own deadline ends the turn, when the other documents
    of its page are not written, when the page's cursor is committed while the claim
    lets the turn keep it, when it is kept past the passes the claim allows, or when the
    document is not counted failed under `timeout` on every commit of a turn that met
    it."""
    server, upstream = _Server(), _hundred()
    server.hold_left = HOLD_PASSES
    reports = [await _turn(server, upstream, limits=_WHOLE) for _ in range(4)]

    timed_out = {"timeout": 1}
    assert [_ended(report) for report in reports] == [
        ("partial", "", True, 39, 1, timed_out),
        ("partial", "", True, 0, 1, timed_out),
        ("partial", "", True, 0, 1, timed_out),
        ("complete", "", False, 60, 1, timed_out),
    ]
    # Each held turn listed again the page the failure was on, and the last went on.
    assert upstream.started == [None, "30", "30", "30"]
    assert server.checkpoint == "100" and server.hold_left == HOLD_PASSES
    assert len(server.copies) == 99 and "doc-037" not in server.copies
    assert max(server.writes.values()) == 1
    commits = server.commits
    assert [commit.get("held", False) for commit in commits if commit["done"]] == [
        True,
        True,
        True,
        False,
    ]
    assert all(commit["failed_reasons"] == timed_out for commit in commits[3:])


async def test_a_server_that_names_no_hold_has_the_cursor_move_on() -> None:
    """Fails when a turn keeps its cursor on a claim that names no passes, as a server
    one release behind sends, or when it sends `held` to such a server."""
    server, upstream = _Server(), _hundred()
    report = await _turn(server, upstream, limits=_WHOLE)
    assert _ended(report) == ("complete", "", False, 99, 1, {"timeout": 1})
    assert server.checkpoint == "100"
    assert not any("held" in commit for commit in server.commits)


async def test_the_turns_last_page_held_commits_its_removals_and_not_its_cursor() -> None:
    """Fails when a held page drops the removals its listing reported, or moves the
    cursor past the document that may read at the next pass."""
    server = _Server()
    server.hold_left = HOLD_PASSES
    upstream = _Upstream({"a": "text a", "b": "text b", "c": "text c"}, page_size=10)
    upstream.fails = {"b": "upstream_unavailable"}
    upstream.listed_gone = ["old"]
    server.hold("old", "r1", "text old")
    report = await _turn(server, upstream)
    assert _ended(report) == ("partial", "", True, 2, 1, {"upstream_unavailable": 1})
    assert server.observed() == [("old", "gone")] and server.checkpoint == ""


async def test_transient_failures_in_a_row_end_the_turn_and_its_page_uncommitted() -> None:
    """Fails when the turn reads on through an outage of the upstream, when it commits
    the page the outage was on, removals included, or when a fetch that reads between
    two failures does not start the count again."""
    documents = {key: "text " + key for key in "abcdefgh"}
    server, upstream = _Server(), _Upstream(documents, page_size=10)
    upstream.fails = dict.fromkeys("abc", "upstream_unavailable")
    upstream.listed_gone = ["old"]
    server.hold("old", "r1", "text old")
    report = await _turn(server, upstream)
    ran = {"upstream_unavailable": CONSECUTIVE_TRANSIENT_MAX}
    assert _ended(report) == ("partial", "upstream_unavailable", False, 0, 3, ran)
    assert upstream.fetched == ["a", "b", "c"]
    assert server.observed() == [] and server.checkpoint == "" and "old" in server.copies
    assert server.commits[-1]["failed_reasons"] == ran

    server, upstream = _Server(), _Upstream(documents, page_size=10)
    upstream.fails = {"a": "timeout", "b": "upstream_unavailable", "d": "timeout", "e": "timeout"}
    report = await _turn(server, upstream)
    mixed = {"timeout": 3, "upstream_unavailable": 1}
    assert _ended(report) == ("complete", "", False, 4, 4, mixed)


async def test_a_timeout_at_the_turns_deadline_still_ends_the_turn() -> None:
    """Fails when a fetch cut by the turn's own deadline counts one document and reads
    on: the turn is out of time, not the document."""
    clock = _Clock()
    server, upstream = _Server(), _Upstream({key: "text " + key for key in "abc"})
    server.hold_left = HOLD_PASSES
    upstream.clock, upstream.fetch_s = clock, 10_000.0
    upstream.fails = {"a": "timeout"}
    report = await _turn(server, upstream, clock=clock)
    assert (report.error, report.held, report.failed_reasons) == ("timeout", False, {})


async def test_a_failed_follow_up_is_counted_apart_and_proves_nothing() -> None:
    """Fails when a follow-up's failure is counted under the code of the call, read as a
    denial of the document, or makes the turn ask whether the document was removed."""
    raw = tool_mapping()
    raw["denied"] = {"is_error": True, "text_prefix": "Forbidden"}
    raw["removed"] = {"mode": "fetch_not_found", "not_found": _GONE}
    raw["fetch"]["follow_ups"] = [
        {"name": "comments", "call": tool_call("comments", id={"$value": "document_id"})},
    ]
    pages = PageTools(["one", "two"])
    pages.answers["comments"] = lambda arguments: errored("Forbidden")
    caller = Caller(pages)
    server = _Server()
    server.proven = ["listing", sync.REMOVAL_EVIDENCE]
    server.hold("one", "r0", "Text one.")
    report = await _turn(server, _Backend(tool_reader(caller, raw)))
    assert _ended(report) == ("complete", "", False, 0, 2, {sync.FOLLOW_UP_FAILED: 2})
    assert server.observed() == []
    assert [arguments for name, arguments in caller.calls if name == "get"] == [
        {"id": "one"},
        {"id": "two"},
    ]
    assert "one" in server.copies and "two" not in server.copies


def _with_comments(ids: list[str], failing: set[str]) -> tuple[dict[str, Any], Caller]:
    """A mapping whose fetch has a `comments` follow-up, over a server that lists `ids`
    and answers that follow-up with `upstream_unavailable` for each of `failing`."""
    raw = tool_mapping()
    raw["fetch"]["follow_ups"] = [
        {"name": "comments", "call": tool_call("comments", id={"$value": "document_id"})},
    ]

    def comments(arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments["id"] in failing:
            raise ReaderError("upstream_unavailable")
        return structured({"data": []})

    pages = PageTools(ids)
    pages.answers["comments"] = comments
    return raw, Caller(pages)


async def test_a_follow_ups_outage_holds_the_cursor_and_counts_in_a_row() -> None:
    """Fails when a follow-up's `upstream_unavailable` does not keep the cursor as its
    fetch's would, is left out of the failures in a row that end the turn, or is counted
    under another reason than `follow_up_failed`."""
    raw, caller = _with_comments(["one", "two"], {"one"})
    server = _Server()
    server.hold_left = HOLD_PASSES
    report = await _turn(server, _Backend(tool_reader(caller, raw)))
    assert _ended(report) == ("partial", "", True, 1, 1, {sync.FOLLOW_UP_FAILED: 1})
    assert server.checkpoint == ""

    ids = ["d1", "d2", "d3", "d4"]
    raw, caller = _with_comments(ids, set(ids))
    report = await _turn(_Server(), _Backend(tool_reader(caller, raw)))
    ran = {sync.FOLLOW_UP_FAILED: CONSECUTIVE_TRANSIENT_MAX}
    assert _ended(report) == ("partial", "upstream_unavailable", False, 0, 3, ran)
    assert caller.tools_called().count("comments") == CONSECUTIVE_TRANSIENT_MAX


@pytest.mark.parametrize("code", sorted(sync.TRANSIENT))
async def test_a_transient_failure_never_retires_a_copy(code: str) -> None:
    """Fails when a fetch that failed for a reason the next pass may not meet makes the
    turn ask whether the document was removed, or retires its copy, on a reader whose
    removals the claim names proven."""
    server = _Server()
    server.proven = ["listing", sync.REMOVAL_EVIDENCE]
    upstream = _Upstream({"a": "text a", "b": "text b"})
    upstream.removal_needs_proof = True
    upstream.fails, upstream.gone = {"a": code}, {"a"}
    server.hold("a", "r0", "text old")
    report = await _turn(server, upstream)
    assert (report.counts["failed"], report.failed_reasons) == (1, {code: 1})
    assert upstream.asked == [] and server.observed() == [] and "a" in server.copies


Answer = Callable[[dict[str, Any]], dict[str, Any]]


def _then_limited(answer: Answer) -> Answer:
    """`answer` to a tool's first call, and the upstream's rate limit to each after it."""
    calls = 0

    def answered(arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ReaderError("rate_limited")
        return answer(arguments)

    return answered


@pytest.mark.parametrize("limited", ["get", "list"])
async def test_a_rate_limit_met_by_a_removal_check_ends_the_turn(limited: str) -> None:
    """Fails when the upstream's rate limit at the mapped reader's removal check, at its
    second read of the document (`get`) or at the listing that shows the scope still
    answers (`list`), reads as a removal it cannot tell and the turn reads on, or when
    the turn commits a removal, a failed document or the cursor of the page it met."""
    raw = tool_mapping()
    raw["removed"] = {"mode": "fetch_not_found", "not_found": _GONE}
    upstream, pages = PageTools(["d1", "d2", "d3"]), PageTools([])
    pages.answers["get"] = lambda arguments: errored("Not found")
    pages.answers["list"] = lambda arguments: upstream("list", arguments)
    pages.answers[limited] = _then_limited(pages.answers[limited])
    server = _Server()
    server.proven = ["listing", sync.REMOVAL_EVIDENCE]
    server.hold("d1", "r0", "Text d1.")
    report = await _turn(server, _Backend(tool_reader(Caller(pages), raw)))
    assert (report.error, report.counts["failed"], report.failed_reasons) == (
        "rate_limited",
        0,
        {},
    )
    assert server.observed() == [] and "d1" in server.copies and server.checkpoint == ""


async def test_a_rate_limit_ends_the_turn_and_commits_nothing_of_its_page() -> None:
    """Fails when a turn reads on after the upstream's rate limit, when it commits the
    removals or the cursor of the page the limit met, when it counts the limit as a
    failed document or keeps its cursor for it, or when the upstream's answer does not
    reach the last commit."""
    clock = _Clock()
    server = _Shares(clock)
    server.hold_left = HOLD_PASSES
    upstream = _Slow({f"doc-{n:02d}": f"text {n}" for n in range(10)}, clock, fetch_s=0.0)
    upstream.throttled = {"doc-02"}
    upstream.throttle_headers = {"Retry-After": "120"}
    upstream.listed_gone = ["old"]
    server.hold("old", "r1", "text old")
    report = await _paced_turn(server, upstream, clock)

    assert (report.error, report.held, report.failed_reasons) == ("rate_limited", False, {})
    assert report.counts["failed"] == 0
    assert len(upstream.fetched_at) == 3 and upstream.fetched == ["doc-00", "doc-01"]
    assert server.observed() == [] and "old" in server.copies
    assert server.checkpoint == "" and server.hold_left == HOLD_PASSES
    last: dict[str, Any] = server.sent("commit")[-1]
    assert last["done"] and "held" not in last
    assert last["rate_limit_answers"] == [{"status": 429, "headers": {"retry-after": "120"}}]
