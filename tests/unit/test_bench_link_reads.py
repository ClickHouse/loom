"""bench/link_reads.py: the seeded graph (its degrees, no self or repeated link, the same
graph for one seed), the link rows it inserts, every time in them aware UTC, and the
verdict against each arm's bar, judged on the p95's interval and withheld when the loop
fell short of its rate."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from bench import link_reads as lr
from bench.scale_load import LoopResult
from server.knowledge.store.item_links import LINK_COLUMNS


def test_the_graph_holds_hubs_and_small_nodes_with_no_self_or_repeated_link() -> None:
    links = list(lr.graph(2_000, 4, seed=3))
    degree = Counter(i for i, _ in links)
    assert len(set(links)) == len(links) and all(i != j for i, j in links)
    assert sum(1 for d in degree.values() if d >= 300) == 4
    assert all(2 <= d <= 12 for d in degree.values() if d < 300)
    assert list(lr.graph(2_000, 4, seed=3)) == links


def test_each_link_row_is_owned_by_its_from_document() -> None:
    (row,) = lr.link_rows("acme", ["a", "b"], iter([(3, 8)]))
    named = dict(zip(LINK_COLUMNS, row, strict=True))
    assert (named["namespace"], named["owner_uri"]) == ("b", lr.address(3))
    assert (named["from_address"], named["to_address"]) == (lr.address(3), lr.address(8))
    assert named["removed"] == 0 and named["authority"] == "strong"
    # Every time goes to the client aware: a naive one is sent as the host's local time.
    times = {c: v for c, v in named.items() if isinstance(v, datetime)}
    assert {"asserted_at", "valid_from", "valid_to", "removed_at"} <= set(times)
    assert all(v.tzinfo is UTC for v in times.values())
    assert named["valid_from"] == datetime(1970, 1, 1, tzinfo=UTC)


def _loop(started: int, scheduled: int = 200) -> LoopResult:
    return LoopResult(scheduled, started, scheduled - started, 20.0, 20.0, 1.0)


def test_the_verdict_judges_the_p95_s_interval_against_the_arm_s_bar() -> None:
    passed = lr.report("depth1", [100.0] * 199 + [250.0], 0, _loop(200))
    assert (passed.verdict, passed.p95_ms, passed.calls) == ("pass", 100.0, 200)
    assert lr.report("depth1", [100.0] * 180 + [400.0] * 20, 0, _loop(200)).verdict == "fail"
    # Too few answers to bound the p95's high end never pass, however fast.
    assert lr.report("depth1", [100.0] * 50, 0, _loop(50, 50)).verdict == "unresolved"
    failed = lr.report("walk", [100.0] * 199, 1, _loop(200))
    assert failed.verdict == "fail" and failed.reason == "1 of 200 calls failed"
    assert lr.report("walk", [], 0, _loop(0, 0)).verdict == "withheld"


def test_a_loop_short_of_its_rate_withholds_the_verdict() -> None:
    short = lr.report("walk", [100.0] * 150, 0, _loop(150))
    assert short.verdict == "withheld" and short.skipped == 50
    assert "below the scheduled" in short.reason
