"""The observed and recheck arms of the documents load test
(`bench/documents_scale_observed.py`), the bench upstream they serve (`bench/notion_upstream.py`)
and the people and arm helpers they share (`bench/documents_scale_arms.py`): the workload, the
judging, the statements, the setup steps, the people's sign-in and the server's own readers on
the upstream. No server, no store, no spend: requests go to a fake transport or to the
upstream's app in process."""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import json
import shlex
import socket
import time
import urllib.parse
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest

from bench import documents_scale as ds
from bench import documents_scale_arms as arms
from bench import documents_scale_observed as dso
from bench import notion_upstream as nu
from bench.scale_load import _pct
from server.clients import connected_oauth, notion, upstream_draw
from server.settings import settings
from tests.integration import _fake_idp
from tests.integration._fake_idp import FakeIdP

ROOT = Path(__file__).resolve().parents[2]
SMALL: dict[str, Any] = {"presenters": 400, "items": 20_000, "access_sets": 40, "team_size": 20}
BASE = "http://bench"


def _w(**kw: Any) -> dso.ObservedWorkload:
    return dso.ObservedWorkload(**{**SMALL, **kw})


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.column_names = tuple(rows[0]) if rows else ()
        self.result_rows = [tuple(r.values()) for r in rows]


class _CH:
    """The bench's ClickHouse client: each statement answered by the first route whose
    needle it holds, every statement recorded."""

    def __init__(self, *routes: tuple[str, Any]) -> None:
        self.routes = list(routes)
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        self.asked.append((sql, parameters or {}))
        for needle, rows in self.routes:
            if needle in sql:
                return _Result(rows() if callable(rows) else rows)
        raise AssertionError(f"no route for {sql}")


@dataclass
class _Run:
    """An `ArmRun` over a fake transport."""

    transport: httpx.AsyncBaseTransport | None = None
    ch: Any = None
    idp: Any = None
    held: dict[str, Any] = field(default_factory=dict)
    org: str = ds.ORG
    base_url: str = BASE
    admin: dict[str, str] = field(default_factory=lambda: {"Authorization": "Bearer admin"})
    windows: list[str] = field(default_factory=list)

    def entry_rate(self, entry: str) -> float:
        return 0.0

    async def mix_window(self, name: str, seconds: float, extra: Any) -> Any:
        self.windows.append(name)
        return arms.MixWindow(name, {"verdict": {"verdict": "pass"}}), await extra()


@dataclass
class _Sent:
    method: str
    path: str
    body: dict[str, Any]
    headers: dict[str, str]


def _transport(answer: Any, seen: list[_Sent]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content or b"{}")
        except ValueError:
            body = {}
        seen.append(_Sent(request.method, request.url.path, body, dict(request.headers)))
        return answer(request, body)

    return httpx.MockTransport(handle)


def _ok(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={})


# --- the workload -------------------------------------------------------------------------


def test_the_workload_is_one_per_seed_and_holds_exactly_its_access_sets() -> None:
    a, b, other = _w(), _w(), _w(seed=2)
    picks = range(0, a.presenters, 37)
    assert [list(a.listing(p))[:40] for p in picks] == [list(b.listing(p))[:40] for p in picks]
    assert [list(a.listing(p))[:40] for p in picks] != [list(other.listing(p))[:40] for p in picks]
    assert len(set(a._sets)) == a.access_sets == len(set(a._item_set))
    assert a.sampled() == b.sampled()
    readers, late = a.sampled()
    assert len(readers) == len(late) == dso.SAMPLED // 2
    assert {a.team(p) for p in [*readers, *late]} == set(range(a.teams))
    for p in (0, 133, 399, readers[0], late[0]):
        listed = set(a.listing(p))
        for item in range(0, a.items, 97):
            assert (p in a.set_of(item)) == (item in listed) == a.lists(p, item)


def test_a_change_moves_fifty_items_out_and_fifty_in_for_each_changed_presenter() -> None:
    w = _w()
    changed = w.with_changes(2)
    readers, late = w.sampled()
    assert len(changed.touched) == dso.CHANGED and not set(changed.touched) & {*readers, *late}
    moved: set[int] = set()
    for p in changed.touched:
        before, after = set(w.listing(p)), set(changed.listing(p))
        assert len(before - after) == len(after - before) == dso.CHANGE_ITEMS
        moved |= before ^ after
    assert changed.changed_items == len(moved)
    assert all(w.set_of(i) != changed.set_of(i) for i in moved)
    still = [i for i in range(0, w.items, 53) if i not in moved]
    assert all(w.set_of(i) == changed.set_of(i) for i in still)
    untouched = next(p for p in range(w.presenters) if p not in changed.touched)
    assert list(w.listing(untouched)) == list(changed.listing(untouched))


def test_every_listing_holds_only_the_first_items_of_its_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dso, "LISTING_SAMPLE_MAX", 30)
    w = _w()
    for p in (0, w.sampled()[0][0], w.sampled()[1][0]):
        t = w.team(p)
        full = sorted(i for i in range(w.items) if t in w._sets[w._item_set[i]])
        assert list(w.listing(p)) == full[:30]
        beyond = full[30]
        assert not w.lists(p, beyond) and p not in w.set_of(beyond)
        assert w.listing_page(p, full[28], 100) == [full[29]]


def test_the_stored_items_and_sets_are_those_of_two_presenting_listers_or_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for most in (10_000, 30):
        monkeypatch.setattr(dso, "LISTING_SAMPLE_MAX", most)
        for w in (_w(), _w().with_changes(2)) if most > 30 else (_w(),):
            presenting = dso.presenting(w)
            listers = [w.set_of(i) & presenting for i in range(w.items)]
            assert w.stored_items(presenting) == sum(len(s) >= 2 for s in listers)
            assert w.stored_sets(presenting) == len({s for s in listers if len(s) >= 2})


def test_the_stored_sets_count_only_presenting_people_and_two_listers_or_more() -> None:
    w = dso.ObservedWorkload(100, 10, 3, team_size=50)
    team0 = set(range(50))
    assert w.stored_sets(set(range(100))) == 3
    assert w.stored_sets(team0) == 1  # the all-presenters set is team 0's then
    assert w.stored_sets(team0 | {50}) == 2  # team 1's set has one lister: held back
    assert w.stored_sets(team0 | {50, 51}) == 3


def test_a_workload_the_arms_cannot_run_on_is_refused() -> None:
    with pytest.raises(ValueError, match="sampled presenters"):
        dso.ObservedWorkload(50, 100, 3)
    with pytest.raises(ValueError, match="access sets"):
        dso.ObservedWorkload(400, 100, 5, team_size=20)
    with pytest.raises(ValueError, match="cannot fill"):
        dso.ObservedWorkload(400, 30, 40, team_size=20)


def test_a_workload_that_cannot_make_its_changes_is_withheld_before_the_base_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The changes are drawn as the changed workload is built, so the run's workload is
    refused when it cannot make them, and the arms are withheld before anything is
    written, not when the bench upstream first reads a changed listing."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3_600)
    # 200 presenters make 4 teams of 25 unsampled each, and the smallest team sets of
    # 500 items hold fewer than 50.
    w = dso.ObservedWorkload(200, 500, 8)
    with pytest.raises(ValueError, match="unsampled presenters"):
        w.changed()
    args = _args(observed_presenters=200, observed_items=500, observed_access_sets=8)
    with pytest.raises(ValueError, match="unsampled presenters"):
        dso.workload_for(args, 200)
    assert dso.describe(args).endswith(" are needed to change: withheld")
    run = _Run()
    with dso.serve(run, args) as why:
        assert why.startswith("the observed workload cannot be built: ")
        assert dso.NAME not in run.held


def test_the_documented_dry_run_flags_make_their_changes_and_fit_the_rate_model() -> None:
    """The flags of every dry run docs/benchmarks/running.md shows for the observed setup
    build a workload that can make the changed pass's changes, which the deployment's
    rate model lists at the default cadence and sync settings."""
    from bench import documents_scale_load as dsl

    doc = (ROOT / "docs" / "benchmarks" / "running.md").read_text(encoding="utf-8")
    lines = [x for x in doc.splitlines() if x.lstrip().startswith("--observed-presenters")]
    assert lines
    argv = ["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "1"]
    for line in lines:
        args = dsl.parser().parse_args([*argv, *shlex.split(line.rstrip(" \\"))])
        w = dso.workload_for(args, args.observed_presenters)
        assert len(w.changed().touched) == dso.CHANGED
        fits, figures = dso.listing_fit(w, args.observed_cadence_s)
        assert fits, figures
        assert not dso.describe(args).endswith(": withheld")


def test_a_presenter_credential_maps_back_and_no_other_does() -> None:
    w = _w()
    assert w.presenter_of(w.credential(7)) == 7
    assert w.email(7) == "obs-7@example.com"
    for other in (dso.INTEGRATION_TOKEN, "bench-presenter-07", "bench-presenter-400", "x"):
        assert w.presenter_of(other) is None
    assert notion.valid_token(w.credential(0)) and notion.valid_token(dso.INTEGRATION_TOKEN)


def test_the_page_read_times_are_drawn_from_their_distribution() -> None:
    w = _w()
    times = [w.latency_ms(i) for i in range(5_000)]
    assert set(times) == {40, 400} and 0.03 < times.count(400) / len(times) < 0.09
    # No read is past the distribution's own p95: every recheck pair is in scope.
    assert max(dso.LOOKUP_MS) == _pct(list(dso.LOOKUP_MS), 0.95)


def test_an_item_title_is_the_first_line_of_its_text_and_its_query() -> None:
    for item in (0, 7, 12_345):
        title = dso.item_title(1, item)
        assert dso.item_text(1, item).split("\n")[0] == title == dso.item_query(1, item)
        assert title.endswith(f"obs{item:07d}")


# --- judging ------------------------------------------------------------------------------


def test_the_pass_ends_when_no_presenting_person_is_listed_before_t0() -> None:
    rows = [
        {"person": "a", "state": "presenting", "listed_ms": 500},
        {"person": "b", "state": "waiting", "listed_ms": 0},
        {"person": "c", "state": "stopped", "listed_ms": 0},
        {"person": "d", "state": "presenting", "listed_ms": 2_000},
    ]
    assert dso.pending(rows, 1_000) == 1
    assert dso.pass_seconds([(160.0, 3), (220.0, 0)], 100.0) == 120.0
    assert dso.pass_seconds([(160.0, 3)], 100.0) is None
    snapshot = {"a": "p1", "d": "p1"}
    later = [
        {"person": "a", "state": "presenting", "complete_pass": "p2"},
        {"person": "d", "state": "stopped", "complete_pass": "p1"},
    ]
    assert dso.passed(snapshot, later)
    assert not dso.passed(snapshot, [{**later[0], "complete_pass": "p1"}, later[1]])


async def test_a_pass_past_the_cadence_is_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    monkeypatch.setattr(dso, "SPEND_BOOKED_S", 0.125)
    clock = iter([1_100.0, 4_800.0, 4_800.0])
    ended = [{"person": "a", "state": "presenting", "listed_ms": 4_700_000}]
    states = iter([[{"person": "a", "state": "presenting", "listed_ms": 0}], ended])
    read_at: dict[str, float] = {}

    def presenters() -> list[dict[str, Any]]:
        read_at["pass"] = time.monotonic()
        return next(states)

    def spend() -> list[dict[str, Any]]:
        read_at["spend"] = time.monotonic()
        return [{"usd": 0.25}]

    ch = _CH(("knowledge_source_presenters", presenters), ("agent_events_private", spend))
    held = _held(_w())
    held.cadence_s, held.mirror = 3_600, "mirror-of-obs"
    run = _Run(ch=ch)
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 60, now=lambda: next(clock))
    assert await obs.first_pass(1_000.0) == ended  # the rows the next pass counts from
    assert obs.result.measured["pass_s"] == 3_800.0
    assert obs.result.measured["pending_by_minute"] == [1, 0]
    assert obs.result.measured["spend_usd"] == 0.25
    assert obs.result.misses == ["pass 3800.0 s > cadence 3600 s"]
    assert obs.result.unresolved == []
    # The listing turns' spend is read from the mirror's private ledger, by source, up to
    # `SPEND_BOOKED_S` past the pass's end and only once that has passed.
    [(sql, params)] = [(s, p) for s, p in ch.asked if "agent_events_private" in s]
    assert params["mirror"] == "mirror-of-obs" and params["id"] == "s1"
    assert params["op"] == "worker.knowledge_source_sync" and "args['source_id']" in sql
    assert (params["s"], params["u"]) == (1_000_000, 4_800_125)
    assert read_at["spend"] - read_at["pass"] >= 0.1


async def test_the_next_pass_counts_from_the_rows_the_last_pass_ended_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A presenter listed again between the end of a pass and the wait for the next one
    counts toward it: the wait reads the rows the pass ended on, not rows read later."""
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    w = _w()
    held = _held(w, signed_in=True)
    p = next(p for p in range(w.presenters) if p not in held.late)
    row = {"person": f"sub-{p}", "state": "presenting"}
    ended = [{**row, "complete_pass": "p1", "listed_ms": 1_000}]
    later = [{**row, "complete_pass": "p2", "listed_ms": 2_000}]
    run = _Run(ch=_CH(("knowledge_source_presenters", later)))
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 0.05)
    assert await obs.next_pass("second-pass", ended) == 2_000
    assert await obs.next_pass("second-pass") is None  # counted from `later`: never passed


async def test_a_pass_the_upstream_was_busy_through_is_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    clock = iter([1_100.0, 1_160.0])
    ch = _CH(("knowledge_source_presenters", []), ("agent_events_private", [{"usd": None}]))
    held = _held(_w())
    busy = iter([0.0, 60.0])
    held.upstream.busy_s = lambda: next(busy)  # type: ignore[method-assign]
    run = _Run(ch=ch)
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 60, now=lambda: next(clock))
    await obs.first_pass(1_000.0)
    assert obs.result.measured["upstream"]["busy_share"] == 0.6
    assert obs.result.unresolved == [
        "the bench upstream spent 60% of the pass rendering listing pages: it, not the "
        "server, may set the pass time"
    ]


def test_a_presenter_is_due_a_cadence_after_their_last_complete_or_failed_listing() -> None:
    rows = [
        {"person": "a", "state": "presenting", "listed_ms": 5_000, "failed_ms": 0},
        {"person": "b", "state": "presenting", "listed_ms": 2_000, "failed_ms": 7_000},
        {"person": "c", "state": "waiting", "listed_ms": 1_000, "failed_ms": 0},
        {"person": "late", "state": "presenting", "listed_ms": 1_000, "failed_ms": 0},
    ]
    assert dso.first_due_ms(rows, {"late"}, 10, 9_000) == 15_000
    never = {"person": "d", "state": "presenting", "listed_ms": 0, "failed_ms": 0}
    assert dso.first_due_ms([*rows, never], {"late"}, 10, 9_000) == 9_000  # due at once
    assert dso.first_due_ms([], set(), 10, 9_000) == 19_000


def _listed(w: dso.ObservedWorkload, held: dso.Held, listed_ms: int) -> list[dict[str, Any]]:
    """A presenter row for every presenter but the late, presenting and last listed at
    `listed_ms`."""
    late = {f"sub-{p}" for p in held.late}
    return [
        {"person": f"sub-{p}", "state": "presenting", "listed_ms": listed_ms, "failed_ms": 0}
        for p in range(w.presenters)
        if f"sub-{p}" not in late
    ]


async def test_t0_is_the_first_listing_request_once_nobody_is_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass under way when the arm starts listed some presenters before it: its
    requests start no T0, and the first request once nobody is due does."""
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    monkeypatch.setattr(dso, "ROUTE_POLL_S", 0.0)
    w = _w()
    held = _held(w, signed_in=True)
    held.cadence_s = 60
    now_ms = 5_000_000
    under_way, listed = _listed(w, held, now_ms - 61_000), _listed(w, held, now_ms)
    reads = 0

    def rows() -> list[dict[str, Any]]:
        nonlocal reads
        reads += 1
        held.upstream._seen("search", w.credential(1))  # a listing of the pass under way
        return listed if reads == 3 else under_way

    run = _Run(ch=_CH(("knowledge_source_presenters", rows)))
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 60, now=lambda: 5_000.0)
    t0 = await obs.wait_t0()
    assert t0 == 5_000.0 and reads == 3
    assert obs.result.withheld == "" and obs.result.misses == []


async def test_with_no_presenter_listing_request_the_arm_is_withheld_and_no_pass_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import observed_cadence

    async def versions() -> list[dict[str, Any]]:
        return []

    judged: list[float] = []

    async def first_pass(self: dso.Observed, t0: float) -> None:
        judged.append(t0)

    monkeypatch.setattr(observed_cadence, "cadence_floor_s", lambda: 0)
    monkeypatch.setattr(dso, "ROUTE_S", 0.05)
    monkeypatch.setattr(dso, "ROUTE_POLL_S", 0.0)
    monkeypatch.setattr(dso, "server_versions", versions)
    monkeypatch.setattr(dso.Observed, "first_pass", first_pass)
    monkeypatch.setattr(dso, "Observed", functools.partial(dso.Observed, now=lambda: 5_000.0))
    w = _w()
    held = _held(w, signed_in=True)
    held.set_up, held.cadence_s = True, 60
    rows = _listed(w, held, 5_000_000 - 59_900)  # each due in 100 ms
    run = _Run(ch=_CH(("knowledge_source_presenters", rows)), held={dso.NAME: held})
    row = await dso.measure_observed(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld" and run.windows == ["observed"]
    assert row["reason"] == "the deployment's listing requests do not reach the bench upstream"
    assert judged == [] and "pass_s" not in row["measured"] and row["misses"] == []


async def test_a_presenter_due_throughout_the_wait_is_a_miss_while_listings_reach_the_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import observed_cadence

    monkeypatch.setattr(observed_cadence, "cadence_floor_s", lambda: 900)
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    w = _w()
    held = _held(w, signed_in=True)

    def rows() -> list[dict[str, Any]]:
        held.upstream._seen("search", w.credential(1))
        return _listed(w, held, 1_000)  # listed long ago: due throughout

    run = _Run(ch=_CH(("knowledge_source_presenters", rows)))
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 0.05)
    assert await obs.wait_t0() is None
    assert obs.result.withheld == ""
    assert obs.result.misses == [
        "a presenter was due a listing throughout 4,500 s: no pass ended within the cadence"
    ]


def test_rewrites_count_the_mirrors_copy_versions_by_item() -> None:
    mirrored = f"{nu.page_url(3)}#s1"  # a mirrored copy's stored address
    rows = [
        {"source_uri": mirrored, "n": 1},
        {"source_uri": nu.page_url(4), "n": 2},
        {"source_uri": nu.page_url(9), "n": 3},
        {"source_uri": "https://example.com/elsewhere", "n": 1},
    ]
    assert dso.rewrite_counts(rows, {3, 4}, {9}) == {"changed": 3, "late": 3, "other": 1}
    # The rows are the mirror's own versions, not statements, so the empty log comment
    # private work runs under hides none of them.
    for sql in (dso.REWRITTEN_SQL, dso.CHUNK_ROWS_SQL):
        assert "query_log" not in sql and "log_comment" not in sql
        assert "namespace = {mirror:String}" in sql
    assert "FROM loom.documents WHERE" in dso.REWRITTEN_SQL and "uniqExact(version)" in (
        dso.REWRITTEN_SQL
    )


async def test_rewrites_past_the_changed_items_fail_and_equal_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dso, "POLL_S", 0.0)
    monkeypatch.setattr(dso, "pg_authority", lambda: False)
    base = _w()
    w = base.with_changes(2)
    late = {i for p in w.sampled()[1] for i in w.listing(p)}
    changed = sorted(w.items_changed - late)
    assert changed and late

    def judged(rows: list[dict[str, Any]]) -> dso.Observed:
        ch = _CH(
            ("knowledge_source_passes", [{"ended_ms": 300_000}]),
            ("uniqExact(version)", rows),
            ("loom.chunks", [{"chunks": 7, "chunk_ivf": 5}]),
        )
        held = _held(base)
        held.mirror = "mirror-of-obs"
        held.upstream.workload = w  # the changed workload the upstream serves
        return dso.Observed(_Run(ch=ch), held, arms.ArmResult(), time.monotonic() + 60)

    once = [{"source_uri": f"{nu.page_url(i)}#s1", "n": 1} for i in changed]
    lates = [{"source_uri": f"{nu.page_url(i)}#s1", "n": 2} for i in sorted(late)]
    obs = judged(once + lates)
    await obs.check_rewrites(100.0, 200_000)
    assert obs.result.misses == []
    assert obs.result.measured["rewrites"] == {
        "documents": len(changed),
        "late_documents": 2 * len(late),
        "chunks": 7,
        "chunk_ivf": 5,
        "per_change": round(len(changed) / dso.CHANGED, 1),
        "changed_items": len(changed),
        "late_items": len(late),
        "judged": True,
    }
    asked = {s: params for s, params in obs.run.ch.asked}
    turn = next(p for s, p in asked.items() if "knowledge_source_passes" in s)
    assert turn == {"org": ds.ORG, "id": "s1", "ns": dso.OBS_NS, "after": 200_000}
    window = next(p for s, p in asked.items() if "uniqExact(version)" in s)
    assert (window["s"], window["u"]) == (100_000_000_000, 300_000_000_000)
    unchanged = next(i for i in range(w.items) if i not in w.items_changed and i not in late)
    obs = judged([*once, {"source_uri": nu.page_url(unchanged), "n": 1}])
    await obs.check_rewrites(100.0, 200_000)
    assert obs.result.misses == [
        f"list rewrites {len(changed) + 1} > {len(changed)} items whose set changed"
    ]
    # Under Postgres a copy's row can be published after its turn: reported, not judged.
    monkeypatch.setattr(dso, "pg_authority", lambda: True)
    obs = judged([*once, {"source_uri": nu.page_url(unchanged), "n": 1}])
    await obs.check_rewrites(100.0, 200_000)
    assert obs.result.misses == [] and obs.result.measured["rewrites"]["judged"] is False


async def test_rewrites_with_no_recorded_end_of_the_changed_pass_are_unresolved() -> None:
    ch = _CH(("knowledge_source_passes", []))
    obs = dso.Observed(_Run(ch=ch), _held(_w()), arms.ArmResult(), time.monotonic())
    await obs.check_rewrites(100.0, 200_000)
    assert obs.result.unresolved == [
        "the changed pass's last turn recorded no end within the window: its rewrites are unread"
    ]
    assert "rewrites" not in obs.result.measured


def test_the_access_set_statements_read_the_live_copies_of_the_mirror() -> None:
    ch_sql, pg_sql = dso.ACCESS_SETS_CH, dso.ACCESS_SETS_PG
    assert "JSONExtractString(access_json, 'presenters')" in ch_sql
    assert "FROM loom.documents FINAL" in ch_sql and "superseded_at IS NULL" in ch_sql
    assert "FROM loom.knowledge_heads" in pg_sql and "NOT deleted" in pg_sql
    count, _, where = pg_sql.partition(" WHERE ")
    assert "NULLIF(row->>'access_json', '')" in count
    assert "NULLIF(row->>'access_json', '')" in where
    for sql in (ch_sql, pg_sql):
        assert "knowledge_presenter_sets" not in sql and "set_id" not in sql


async def test_the_stored_access_sets_match_the_presenting_peoples_sets() -> None:
    w = _w()
    presenting = set(range(w.presenters)) - set(w.sampled()[1])
    expected = w.stored_sets(presenting)
    for stored, misses in ((expected, 0), (expected + 1, 1)):
        ch = _CH(
            ("uniqExact", [{"n": stored}]),
            ("loom.chunk_ivf", [{"unstamped": 120, "rows": 120}]),
        )
        held = _held(w)
        held.mirror = "mirror-of-obs"
        obs = dso.Observed(_Run(ch=ch), held, arms.ArmResult(), time.monotonic() + 60)
        await obs.check_access_sets()
        figures = obs.result.measured["access_sets"]
        assert figures == {
            "generated": w.access_sets,
            "expected": expected,
            "stored": stored,
            "unstamped": 120,
        }
        assert len(obs.result.misses) == misses
        mirror_reads = [p for sql, p in ch.asked if "uniqExact" in sql]
        assert mirror_reads == [{"org": ds.ORG, "mirror": "mirror-of-obs"}]


async def test_the_access_sets_are_counted_before_the_changes_and_the_late_presents() -> None:
    held = _held(_w())
    obs = dso.Observed(_Run(), held, arms.ArmResult(), time.monotonic() + 60)
    order: list[str] = []

    async def step(name: str, value: Any = None) -> Any:
        order.append(f"{name}:{held.upstream.workload.changes}")
        return value

    since: list[Any] = []

    def next_pass(name: str, ended: Any = None) -> Any:
        since.append(ended)
        return step(name, 2.0)

    obs.wait_t0 = lambda: step("t0", 1.0)  # type: ignore[method-assign]
    obs.first_pass = lambda t0: step("pass", ["ended"])  # type: ignore[method-assign]
    obs.next_pass = next_pass  # type: ignore[method-assign,assignment]
    obs.check_latest = lambda: step("latest")  # type: ignore[method-assign]
    obs.check_access_sets = lambda: step("access-sets")  # type: ignore[method-assign]
    obs.late_presents = lambda readable: step("late")  # type: ignore[method-assign]
    obs.check_rewrites = lambda a, b: step("rewrites")  # type: ignore[method-assign,assignment]
    await obs.steps()
    assert order[:5] == [
        "t0:0",
        "pass:0",
        "second-pass:0",
        "latest:0",
        "access-sets:0",
    ]
    assert sorted(order[5:]) == ["changed-pass:2", "late:2", "rewrites:2"]
    assert order.index("rewrites:2") > order.index("changed-pass:2")
    assert since == [["ended"], None]  # the second pass counts from the first's end


def test_a_stored_listing_holds_the_current_pass_of_the_listed_items_alone() -> None:
    expected = {1, 2, 3}
    rows = [("p2", nu.page_url(1)), ("p2", nu.page_url(2)), ("p1", nu.page_url(3))]
    assert dso.latest_only(rows, "p2", expected) == (1, 1)
    assert dso.latest_only([*rows[:2], ("p2", nu.page_url(3))], "p2", expected) == (0, 0)
    assert dso.latest_only([("p2", nu.page_url(9)), *rows[:2]], "p2", {1, 2}) == (1, 0)


def test_readable_times_judge_their_p95_and_every_presenter_whose_item_never_came() -> None:
    figures, misses = dso.readable_misses({"a": 30.0, "b": 90.0})
    assert figures["n"] == 2 and misses == []
    _, misses = dso.readable_misses({"a": 30.0, "b": None})
    assert misses == ["b: its item was never readable"]
    _, misses = dso.readable_misses({"a": 3_700.0})
    assert misses == ["presenting to readable p95 3700.0 s > 3600 s"]


async def test_readable_is_the_first_search_that_returns_the_presenters_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dso, "READABLE_POLL_S", 0.0)
    monkeypatch.setattr(dso, "LATE_EVERY_S", 0.0)
    monkeypatch.setattr(dso, "LISTING_SAMPLE_MAX", 30)
    w = _w()
    held = _held(w, signed_in=True)
    late = w.sampled()[1]
    searches: dict[str, int] = {}
    seen: list[_Sent] = []

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op != "search.query":
            return httpx.Response(200, json={})
        who = request.headers["authorization"]
        searches[who] = searches.get(who, 0) + 1
        if searches[who] == 1:
            return httpx.Response(503, json={"detail": {"code": "OVERLOADED"}})
        item = int(body["query"].rsplit("obs", 1)[1])
        found = [{"source_uri": f"{nu.page_url(item)}#s1"}] if searches[who] >= 3 else []
        return httpx.Response(200, json={"knowledge": {"results": found}})

    run = _Run(transport=_transport(answer, seen))
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 60)
    readable: dict[str, float | None] = {}
    await obs.late_presents(readable)
    assert set(readable) == {w.email(p) for p in late}
    assert all(t is not None for t in readable.values())
    ops = [s.path for s in seen]
    assert ops.count("/v1/knowledge.source.presenter_set") == len(late)
    assert "/v1/knowledge.source.list" not in ops
    assert all(n == 3 for n in searches.values())
    assert obs.poll_errors == len(late)  # each one's refused first poll, read again


async def test_a_poll_or_a_read_whose_session_cannot_be_renewed_counts_as_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dso, "READABLE_POLL_S", 0.0)
    monkeypatch.setattr(dso, "LATE_EVERY_S", 0.0)
    w = _w()
    held = _held(w, signed_in=True)
    renewals = 0

    async def headers(p: int, arm: str, step: str) -> dict[str, str]:
        nonlocal renewals
        renewals += 1
        if renewals % 2:
            raise arms.PeopleRefused("the sign-in of a presenter answered 503")
        return {"Authorization": f"Bearer tok-{p}"}

    held.headers = headers  # type: ignore[method-assign,assignment]

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path != "/v1/search.query" or " obs" not in body["query"]:
            return httpx.Response(200, json={})
        item = int(body["query"].rsplit("obs", 1)[1])
        return httpx.Response(
            200, json={"knowledge": {"results": [{"source_uri": nu.page_url(item)}]}}
        )

    run = _Run(transport=_transport(answer, []))
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 60)
    readable: dict[str, float | None] = {}
    await obs.late_presents(readable)
    assert all(t is not None for t in readable.values()) and obs.poll_errors > 0

    run.entry_rate = lambda entry: 1_000.0  # type: ignore[method-assign]
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 0.02)
    await obs.mirror_reads()
    assert obs.reads.calls and 0 < obs.reads.errors < obs.reads.calls


def test_a_hit_outside_the_searching_presenters_listing_is_a_leak() -> None:
    w = _w()
    p = w.sampled()[0][0]
    listed = w.listing(p)[0]
    unlisted = next(i for i in range(w.items) if not w.lists(p, i))
    found = [{"source_uri": nu.page_url(listed)}, {"source_uri": nu.page_url(unlisted)}]
    answer = {"knowledge": {"results": found}, "memory": {"results": [{"memory_key": "k"}]}}
    assert dso.hit_items(answer) == [listed, unlisted]
    assert dso.leaked(w, p, answer) == 1


def test_mirror_reads_fail_unanswered_past_the_mixs_error_share_slow_or_leaking() -> None:
    unanswered = "mirror reads: none of 4 calls was answered"
    assert dso.Reads(calls=4, errors=4).misses() == [unanswered]
    assert dso.Reads(calls=4).misses() == [unanswered]  # every one refused with a 429
    assert dso.Reads(ms=[100.0] * 99, calls=100, errors=1).misses() == []
    assert dso.Reads(ms=[100.0] * 98, calls=100, errors=2).misses() == ["mirror reads: errors 2.0%"]
    assert dso.Reads(ms=[2_500.0] * 10, calls=10).misses() == ["mirror read p95 2500 ms > 2000 ms"]
    assert dso.Reads(ms=[10.0], calls=1, leaks=2).misses() == [
        "observed item served to a presenter whose listing lacks it: 2"
    ]


async def test_a_mirror_read_refused_with_a_429_is_no_error_and_one_shed_with_a_503_is() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    sent = 0

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        nonlocal sent
        sent += 1
        code = "RATE_LIMITED" if sent % 2 else "OVERLOADED"
        return httpx.Response(429 if sent % 2 else 503, json={"detail": {"code": code}})

    run = _Run(transport=_transport(answer, []))
    run.entry_rate = lambda entry: 1_000.0  # type: ignore[method-assign]
    obs = dso.Observed(run, held, arms.ArmResult(), time.monotonic() + 0.02)
    await obs.mirror_reads()
    assert obs.reads.calls == sent >= 2 and obs.reads.errors == sent // 2
    assert obs.reads.misses() == [f"mirror reads: none of {sent} calls was answered"]


# --- the recheck arm ----------------------------------------------------------------------


def _answer(items: list[int], *, unavailable: tuple[int, ...] = (), **extra: Any) -> dict[str, Any]:
    """A search answer whose hits name `items`, each hit's ref `r<item>`, with the refs of
    `unavailable` in `coverage.recheck_unavailable`."""
    hits = [{"source_uri": f"{nu.page_url(x)}#s1", "ref": f"r{x}"} for x in items]
    coverage = {"recheck_unavailable": [f"r{x}" for x in unavailable]}
    return {"knowledge": {"results": hits}, "coverage": coverage, **extra}


def _pair(
    i: int, rechecked: list[int], plain: list[int], applied: Any = (), **kw: Any
) -> tuple[int, Any, Any]:
    return (
        i,
        arms.Sent(10.0, httpx.Response(200, json=_answer(rechecked, applied=list(applied), **kw))),
        arms.Sent(5.0, httpx.Response(200, json=_answer(plain))),
    )


def _paired(sent: list[tuple[int, Any, Any]], delta: float, judged: int = -1) -> arms.Paired:
    n = len(sent) if judged < 0 else judged
    return arms.Paired(10.0 + delta, 10.0, delta, len(sent), 0, 0, n, tuple(sent))


def test_the_recheck_judges_its_clamps_its_delta_and_the_items_it_drops() -> None:
    w = _w()
    readers = list(w.sampled()[0])
    mine = list(w.listing(readers[0]))[:3]
    theirs = list(w.listing(readers[1]))[:3]

    def judge(sent: list[Any], delta: float) -> list[str]:
        return dso.judge_recheck(_paired(sent, delta), w.lists, readers)[1]

    assert judge([_pair(0, mine, mine)], 999.0) == []
    assert judge([_pair(0, mine, mine)], 1_001.0) == ["recheck adds 1001.0 ms at p95 > 1000 ms"]
    clamp = [{"field": "recheck_permissions", "requested": 10, "served": 5, "setting": "x"}]
    assert judge([_pair(0, mine, mine, clamp)], 0.0) == [
        "recheck_permissions clamped below 10 on 1 calls"
    ]
    assert judge([_pair(0, mine[:2], mine)], 0.0) == ["recheck dropped an admitted item: 1"]
    # A pair is read as the reader its number sent it as, whatever pairs went unsent.
    assert judge([_pair(1, theirs[:2], theirs)], 0.0) == ["recheck dropped an admitted item: 1"]


def test_a_pair_whose_top_hits_were_not_rechecked_is_counted_and_not_judged() -> None:
    w = _w()
    readers = list(w.sampled()[0])
    mine = list(w.listing(readers[0]))[:3]
    assert dso.rechecked(_answer(mine)) and not dso.rechecked(_answer([]))
    assert not dso.rechecked(_answer(mine, unavailable=(mine[1],)))
    sent = [_pair(0, mine[:1], mine, unavailable=(mine[0],))]
    figures, misses = dso.judge_recheck(_paired(sent, 0.0, judged=0), w.lists, readers)
    assert figures["recheck_unavailable"] == 1 and figures["dropped"] == 0 and misses == []


async def test_with_no_rechecked_pair_the_recheck_is_withheld_naming_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _w()
    item = w.listing(w.sampled()[0][0])[0]

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        asked = body.get("recheck_permissions")
        return httpx.Response(200, json=_answer([item], unavailable=(item,) if asked else ()))

    monkeypatch.setattr(dso, "PAIRS", 4)
    monkeypatch.setattr(dso, "PAIR_RATE", 1_000.0)
    held = _held(w, signed_in=True)
    held.set_up = True
    run = _Run(transport=_transport(answer, []), held={dso.NAME: held})
    row = await dso.measure_recheck(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld" and run.windows == ["recheck"]
    assert row["reason"] == "the build rechecks no observed copy: every hit is recheck_unavailable"
    assert row["measured"]["judged"] == 0 and row["measured"]["recheck_unavailable"] == 4
    assert row["measured"]["reader_page_reads"] == 0


def test_a_recheck_side_failing_past_the_mixs_error_share_fails_it() -> None:
    w = _w()
    readers = list(w.sampled()[0])
    mine = list(w.listing(readers[0]))[:3]
    shed = arms.Sent(10.0, httpx.Response(503, json={"detail": {"code": "OVERLOADED"}}))
    sent = [_pair(i, mine, mine) for i in range(98)]
    sent += [(i, shed, _pair(i, mine, mine)[2]) for i in (98, 99)]
    paired = arms.Paired(10.0, 10.0, 0.0, 100, 2, 0, 98, tuple(sent))
    assert dso.judge_recheck(paired, w.lists, readers)[1] == ["rechecked searches: errors 2.0%"]


async def test_a_recheck_whose_rechecked_calls_all_failed_fails_and_is_not_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _w()
    item = w.listing(w.sampled()[0][0])[0]

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if body.get("recheck_permissions"):
            return httpx.Response(503, json={"detail": {"code": "OVERLOADED"}})
        return httpx.Response(200, json=_answer([item]))

    monkeypatch.setattr(dso, "PAIRS", 4)
    monkeypatch.setattr(dso, "PAIR_RATE", 1_000.0)
    held = _held(w, signed_in=True)
    held.set_up = True
    run = _Run(transport=_transport(answer, []), held={dso.NAME: held})
    row = await dso.measure_recheck(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "fail"
    assert row["misses"] == ["rechecked searches: none of 4 calls was answered"]
    assert row["measured"]["errors_rechecked"] == 4 and row["measured"]["judged"] == 0


async def test_paired_calls_keep_each_pairs_number_past_an_unsent_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def loop(times: Any, cap: int, send: Any, **kw: Any) -> None:
        for n in range(len(times)):
            if n != 2:  # pair 1's first call is not started
                await send(n)

    monkeypatch.setattr(arms, "open_loop_at", loop)
    seen: list[int] = []

    async def send(i: int) -> httpx.Response:
        return httpx.Response(200, json={"i": i})

    def judged(i: int, a: arms.Sent, b: arms.Sent) -> bool:
        seen.append(i)
        return True

    paired = await arms.paired_delta(send, send, pairs=3, rate=1.0, judged=judged)
    assert [i for i, _a, _b in paired.sent] == [0, 2] and seen == [0, 2]
    assert all(a.response.json()["i"] == i for i, a, _b in paired.sent)  # type: ignore[union-attr]


async def test_a_recheck_limit_below_ten_withholds_the_arm_before_any_search() -> None:
    seen: list[_Sent] = []

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        name = "knowledge_search_recheck_max_items"
        return httpx.Response(200, json={"settings": [{"name": name, "value": 5}]})

    why = await dso._recheck_preflight(_Run(transport=_transport(answer, seen)), None)  # type: ignore[arg-type]
    assert why == "knowledge_search_recheck_max_items is 5, below 10"
    assert [s.path for s in seen] == ["/v1/admin/settings.list"]


async def test_a_build_without_what_an_arm_sends_withholds_it_naming_the_feature() -> None:
    def refuse(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        if op == "knowledge.source.presenter_set":
            return httpx.Response(404, json={"detail": {"code": "UNKNOWN_OP"}})
        if op == "knowledge.source.add":
            errors = [{"loc": ["body", "access"]}, {"loc": ["body", "name"]}]
            return httpx.Response(
                422, json={"detail": {"code": "VALIDATION_FAILED", "errors": errors}}
            )
        return httpx.Response(200, json={"ignored_args": ["recheck_permissions"]})

    async with httpx.AsyncClient(base_url=BASE, transport=_transport(refuse, [])) as http:
        assert await arms.probe_built(http, "knowledge.source.presenter_set", {}, ()) == (
            "the build has no knowledge.source.presenter_set"
        )
        assert await arms.probe_built(http, "knowledge.source.add", {}, ("access",)) == (
            "the build refuses access"
        )
        assert await arms.probe_built(http, "search.query", {}, ("recheck_permissions",)) == (
            "the build ignores recheck_permissions"
        )

    def served(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        errors = [{"loc": ["body", "name"]}]
        return httpx.Response(422, json={"detail": {"code": "VALIDATION_FAILED", "errors": errors}})

    async with httpx.AsyncClient(base_url=BASE, transport=_transport(served, [])) as http:
        assert await arms.probe_built(http, "knowledge.source.add", {}, ("access",)) is None


async def test_run_arm_checks_the_people_then_the_arm_and_measures_only_past_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    said: dict[str, str | None] = {"people": None, "arm": None}

    async def people(run: Any) -> str | None:
        order.append("people")
        return said["people"]

    async def preflight(run: Any, args: Any) -> str | None:
        order.append("preflight")
        return said["arm"]

    async def measure(run: Any, args: Any) -> dict[str, Any]:
        order.append("measure")
        return arms.ArmResult().row()

    monkeypatch.setattr(arms, "people_preflight", people)
    arm = arms.Arm(preflight, measure, lambda args: 60.0)
    assert (await arms.run_arm(arm, _Run(), None))["verdict"] == "pass"  # type: ignore[arg-type]
    assert order == ["people", "preflight", "measure"]
    for failing, why, checked in (
        ("people", "the bench identity provider is not served", ["people"]),
        ("arm", "the build has no knowledge.source.presenter_set", ["people", "preflight"]),
    ):
        order.clear()
        said.update(people=None, arm=None)
        said[failing] = why
        row = await arms.run_arm(arm, _Run(), None)  # type: ignore[arg-type]
        assert (row["verdict"], row["reason"]) == ("withheld", why) and order == checked


# --- the bench upstream -------------------------------------------------------------------


def _upstream(w: dso.ObservedWorkload, slept: list[float] | None = None) -> nu.NotionUpstream:
    async def sleep(s: float) -> None:
        if slept is not None:
            slept.append(s)

    return nu.NotionUpstream(
        w,
        lambda i: dso.item_text(w.seed, i),
        integration_token=dso.INTEGRATION_TOKEN,
        sleep=sleep,
    )


def _asgi(up: nu.NotionUpstream) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=up.app()), base_url="https://api.notion.com"
    )


async def _search_all(http: httpx.AsyncClient, credential: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cursor = None
    while True:
        body: dict[str, Any] = {"filter": {"property": "object", "value": "page"}, "page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        r = await http.post(
            "/v1/search", json=body, headers={"Authorization": f"Bearer {credential}"}
        )
        assert r.status_code == 200 and r.headers[nu.MARKER] == str(1)
        page = r.json()
        assert len(page["results"]) <= nu.PAGE_SIZE
        out += page["results"]
        if not page["has_more"]:
            return out
        cursor = page["next_cursor"]


async def test_the_upstream_pages_each_credentials_listing_and_reads_each_page() -> None:
    w = _w(items=450, access_sets=21)
    slept: list[float] = []
    up = _upstream(w, slept)
    p = w.sampled()[0][0]
    async with _asgi(up) as http:
        mine = await _search_all(http, w.credential(p))
        assert [nu.item_of(x["url"]) for x in mine] == list(w.listing(p))
        every = await _search_all(http, dso.INTEGRATION_TOKEN)
        assert [nu.item_of(x["id"]) for x in every] == list(range(w.items))
        sources = await http.post(
            "/v1/search",
            json={"filter": {"property": "object", "value": "data_source"}},
            headers={"Authorization": f"Bearer {w.credential(p)}"},
        )
        assert sources.json()["results"] == []
        listed = w.listing(p)[0]
        unlisted = next(i for i in range(w.items) if not w.lists(p, i))
        auth = {"Authorization": f"Bearer {w.credential(p)}"}
        assert (await http.get(f"/v1/pages/{nu.page_id(listed)}", headers=auth)).status_code == 200
        assert slept == [w.latency_ms(listed) / 1000]
        assert (
            await http.get(f"/v1/pages/{nu.page_id(unlisted)}", headers=auth)
        ).status_code == 404
        own = {"Authorization": f"Bearer {dso.INTEGRATION_TOKEN}"}
        assert (await http.get(f"/v1/pages/{nu.page_id(unlisted)}", headers=own)).status_code == 200
        blocks = (await http.get(f"/v1/blocks/{nu.page_id(listed)}/children", headers=auth)).json()
        text = "\n".join(b["paragraph"]["rich_text"][0]["plain_text"] for b in blocks["results"])
        assert text == dso.item_text(w.seed, listed) and blocks["has_more"] is False
        token = await http.post(
            "/v1/oauth/token",
            json={"grant_type": "refresh_token", "refresh_token": w.credential(p)},
        )
        assert token.json() == {
            "access_token": w.credential(p),
            "refresh_token": w.credential(p),
            "token_type": "bearer",
        }
        bad = await http.post(
            "/v1/oauth/token", json={"grant_type": "refresh_token", "refresh_token": "x"}
        )
        assert bad.status_code == 400 and bad.headers[nu.MARKER] == "1"
        me = (await http.get("/v1/users/me", headers=own)).json()
        assert me["type"] == "bot" and me["bot"]["workspace_id"] == up.workspace
    assert up.count("page", w.credential(p)) == 2 and up.count("token", "x") == 1
    assert up.presenter_requests("search") == len(mine) // 100 + 2
    # Only a presenter's credential counts: the source's own and an unknown one do not.
    assert up.presenter_requests("page") == 2 and up.presenter_requests("token") == 1


async def test_the_upstream_titles_each_listed_page_once_and_keeps_its_time_and_peak() -> None:
    w = _w(items=450, access_sets=21)
    titled: list[int] = []
    entered = 0
    both = asyncio.Event()

    def text(item: int) -> str:
        raise AssertionError("a listing or a page object renders no body")

    def title(item: int) -> str:
        titled.append(item)
        return dso.item_title(w.seed, item)

    async def sleep(s: float) -> None:  # two page reads held at once
        nonlocal entered
        entered += 1
        if entered == 2:
            both.set()
        await both.wait()

    up = nu.NotionUpstream(
        w, text, title=title, integration_token=dso.INTEGRATION_TOKEN, sleep=sleep
    )
    async with _asgi(up) as http:
        every = await _search_all(http, dso.INTEGRATION_TOKEN)
        assert every == await _search_all(http, dso.INTEGRATION_TOKEN)
        assert up.busy_s() > 0 and up.peak() == 1 and up.peak() == 0
        own = {"Authorization": f"Bearer {dso.INTEGRATION_TOKEN}"}
        read = [http.get(f"/v1/pages/{nu.page_id(i)}", headers=own) for i in (3, 4)]
        assert [r.status_code for r in await asyncio.gather(*read)] == [200, 200]
        assert up.peak() == 2 and up.peak() == 0
    assert sorted(titled) == list(range(w.items))  # each title drawn once
    first = every[7]["properties"]["title"]["title"][0]["plain_text"]
    assert first == dso.item_title(w.seed, 7) == dso.item_text(w.seed, 7).split("\n", 1)[0]
    assert nu.item_of(f"{nu.page_url(7)}#s1") == 7 and nu.item_of("obs-src#s1") is None


@pytest.fixture
def on_upstream(monkeypatch: pytest.MonkeyPatch, draw_scope: upstream_draw.DrawScope) -> Any:
    def install(up: nu.NotionUpstream) -> None:
        client = _asgi(up)
        monkeypatch.setattr(notion, "get_client", lambda: client)
        monkeypatch.setattr(connected_oauth, "get_client", lambda: client)

    return install


async def test_the_servers_own_readers_read_the_upstream(on_upstream: Any) -> None:
    from server.knowledge.app import notion_paths, source_probes

    w = _w(items=250, access_sets=21)
    up = _upstream(w)
    on_upstream(up)
    p = w.sampled()[0][0]
    oauth = connected_oauth.OAuthClient(
        "notion", "bench-client", "bench-secret", "https://loom.example.com"
    )
    tokens = await oauth.refresh(w.credential(p), scopes=(), deadline=time.monotonic() + 30)
    assert (tokens.access_token, tokens.refresh_token) == (w.credential(p), w.credential(p))
    probed = await source_probes.probe(
        "notion", {}, dso.INTEGRATION_TOKEN, items=[{"type": "workspace"}]
    )
    assert probed.documents == 100 and probed.more
    listed = [x async for x in notion_paths.list_for(w.credential(p))]
    assert [nu.item_of(x.address) for x in listed] == list(w.listing(p))
    edits = [datetime.fromtimestamp(nu.EDITED_BASE - i, UTC) for i in w.listing(p)]
    assert [x.edited_at for x in listed] == edits
    item = w.listing(p)[0]
    unlisted = next(i for i in range(w.items) if not w.lists(p, i))
    assert await notion_paths.lookup(w.credential(p), listed[0].address)
    assert not await notion_paths.lookup(w.credential(p), nu.page_url(unlisted))
    fetched = await notion_paths.fetch(w.credential(p), listed[0].address)
    title, *lines = dso.item_text(w.seed, item).split("\n")
    assert fetched.doc.title == title and all(line in fetched.doc.text for line in lines)


async def test_the_upstream_probe_withholds_on_any_failure_of_the_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients import _http
    from server.core.errors import EgressRefused

    closes: list[int] = []

    async def closed() -> None:
        closes.append(1)

    monkeypatch.setattr(_http, "aclose", closed)

    def answered(response: httpx.Response | Exception) -> None:
        async def get(*a: Any, **kw: Any) -> httpx.Response:
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(
            _http, "get_client", lambda: type("C", (), {"get": staticmethod(get)})()
        )

    answered(httpx.Response(200, headers={nu.MARKER: "1"}))
    assert await dso.upstream_probe() is None
    assert closes == [1]
    answered(httpx.Response(200))
    assert "an answer without the bench marker" in (await dso.upstream_probe() or "")
    failures: list[Exception] = [
        httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]"),
        httpx.ConnectTimeout("no route"),
        EgressRefused("api.notion.com is not allowed"),
    ]
    for error in failures:
        answered(error)
        why = await dso.upstream_probe() or ""
        assert why.startswith(
            f"api.notion.com does not reach the bench upstream: {type(error).__name__}"
        )
        assert why.endswith("hosts entry, SSL_CERT_FILE or outbound_hosts_allowlist")


async def test_an_upstream_bind_refused_withholds_the_source_arms_naming_the_remedy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(self: Any, bind: str, cert: str, key: str) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(nu.NotionUpstream, "serving", refused)
    args = _args()
    run = _Run()
    with dso.serve(run, args) as why:
        assert "cannot serve the bench upstream on 0.0.0.0:443" in why
        assert "CAP_NET_BIND_SERVICE" in why and "--upstream-bind" in why
        assert await dso._preflight(run, args) == why


def test_the_upstream_bind_is_a_host_and_a_port() -> None:
    assert nu.bind_address("127.0.0.1:8443") == ("127.0.0.1", 8443)
    assert nu.bind_address(":443") == ("0.0.0.0", 443)  # every address
    for bad in ("0.0.0.0", "0.0.0.0:", "host:https", "host:0", "host:65536", "host:-1"):
        with pytest.raises(ValueError, match="is not host:port"):
            nu.bind_address(bad)


def test_the_upstream_binds_its_port_before_it_serves() -> None:
    held = socket.create_server(("127.0.0.1", 0))
    port = held.getsockname()[1]
    try:
        with pytest.raises(OSError), _upstream(_w()).serving(f"127.0.0.1:{port}", "c", "k"):
            pass
    finally:
        held.close()


# --- people -------------------------------------------------------------------------------


def _token(email: str, org: str = ds.ORG, ttl: float = 3_600) -> str:
    claims = {"sub": f"sub-{email}", "org": org, "exp": int(time.time() + ttl)}
    return jwt.encode(claims, "bench-signing-key-of-32-bytes-or-more", algorithm="HS256")


def _sign_ins(idp: FakeIdP, seen: list[_Sent], *, org: str = ds.ORG, ttl: float = 3_600) -> Any:
    """The deployment's sign-in route and the fake's authorize on one transport."""

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        path = request.url.path
        if path == "/oauth/sso":
            state = uuid.uuid4().hex
            return httpx.Response(302, headers={"location": f"{idp.url}/authorize?state={state}"})
        if path == "/authorize":
            state = request.url.params["state"]
            email = idp._expected.pop(state, idp.email)
            code = base64.urlsafe_b64encode(email.encode()).decode()
            return httpx.Response(302, headers={"location": f"{BASE}/oauth/callback?code={code}"})
        if path == "/oauth/callback":
            email = base64.urlsafe_b64decode(request.url.params["code"]).decode()
            return httpx.Response(302, headers={"location": f"/me#token={_token(email, org, ttl)}"})
        return httpx.Response(200, json={})

    return _transport(answer, seen)


async def test_people_are_granted_then_signed_in_or_given_their_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import jit

    idp = FakeIdP(arms.IDP_EMAIL, port=arms.IDP_PORT)
    seen: list[_Sent] = []
    made: list[tuple[str, str]] = []

    async def finish(email: str) -> None:
        made.append(("finish", email))

    async def provision(email: str) -> Any:
        made.append(("provision", email))
        return (f"acct-{email}", ds.ORG, [], [])

    monkeypatch.setattr(jit, "finish_unfinished_account", finish)
    monkeypatch.setattr(jit, "jit_provision_for_email", provision)
    run = _Run(transport=_sign_ins(idp, seen), idp=idp)
    emails = ["obs-0@example.com", "obs-1@example.com", "obs-2@example.com"]
    people = await arms.bench_people(
        run, emails, {"obs": "viewer", "other": "viewer"}, sign_in={emails[0], emails[1]}
    )
    grants = [s for s in seen if s.path == "/v1/grants.create"]
    assert sorted((g.body["subject"], g.body["namespace"]) for g in grants) == sorted(
        (e, ns) for e in emails for ns in ("obs", "other")
    )
    assert {g.body["role"] for g in grants} == {"viewer"}
    assert {g.headers["authorization"] for g in grants} == {"Bearer admin"}
    assert people.subject(emails[0]) == f"sub-{emails[0]}"
    assert people.subject(emails[2]) == f"acct-{emails[2]}"
    assert made == [("finish", emails[2]), ("provision", emails[2])]
    assert [s.path for s in seen].count("/oauth/sso") == 2
    assert not any(
        s.path.startswith(("/scim/v2", "/v1/auth/login")) or "password" in s.path for s in seen
    )
    assert not idp._expected


async def test_a_session_near_its_expiry_signs_in_again(monkeypatch: pytest.MonkeyPatch) -> None:
    idp = FakeIdP(arms.IDP_EMAIL, port=arms.IDP_PORT)
    seen: list[_Sent] = []
    run = _Run(transport=_sign_ins(idp, seen, ttl=100), idp=idp)
    email = "obs-3@example.com"
    people = await arms.bench_people(run, [email], {"obs": "viewer"})
    assert [s.path for s in seen].count("/oauth/sso") == 1
    await people.token(email)
    assert [s.path for s in seen].count("/oauth/sso") == 2
    people.sessions[email] = arms.Session("far", time.time() + 3_600, "sub")
    assert await people.token(email) == "far"
    assert [s.path for s in seen].count("/oauth/sso") == 2


async def test_a_session_or_an_account_of_another_org_withholds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import jit

    idp = FakeIdP(arms.IDP_EMAIL, port=arms.IDP_PORT)
    run = _Run(transport=_sign_ins(idp, [], org="acme"), idp=idp)
    with pytest.raises(arms.PeopleRefused, match="signed in to org 'acme'"):
        await arms.bench_people(run, ["obs-4@example.com"], {"obs": "viewer"})

    async def nothing(email: str) -> None:
        return None

    async def elsewhere(email: str) -> Any:
        return ("acct", "acme", [], [])

    monkeypatch.setattr(jit, "finish_unfinished_account", nothing)
    monkeypatch.setattr(jit, "jit_provision_for_email", elsewhere)
    run = _Run(transport=_sign_ins(idp, []), idp=idp)
    with pytest.raises(arms.PeopleRefused, match="is in org 'acme'"):
        await arms.bench_people(run, ["obs-5@example.com"], {"obs": "viewer"}, sign_in=set())


def _preflight_world(
    monkeypatch: pytest.MonkeyPatch, idp: FakeIdP, *, kid: str | None = None, sso: str = ""
) -> tuple[_Run, list[_Sent]]:
    monkeypatch.setattr(settings, "oidc_issuer", idp.url + "/")
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", ds.ORG)
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "fixed")
    seen: list[_Sent] = []

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [{"kid": kid or idp.kid}]})
        if request.url.path == "/oauth/sso":
            if sso == "404":
                return httpx.Response(404, json={"detail": {"code": "sso_not_configured"}})
            return httpx.Response(302, headers={"location": sso or f"{idp.url}/authorize?state=s"})
        raise AssertionError(f"preflight sent {request.method} {request.url.path}")

    return _Run(transport=_transport(answer, seen), idp=idp), seen


async def test_the_people_preflight_names_why_the_deployment_cannot_sign_them_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    idp = FakeIdP(arms.IDP_EMAIL, port=arms.IDP_PORT)
    run, seen = _preflight_world(monkeypatch, idp)
    assert await arms.people_preflight(run) is None
    assert {s.method for s in seen} == {"GET"}
    assert await arms.people_preflight(_Run(idp="cannot serve it: busy")) == "cannot serve it: busy"
    assert await arms.people_preflight(_Run()) == "the bench identity provider is not served"
    run, _ = _preflight_world(monkeypatch, idp, kid="fake-idp-old")
    assert (await arms.people_preflight(run) or "").endswith("/jwks serves another key")
    run, _ = _preflight_world(monkeypatch, idp)
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.example.com")
    assert await arms.people_preflight(run) == (
        f"the deployment's oidc_issuer is https://idp.example.com, the bench serves {idp.url}"
    )
    for name, value in (
        ("oidc_jit_org", "acme"),
        ("oidc_jit_provision", False),
        ("oidc_jit_org_mode", "personal"),
    ):
        run, _ = _preflight_world(monkeypatch, idp)
        monkeypatch.setattr(settings, name, value)
        assert await arms.people_preflight(run) == "JIT sign-in not set to the bench org"
    for sso, shown in (
        ("https://idp.example.com/authorize", "https://idp.example.com"),
        ("404", "404"),
    ):
        run, _ = _preflight_world(monkeypatch, idp, sso=sso)
        why = await arms.people_preflight(run) or ""
        assert why.startswith("sign-in through the bench identity provider not configured")
        assert shown in why and idp.url in why


# --- the fake identity provider -----------------------------------------------------------


async def test_two_fakes_on_one_address_share_their_issuer_and_not_their_key() -> None:
    a, b = FakeIdP("x@example.com", port=7787), FakeIdP("x@example.com", port=7787)
    assert a.url == b.url == "http://127.0.0.1:7787" and a.kid != b.kid
    for idp in (a, b):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=idp.app()), base_url=idp.url
        ) as http:
            issuer = (await http.get("/.well-known/openid-configuration")).json()["issuer"]
            keys = (await http.get("/jwks")).json()["keys"]
        assert issuer == idp.url and [k["kid"] for k in keys] == [idp.kid]
        token = idp._id_token("x@example.com", "n")
        assert jwt.get_unverified_header(token)["kid"] == idp.kid
        assert jwt.decode(token, options={"verify_signature": False})["iss"] == idp.url
    free = FakeIdP("x@example.com")
    assert free.url == f"http://127.0.0.1:{free.port}" and free.port != 7787


async def test_a_held_port_refuses_the_fake_before_it_serves_and_withholds_the_people() -> None:
    held = socket.create_server(("127.0.0.1", 0))
    port = held.getsockname()[1]
    try:
        with pytest.raises(OSError), FakeIdP("x@example.com", port=port).running():
            pass
        args = type("A", (), {"idp_host": "127.0.0.1", "idp_port": port})()
        with arms.serving_idp(args, wanted=True) as served:  # type: ignore[arg-type]
            assert isinstance(served, str)
            assert served.startswith(
                f"cannot serve the bench identity provider on 127.0.0.1:{port}"
            )
            assert await arms.people_preflight(_Run(idp=served)) == served
        with arms.serving_idp(args, wanted=False) as served:  # type: ignore[arg-type]
            assert served is None
    finally:
        held.close()


async def test_concurrent_sign_ins_each_sign_in_their_own_person() -> None:
    idp = FakeIdP("default@example.com")
    verifier = "v" * 48
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    idp.expect("s1", "one@example.com")
    idp.expect("s2", "two@example.com")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=idp.app()), base_url=idp.url
    ) as http:

        async def sign_in(state: str) -> str:
            query = urllib.parse.urlencode(
                {
                    "state": state,
                    "redirect_uri": f"{BASE}/oauth/callback",
                    "code_challenge": challenge,
                    "nonce": "n",
                }
            )
            back = (await http.get(f"/authorize?{query}")).headers["location"]
            code = urllib.parse.parse_qs(urllib.parse.urlsplit(back).query)["code"][0]
            form = {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "client_id": _fake_idp.CLIENT_ID,
                "client_secret": _fake_idp.CLIENT_SECRET,
            }
            token = (await http.post("/token", data=form)).json()["id_token"]
            return str(jwt.decode(token, options={"verify_signature": False})["email"])

        assert await asyncio.gather(sign_in("s1"), sign_in("s2"), sign_in("none")) == [
            "one@example.com",
            "two@example.com",
            "default@example.com",
        ]


# --- setup --------------------------------------------------------------------------------


def _args(**kw: Any) -> Any:
    from bench import documents_scale_load as dsl

    argv = ["--size", "fifth", "--tokens", "t", "--spend-cap-usd", "1"]
    args = dsl.parser().parse_args(
        [*argv, "--observed-presenters", "400", "--observed-items", "2000"]
    )
    for k, v in kw.items():
        setattr(args, k, v)
    return args


def _held(w: dso.ObservedWorkload, *, signed_in: bool = False) -> dso.Held:
    held = dso.Held(w, _upstream(w))
    held.source_id, held.notice_version, held.cadence_s = "s1", 3, 3_600
    if signed_in:
        people = arms.People(_Run())
        for p in range(w.presenters):
            email = w.email(p)
            people.subjects[email] = f"sub-{p}"
            people.sessions[email] = arms.Session(f"tok-{p}", time.time() + 3_600, f"sub-{p}")
        held.people = people
        admin = arms.People(_Run())
        admin.sessions[dso.ADMIN_EMAIL] = arms.Session(
            "tok-admin", time.time() + 3_600, "sub-admin"
        )
        held.admin = admin
    return held


async def test_the_sources_collection_is_a_shared_one_a_refusal_of_which_withholds() -> None:
    from server.auth.sharing import is_collection

    assert is_collection(dso.OBS_NS)  # a group audience reads collections alone
    seen: list[_Sent] = []
    run = _Run(transport=_transport(_ok, seen))
    async with arms.client(run, run.admin) as http:
        assert await dso._register(run, http) is None
    assert [(s.path, s.body) for s in seen] == [
        ("/v1/collection.create", {"org": ds.ORG, "namespace": dso.OBS_NS})
    ]
    assert seen[0].headers["authorization"] == "Bearer admin"

    def taken(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        detail = {"code": "COLLECTION_NAME_TAKEN", "message": "the name is in use"}
        return httpx.Response(409, json={"detail": detail})

    run = _Run(transport=_transport(taken, []))
    async with arms.client(run, run.admin) as http:
        assert await dso._register(run, http) == (
            f"collection.create {dso.OBS_NS}: 409:COLLECTION_NAME_TAKEN: the name is in use; "
            "send the admin token of the subject that made it, or use a new bench org"
        )


async def test_the_add_names_the_source_and_proves_the_deployments_route() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    seen: list[_Sent] = []

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        held.upstream._seen("search", dso.INTEGRATION_TOKEN)
        return httpx.Response(200, json={"namespace": dso.OBS_NS, "name": dso.SOURCE_NAME})

    run = _Run(transport=_transport(answer, seen))
    assert await dso._add_source(run, held, _args()) is None
    assert seen[0].body == {
        "org": ds.ORG,
        "namespace": dso.OBS_NS,
        "name": "obs-src",
        "kind": "notion",
        "items": [{"type": "workspace"}],
        "access": "observed",
        "credential": dso.INTEGRATION_TOKEN,
        "kind_options": {"listing_cadence_s": 1_800},
    }
    assert seen[0].headers["authorization"] == "Bearer tok-admin"
    assert seen[0].headers["x-request-id"].startswith("obs-setup-add-")

    def refused(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        detail = {"code": "OBSERVED_NOT_READY", "message": "not on every server yet"}
        return httpx.Response(409, json={"detail": detail})

    why = await dso._add_source(_Run(transport=_transport(refused, [])), held, _args())
    assert why == "knowledge.source.add answered 409:OBSERVED_NOT_READY: not on every server yet"
    why = await dso._add_source(_Run(transport=_transport(_ok, [])), held, _args())
    assert why == "the deployment's requests do not reach the bench upstream"


async def test_an_add_of_a_source_an_earlier_run_kept_checks_that_source() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    seen: list[_Sent] = []
    exists = {"code": "SOURCE_EXISTS", "message": "a source named 'obs-src' exists in 'obs'"}

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/knowledge.source.add":
            return httpx.Response(422, json={"detail": exists})
        held.upstream._seen("search", dso.INTEGRATION_TOKEN)
        return httpx.Response(200, json={"ok": True})

    assert await dso._add_source(_Run(transport=_transport(answer, seen)), held, _args()) is None
    assert [s.path for s in seen] == ["/v1/knowledge.source.add", "/v1/knowledge.source.check"]
    assert seen[1].body == {"org": ds.ORG, "namespace": dso.OBS_NS, "name": "obs-src"}
    assert seen[1].headers["authorization"] == "Bearer tok-admin"

    def unreached(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/knowledge.source.add":
            return httpx.Response(422, json={"detail": exists})
        return httpx.Response(200, json={"ok": True})

    why = await dso._add_source(_Run(transport=_transport(unreached, [])), held, _args())
    assert why == "the deployment's requests do not reach the bench upstream"

    def refused(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/knowledge.source.add":
            return httpx.Response(422, json={"detail": exists})
        return httpx.Response(404, json={"detail": {"code": "NOT_FOUND", "message": "no source"}})

    why = await dso._add_source(_Run(transport=_transport(refused, [])), held, _args())
    assert why == "knowledge.source.check answered 404:NOT_FOUND: no source"


async def test_a_kept_source_that_states_another_cadence_is_set_to_the_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import mirrors
    from server.knowledge.store import sources as source_store

    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3_600)
    stored = {dso.CADENCE_OPTION: 900}  # an earlier run's

    async def latest(org: str, namespace: str, name: str, **kw: Any) -> Any:
        return SimpleNamespace(kind_options=dict(stored))

    async def live(org: str, namespace: str) -> str:
        return "mirror-of-obs"

    monkeypatch.setattr(source_store, "latest_source", latest)
    monkeypatch.setattr(mirrors, "live_mirror", live)
    presentable = [
        {"name": dso.SOURCE_NAME, "namespace": dso.OBS_NS, "id": "s1", "notice_version": 3}
    ]

    def answer(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/knowledge.source.update":
            stored.update(body["kind_options"])
        return httpx.Response(200, json={"presentable": presentable})

    held = _held(_w(), signed_in=True)
    seen: list[_Sent] = []
    assert await dso._source(_Run(transport=_transport(answer, seen)), held, 1_800) is None
    [update] = [x for x in seen if x.path == "/v1/knowledge.source.update"]
    assert update.body == {
        "org": ds.ORG,
        "namespace": dso.OBS_NS,
        "name": "obs-src",
        "kind_options": {"listing_cadence_s": 1_800},
    }
    assert update.headers["authorization"] == "Bearer tok-admin"
    assert held.cadence_s == 1_800 and held.mirror == "mirror-of-obs"
    # A source that states the run's cadence is read as it is.
    seen.clear()
    assert await dso._source(_Run(transport=_transport(answer, seen)), held, 1_800) is None
    assert [x.path for x in seen] == ["/v1/knowledge.source.list"]

    def refused(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/knowledge.source.update":
            detail = {"code": "VALIDATION_FAILED", "message": "set at least 2,700 s"}
            return httpx.Response(422, json={"detail": detail})
        return httpx.Response(200, json={"presentable": presentable})

    why = await dso._source(_Run(transport=_transport(refused, [])), held, 900)
    assert why == "knowledge.source.update answered 422:VALIDATION_FAILED: set at least 2,700 s"


async def test_the_server_versions_count_the_live_servers_of_each_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import ch, instances

    @asynccontextmanager
    async def stores() -> AsyncIterator[None]:
        yield

    live = [
        {"build_commit": "b2", "schema_version": 42},
        {"build_commit": "b1", "schema_version": 41},
        {"build_commit": "b2", "schema_version": 42},
    ]

    async def read_live(client: Any, *, cache: bool = True) -> list[dict[str, Any]]:
        assert client == "server-ch" and cache is False
        return live

    monkeypatch.setattr(dso, "server_stores", stores)
    monkeypatch.setattr(ch, "get_client", lambda: "server-ch")
    monkeypatch.setattr(instances, "read_live", read_live)
    assert await dso.server_versions() == [
        {"build": "b1", "schema_version": 41, "servers": 1},
        {"build": "b2", "schema_version": 42, "servers": 2},
    ]

    async def unread(client: Any, *, cache: bool = True) -> list[dict[str, Any]]:
        raise ConnectionError("refused")

    monkeypatch.setattr(instances, "read_live", unread)
    assert await dso.server_versions() == "the instance registry was not read: ConnectionError"


async def test_an_unconfigured_kind_client_withholds_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.errors import ValidationError
    from server.knowledge.app import connected_accounts

    async def reached() -> None:
        return None

    monkeypatch.setattr(dso, "upstream_probe", reached)
    monkeypatch.setattr(settings, "connect_notion_read_content_only", False)
    held = _held(_w())
    seen: list[_Sent] = []
    run = _Run(transport=_transport(_ok, seen), held={dso.NAME: held})
    assert await dso._preflight(run, _args()) == (
        "the notion kind's client is not configured: connect_notion_*"
    )
    assert seen == []
    with pytest.raises(ValidationError):
        connected_accounts.client("notion")


class _Accounts:
    """The connection rows, their generation fences and their leases, in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.knowledge.app import connected_accounts as ca
        from server.knowledge.store import connected_accounts as store

        self.ca = ca
        self.rows: dict[str, Any] = {}
        self.fences: dict[str, str] = {}
        self.events: list[tuple[str, str]] = []
        self.leased: set[str] = set()

        async def get(org: str, subject: str, kind: str, **kw: Any) -> Any:
            return self.rows.get(subject)

        async def put(account: Any, **kw: Any) -> None:
            assert account.subject in self.leased, "a row written outside its lease"
            self.events.append(("put", account.connection_id))
            self.rows[account.subject] = account

        async def claim_get(_ch: Any, key: str) -> str | None:
            return self.fences.get(key)

        async def claim_swap(
            _ch: Any, key: str, previous: str | None, value: str, _exp: int
        ) -> str | None:
            if self.fences.get(key) == previous:
                self.fences[key] = value
                self.events.append(("fence", value))
            return self.fences.get(key)

        @asynccontextmanager
        async def lease(org: str, subject: str, kind: str, **kw: Any) -> AsyncIterator[None]:
            assert kind == "notion"
            self.leased.add(subject)
            try:
                yield
            finally:
                self.leased.discard(subject)

        async def stop(account: Any, *, strict: bool = False, revoked: bool) -> Any:
            self.events.append(("stop", account.connection_id))
            key = ca._fence_key(account.connection_id)
            if strict and self.fences.get(key) != account.connection_id:
                raise ca.unavailable()
            ended_id = ca._next_connection(account.connection_id, inactive=True)
            self.fences[key] = ended_id
            ended = type(account)(account.org, account.subject, account.kind, ended_id)
            self.rows[account.subject] = ended
            return ended

        monkeypatch.setattr(store, "get", get)
        monkeypatch.setattr(store, "put", put)
        monkeypatch.setattr(ca.claims, "get", claim_get)
        monkeypatch.setattr(ca.claims, "swap", claim_swap)
        monkeypatch.setattr(ca, "account_lease", lease)
        monkeypatch.setattr(ca, "_stop_locked", stop)


async def test_each_connection_moves_its_fence_before_its_row_and_a_rerun_keeps_or_replaces_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core.secrets_at_rest import unseal
    from server.knowledge.domain.connected_accounts import CREDENTIAL_PURPOSE

    world = _Accounts(monkeypatch)
    ca = world.ca
    w = _w()
    held = _held(w, signed_in=True)
    run = _Run()
    ids, other = await dso.connect(run, held, [0, 1, 2, 3])
    assert other == 0 and set(ids) == {0, 1, 2, 3}
    for p, cid in ids.items():
        row = world.rows[f"sub-{p}"]
        assert row.connection_id == cid and len(cid.split("/")) == 2
        assert row.kind == "notion" and row.active and row.connected_at is not None
        assert unseal(CREDENTIAL_PURPOSE, row.credential_enc, warn=False) == w.credential(p)
        assert world.events.index(("fence", cid)) < world.events.index(("put", cid))
        assert await ca._fence_current(row)

    world.events.clear()
    world.rows["sub-1"] = type(world.rows["sub-1"])(ds.ORG, "sub-1", "notion", ids[1], active=False)
    no_secret = world.rows["sub-2"]
    world.rows["sub-2"] = type(no_secret)(ds.ORG, "sub-2", "notion", ids[2], active=True)
    world.fences[ca._fence_key(ids[3])] = ca._next_connection(ids[3])  # another generation
    again, other = await dso.connect(run, held, [0, 1, 2, 3])
    assert other == 1 and again[0] == ids[0] and 3 not in again
    for p in (1, 2):
        stop = world.events.index(("stop", ids[p]))
        new = again[p]
        assert stop < world.events.index(("put", new)) < world.events.index(("fence", new))
        assert await ca._fence_current(world.rows[f"sub-{p}"])
    assert not any(cid == ids[0] for _e, cid in world.events)


async def test_a_readers_connection_is_available_only_with_the_kinds_client_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _Accounts(monkeypatch)
    ca = world.ca

    async def standing(*a: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(ca, "_standing", standing)
    monkeypatch.setattr(settings, "connect_notion_client_id", "bench-client")
    monkeypatch.setattr(settings, "connect_notion_client_secret", "bench-secret")
    monkeypatch.setattr(settings, "connect_notion_read_content_only", True)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    held = _held(_w(), signed_in=True)
    reader = held.readers[0]
    await dso.connect(_Run(), held, [reader])
    assert await dso.unavailable(_Run(), held, [reader]) == 0
    monkeypatch.setattr(settings, "connect_notion_read_content_only", False)
    assert await dso.unavailable(_Run(), held, [reader]) == 1


async def test_unsampled_presenters_are_seeded_through_the_row_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import presenters

    w = _w()
    held = _held(w, signed_in=True)
    ids = {0: "k0/c0", 1: "k1/new", 2: "k2/c2"}
    prior = [
        presenters.presenter_row(ds.ORG, dso.OBS_NS, "s1", "sub-1", connection_id="k1/old",
                                 consented_at=datetime.now(UTC), notice_version=3, version=5),
        presenters.presenter_row(ds.ORG, dso.OBS_NS, "s1", "sub-2", connection_id="k2/c2",
                                 consented_at=datetime.now(UTC), notice_version=3, version=5),
    ]  # fmt: skip
    written: list[Any] = []

    async def rows(org: str, source_id: str, **kw: Any) -> list[Any]:
        return prior

    async def write(batch: list[Any], **kw: Any) -> None:
        written.extend(batch)

    monkeypatch.setattr(presenters, "source_rows", rows)
    monkeypatch.setattr(presenters, "write", write)
    assert await dso.seed_presenters(_Run(), held, ids, [0, 1, 2]) == 2
    assert [(r.person, r.connection_id, r.state, r.notice_version) for r in written] == [
        ("sub-0", "k0/c0", "presenting", 3),
        ("sub-1", "k1/new", "presenting", 3),
    ]
    assert written[1].version > 5 and written[0].complete_pass == ""


async def test_readers_present_on_their_current_connection_and_the_late_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import presenters

    w = _w()
    held = _held(w, signed_in=True)
    r0, r1, r2 = held.readers[:3]
    late0 = held.late[0]

    def row(p: int, cid: str, state: str = "presenting") -> Any:
        return presenters.presenter_row(
            ds.ORG, dso.OBS_NS, "s1", f"sub-{p}", connection_id=cid,
            consented_at=datetime.now(UTC), notice_version=3, version=1, state=state,
        )  # fmt: skip

    stored = [row(r0, "old"), row(r1, "cur1"), row(late0, "l0")]
    stored += [row(p, f"cur{p}") for p in held.readers[3:]]

    async def rows(org: str, source_id: str, **kw: Any) -> list[Any]:
        return stored

    monkeypatch.setattr(presenters, "source_rows", rows)
    ids = {r0: "new0", r1: "cur1", r2: "new2", **{p: f"cur{p}" for p in held.readers[3:]}}
    seen: list[_Sent] = []
    assert await dso.readers_present(_Run(transport=_transport(_ok, seen)), held, ids) is None
    calls = [(s.headers["authorization"], s.body["present"]) for s in seen]
    assert calls == [
        (f"Bearer tok-{r0}", False),
        (f"Bearer tok-{r0}", True),
        (f"Bearer tok-{r2}", True),
        (f"Bearer tok-{late0}", False),
    ]
    assert seen[1].body == {"org": ds.ORG, "source_id": "s1", "present": True, "notice_version": 3}


async def test_a_short_presenter_count_before_t0_withholds_naming_both_counts() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    late = {f"sub-{p}" for p in held.late}
    rows = [
        {"person": f"sub-{p}", "state": "presenting"}
        for p in range(w.presenters)
        if f"sub-{p}" not in late
    ]
    rows[0]["state"] = rows[1]["state"] = "stopped"
    rows = rows[:-3]
    obs = dso.Observed(
        _Run(ch=_CH(("knowledge_source_presenters", rows))),
        held,
        arms.ArmResult(),
        time.monotonic(),
    )
    assert await obs.precondition() == (
        "presenters stopped by the listing pass: 2; presenters seeded short: 3"
    )


async def test_a_reader_waiting_to_be_listed_before_t0_withholds_naming_the_count() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    rows = _listed(w, held, 1_000)
    waiting = {f"sub-{p}" for p in held.readers[:2]}
    for r in rows:
        if r["person"] in waiting:
            r["state"] = "waiting"
    obs = dso.Observed(
        _Run(ch=_CH(("knowledge_source_presenters", rows))), held, arms.ArmResult(), 0.0
    )
    assert await obs.precondition() == "reading presenters waiting to be listed: 2"
    for r in rows:
        r["state"] = "presenting"
    assert await obs.precondition() is None


def _reached(monkeypatch: pytest.MonkeyPatch) -> list[_Sent]:
    """A preflight whose checks before the cadence's pass: the upstream reached, the kind's
    client configured and a build that serves the probes; the requests it sends."""

    async def reached() -> None:
        return None

    monkeypatch.setattr(dso, "upstream_probe", reached)
    monkeypatch.setattr(settings, "connect_notion_client_id", "bench-client")
    monkeypatch.setattr(settings, "connect_notion_client_secret", "bench-secret")
    monkeypatch.setattr(settings, "connect_notion_read_content_only", True)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    return []


def _built(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
    errors = [{"loc": ["body", "name"]}]
    return httpx.Response(422, json={"detail": {"code": "VALIDATION_FAILED", "errors": errors}})


async def test_a_cadence_the_deployment_refuses_withholds_the_arms_before_anyone_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The add refuses a cadence outside the option's bounds, below a pass's interval or
    above half the listing bound, and preflight reads the same bounds: the default, the
    kind's own, is taken at the default settings."""
    from server.knowledge.domain.kinds.base import LISTING_CADENCE

    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3_600)
    assert dso.CADENCE_OPTION == LISTING_CADENCE.key
    assert dso.CADENCE_S == LISTING_CADENCE.default and dso.cadence_refusal(dso.CADENCE_S) is None
    above = dso.cadence_refusal(3_600) or ""
    assert above.startswith("--observed-cadence-s 3,600: kind_options.listing_cadence_s: at most ")
    assert "1,800 s, half of knowledge_source_acl_stale_seconds" in above
    assert "900 to 86,400" in (dso.cadence_refusal(600) or "")  # the option's own bounds
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 1_200)
    assert "set at least 1,200 s" in (dso.cadence_refusal(1_000) or "")  # a pass's interval
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)

    seen = _reached(monkeypatch)
    w = dso.ObservedWorkload(200, 800, 5)
    run = _Run(transport=_transport(_built, seen), held={dso.NAME: _held(w)})
    flags = {
        "observed_presenters": w.presenters,
        "observed_items": w.items,
        "observed_access_sets": w.access_sets,
    }
    args = _args(**flags, observed_cadence_s=3_600)
    assert await dso._preflight(run, args) == above
    assert all(s.body.get("dry_run") or s.path.endswith("presenter_set") for s in seen)
    assert dso.describe(args).endswith(f"; {above}: withheld")
    # The same workload at the default cadence passes every check.
    assert await dso._preflight(run, _args(**flags)) is None


async def test_a_workload_the_deployments_rate_model_cannot_list_is_withheld_in_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployment's own model of the workload: each listing sends what the stored
    items take, or the longest listing's pages and one more, at the kind's published rate,
    four presenters at once, in the part of each cadence listings start in."""
    from server.knowledge.app import observed_cadence

    monkeypatch.setattr(observed_cadence, "listing_share", lambda: 0.5)
    monkeypatch.setattr(observed_cadence, "cadence_floor_s", lambda: 900)
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3_600)  # takes 1,800 s
    tiny = dso.ObservedWorkload(100, 300, 3)
    assert tiny.longest_listing() == max(len(tiny.listing(p)) for p in range(100))
    assert dso.listing_fit(tiny, 1_800) == (
        True,
        "the deployment lists 100 presenters of 4 requests each, at 2.86 a second on each "
        "presenter's account, at a cadence of 900 s or more; the source's is 1,800 s",
    )
    w = _w()
    stored = w.stored_items(dso.presenting(w))
    assert stored // 100 > w.longest_listing() // 100 + 1  # the stored items set the requests
    fits, figures = dso.listing_fit(w, 1_800)
    assert not fits and f"of {-(-stored // 100):,} requests each" in figures

    seen = _reached(monkeypatch)
    run = _Run(transport=_transport(_built, seen), held={dso.NAME: _held(w)})
    assert await dso._preflight(run, _args(observed_presenters=w.presenters)) == (
        f"{figures}: the source cannot list every presenter at its cadence"
    )
    assert all(s.body.get("dry_run") or s.path.endswith("presenter_set") for s in seen)


async def test_a_step_that_raises_stops_the_late_presenters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    obs = dso.Observed(_Run(), _held(_w(), signed_in=True), arms.ArmResult(), time.monotonic() + 60)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def t0() -> float:
        return 1_000.0

    async def nothing(*args: Any) -> None:
        return None

    async def late_presents(readable: dict[str, float | None]) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise

    async def next_pass(step: str, since: Any = None) -> int:
        if step == "changed-pass":
            await started.wait()
            raise ConnectionError("the presenter rows were not read")
        return 1

    for name, fake in {
        "wait_t0": t0,
        "first_pass": nothing,
        "next_pass": next_pass,
        "check_latest": nothing,
        "check_access_sets": nothing,
        "late_presents": late_presents,
    }.items():
        monkeypatch.setattr(obs, name, fake)
    with pytest.raises(ConnectionError):
        await obs.steps()
    assert stopped.is_set() and obs.done.is_set()


async def test_a_short_presenter_count_spends_no_mix_window() -> None:
    w = _w()
    held = _held(w, signed_in=True)
    held.set_up = True
    rows = [{"person": "sub-0", "state": "stopped"}]
    run = _Run(ch=_CH(("knowledge_source_presenters", rows)), held={dso.NAME: held})
    row = await dso.measure_observed(run, None)  # type: ignore[arg-type]
    assert row["verdict"] == "withheld" and run.windows == []
    assert row["reason"].startswith("presenters stopped by the listing pass: 1;")
    assert row["measured"]["stopped"] == 1


async def test_the_teardown_removes_the_source_and_keeps_the_admins_grant() -> None:
    w = _w()
    seen: list[_Sent] = []
    run = _Run(transport=_transport(_ok, seen), held={dso.NAME: _held(w)})
    report = await dso._teardown(run, _args())
    assert [s.path for s in seen].count("/v1/knowledge.source.remove") == 1
    revokes = [s.body for s in seen if s.path == "/v1/grants.revoke"]
    assert sorted(r["subject"] for r in revokes) == sorted(w.email(p) for p in range(w.presenters))
    assert {r["role"] for r in revokes} == {"viewer"}
    assert dso.ADMIN_EMAIL not in {r["subject"] for r in revokes}
    assert report["kept"] == [f"{dso.ADMIN_EMAIL} admin on {dso.OBS_NS}"]
    assert (report["revoked"], report["refused"], report["refusals"]) == (w.presenters, 0, [])


async def test_the_teardown_sends_a_revoke_again_after_a_429_and_counts_every_refusal() -> None:
    w = _w()
    seen: list[_Sent] = []
    limited: set[str] = set()

    def once_limited(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/grants.revoke" and body["subject"] not in limited:
            limited.add(body["subject"])
            return httpx.Response(429, headers={"Retry-After": "0"}, json={})
        return httpx.Response(200, json={})

    run = _Run(transport=_transport(once_limited, seen), held={dso.NAME: _held(w)})
    report = await dso._teardown(run, _args())
    revokes = Counter(s.body["subject"] for s in seen if s.path == "/v1/grants.revoke")
    assert set(revokes.values()) == {2} and len(revokes) == w.presenters
    assert (report["revoked"], report["refused"]) == (w.presenters, 0)

    def forbidden(request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if request.url.path == "/v1/grants.revoke":
            return httpx.Response(403, json={"detail": {"code": "FORBIDDEN"}})
        return httpx.Response(200, json={})

    run = _Run(transport=_transport(forbidden, []), held={dso.NAME: _held(w)})
    report = await dso._teardown(run, _args())
    assert (report["revoked"], report["refused"]) == (0, w.presenters)
    assert len(report["refusals"]) == dso.TEARDOWN_REFUSALS
