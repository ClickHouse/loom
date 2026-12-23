"""A page store source's unshare bound (`kind_options.unshare_bound_s`): the id pass that
retires a page unshared from the integration within it, over an in-memory page store
(`notion_fake`) and a clock the tests move; the smallest bound a source holds and the
refusal of a smaller one; the WARNING lines and the counter of a source past its bound;
and the gauge the alert reads, from ClickHouse and under Postgres."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth import machines
from server.clients import notion
from server.knowledge.api.models_sources import KnowledgeSourceKindOptions
from server.knowledge.app import source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import notion as kind
from server.knowledge.domain.kinds.notion import UnsharePass
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.sources import NOTION_UNSHARE_MIGRATION
from server.observability import metrics, otel_probes
from server.settings import settings
from tests.unit.notion_fake import Workspace, oid, under_page
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_sources import _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_notion_workspace_items import (
    PAGE,
    ROLLOUT,
    _added,
    _refusal,
    _rollout,
    _stored,
    _update,
)
from tests.unit.test_notion_workspace_items import store_answers as store_answers  # the fixture

ROOT = oid(1)
BOUND = 3600
TURN = timedelta(minutes=15)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Workspace:
    """A workspace source with a one-hour bound holding its root and three child pages,
    every one written."""
    w = Workspace().install(monkeypatch)
    w.source()
    w.sources[0] = dataclasses.replace(w.sources[0], kind_options={"unshare_bound_s": BOUND})
    w.add_page(ROOT, title="Handbook")
    for n in range(2, 5):
        w.add_page(oid(n), under_page(ROOT))
    for _ in range(10):
        _run()
        if w.detail()["traversal"]["phase"] == "done":
            break
    assert w.written() == {ROOT, oid(2), oid(3), oid(4)}
    return w


def _run() -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync())


def _pass(w: Workspace) -> dict[str, Any]:
    return w.detail()["unshare"]


def _turns(w: Workspace, n: int) -> None:
    for _ in range(n):
        w.now += TURN
        _run()


def _lookups(w: Workspace) -> list[str]:
    return [p.removeprefix("/pages/") for p in w.paths("GET") if p.startswith("/pages/")]


def test_an_unshared_page_leaves_within_the_bound_decided_by_its_lookup(world: Workspace) -> None:
    gone = oid(3)
    old = world.uri(gone)
    t0 = world.now
    world.unshared.add(gone)
    served_until = None
    while world.now < t0 + timedelta(seconds=2 * BOUND):
        world.now += TURN
        _run()
        if gone in world.written():
            served_until = world.now
    # The first pass due after t0, half a bound after the last one ended, retired it.
    assert served_until == t0 + TURN
    assert served_until < t0 + timedelta(seconds=BOUND)
    assert world.written() == {ROOT, oid(2), oid(4)}
    assert [(uri, d.mechanism) for uri, d in world.removals] == [(old, "lookup")]
    assert _pass(world)["step"] == "done"


def test_a_page_the_search_leaves_out_but_the_store_answers_is_kept(world: Workspace) -> None:
    hidden = oid(2)
    world.unlisted.add(hidden)
    world.ledger.clear()
    _turns(world, 2)
    assert _lookups(world) == [hidden]
    assert hidden in world.written() and world.removals == []
    assert _pass(world)["step"] == "done" and "missing" not in _pass(world)


def test_a_failed_lookup_retires_nothing_and_the_pass_asks_again(world: Workspace) -> None:
    gone = oid(4)
    world.unshared.add(gone)
    world.answers[f"/pages/{gone}"] = httpx.Response(503)
    _turns(world, 2)
    assert gone in world.written() and world.removals == []
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [gone])
    # Not done: the next turn asks again, whether or not half a bound has passed.
    del world.answers[f"/pages/{gone}"]
    world.ledger.clear()
    _turns(world, 1)
    assert _lookups(world) == [gone] and gone not in world.written()
    assert _pass(world)["step"] == "done"


def test_unread_document_heads_leave_every_lookup_to_the_next_turn(
    world: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    gone = oid(4)
    world.unshared.add(gone)
    real = source_sync.legal_holds.held_documents

    async def unread(*args: Any, **kw: Any) -> Any:
        raise HoldsUnreadable("down")

    monkeypatch.setattr(source_sync.legal_holds, "held_documents", unread)
    done_at = _pass(world)["done_at"]
    world.ledger.clear()
    _turns(world, 2)
    assert gone in world.written() and world.removals == [] and _lookups(world) == []
    # Not done: no lookup was decided.
    assert (_pass(world)["step"], _pass(world)["missing"]) == ("lookup", [gone])
    assert _pass(world)["done_at"] == done_at
    monkeypatch.setattr(source_sync.legal_holds, "held_documents", real)
    _turns(world, 1)
    assert _lookups(world) == [gone] and gone not in world.written()
    assert _pass(world)["step"] == "done"


def test_pages_past_the_lookup_cap_wait_their_turn_and_count_once_late(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    caplog.set_level(logging.WARNING, logger="loom.knowledge.source_sync")
    t0 = world.now
    unshared = [oid(2), oid(3), oid(4)]
    world.unshared.update(unshared)
    retired_at: dict[str, datetime] = {}
    overdue_at: list[datetime] = []
    for _ in range(6):
        caplog.clear()
        _turns(world, 1)
        retired_at = {i: world.now for i in unshared if i not in world.written()} | retired_at
        if any("overdue" in r.getMessage() for r in caplog.records):
            overdue_at.append(world.now)
        if world.now == t0 + timedelta(minutes=60):
            # Three stored pages: a pass looks up one of them, and leaves the rest.
            assert (_pass(world)["deferred"], _pass(world)["deferred_since"]) == (
                1,
                t0.isoformat(),
            )
            shown = kind.unshare_shown(world.detail(), BOUND, world.now)
            assert shown is not None and shown["deferred"] == 1
    # One a pass, every half bound, starting after the page the last pass reached.
    assert retired_at == {
        oid(2): t0 + timedelta(minutes=30),
        oid(3): t0 + timedelta(minutes=60),
        oid(4): t0 + timedelta(minutes=90),
    }
    # Waiting past the bound, counted from the pass before the one that first left them:
    # overdue until the pass that leaves none, and its retirement counted late.
    assert overdue_at == [t0 + timedelta(minutes=75)]
    assert missed == [1] and _pass(world)["missed"] == 1
    assert (_pass(world)["deferred"], _pass(world)["deferred_since"]) == (0, "")


def test_a_rate_limit_mid_search_resumes_from_its_cursor_with_the_ids_kept(
    world: Workspace,
) -> None:
    for n in range(10, 160):
        world.add_page(oid(n), under_page(ROOT))
    asyncio.run(source_sync.run_sync(full=True))
    for _ in range(20):
        if world.detail()["traversal"]["phase"] == "done":
            break
        _run()
    assert len(world.written()) == 154
    asked: list[str] = []
    limited: list[str] = []

    def second_page(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["filter"]["value"] == "page":
            asked.append(str(body.get("start_cursor") or ""))
        if body.get("start_cursor") == "100" and not limited:
            limited.append("100")  # the first request of the second page alone
            return httpx.Response(429)
        return world._search(body)

    world.answers["/search"] = second_page
    # Pages the search lists that the source does not store are not kept.
    for n in range(300, 305):
        world.add_page(oid(n))
    world.now += timedelta(seconds=BOUND)
    _run()
    held = _pass(world)
    assert world.detail()["status"] == "rate_limited"
    assert (held["step"], held["cursor"]) == ("pages", "100")
    seen = world.detail()["unshare_seen"]
    assert len(seen) == 95 and set(seen) <= world.written()
    asked.clear()
    _run()
    # The turn's own reading of the changes starts at the first page; the pass goes on
    # from its cursor.
    assert asked == ["", "100"]
    assert _pass(world)["step"] == "done" and len(world.written()) == 154
    assert world.detail()["unshare_seen"] == {}


def test_an_overdue_pass_and_a_late_retirement_each_log_the_source_never_a_page(
    world: Workspace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    missed: list[int] = []
    monkeypatch.setattr(metrics, "record_unshare_bound_missed", missed.append)
    gone = oid(2)
    world.unshared.add(gone)
    world.answers["/search"] = httpx.Response(503)
    caplog.set_level(logging.INFO, logger="loom.knowledge.source_sync")
    _turns(world, 5)  # 75 minutes: past the bound with the pass stuck in its search
    overdue = [r.getMessage() for r in caplog.records if "overdue" in r.getMessage()]
    assert overdue and all("acme/eng-acme/wiki" in m for m in overdue)
    assert _pass(world)["due_by"]
    del world.answers["/search"]
    caplog.clear()
    _turns(world, 1)
    assert gone not in world.written() and missed == [1] and _pass(world)["missed"] == 1
    late = [
        r for r in caplog.records if r.levelno == logging.WARNING and "retired" in r.getMessage()
    ]
    assert [r.getMessage().split(" pages ")[0] for r in late] == [
        "unshare pass of acme/eng-acme/wiki retired 1"
    ]
    for record in caplog.records:
        assert gone not in record.getMessage() and gone.replace("-", "") not in record.getMessage()


def test_a_database_row_unshared_before_a_full_turn_is_looked_up_once_and_retired_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = Workspace().install(monkeypatch)
    database, data_source = oid(1, "d"), oid(1, "5")
    w.source()
    w.sources[0] = dataclasses.replace(
        w.sources[0],
        items=[{"type": "database", "id": database}],
        kind_options={"unshare_bound_s": BOUND},
    )
    w.add_page(ROOT, title="Handbook")
    w.add_database(database, ROOT, [data_source])
    rows = [oid(n, "6") for n in range(1, 4)]
    for row in rows:
        w.add_row(row, data_source)
    _run()
    assert w.written() == set(rows)
    gone = rows[1]
    old = w.uri(gone)
    w.unshared.add(gone)
    w.ledger.clear()
    w.now += timedelta(seconds=BOUND // 2)
    asyncio.run(source_sync.run_sync(full=True))
    # A full listing, which no longer has the row; the id pass looked it up and retired
    # it, and the listing's retirement left it.
    assert [q.get("filter") for q in w.queries(data_source)] == [None]
    assert _lookups(w) == [gone]
    assert [(uri, d.mechanism) for uri, d in w.removals] == [(old, "lookup")]
    assert w.written() == {rows[0], rows[2]} and _pass(w)["step"] == "done"


def test_the_smallest_bound_two_passes_fit_in_a_quarter_of_the_rate_and_the_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert kind.unshare_min_bound(50_000, 3.0) == 2700
    assert kind.unshare_min_bound(200_000, 3.0) == 10_680
    assert kind.unshare_min_bound(50_000, notion.DOCUMENTED.rps) == 2820
    # A pass runs only in a sync turn: twice the 900 s interval plus a 600 s sync pass.
    assert kind.unshare_turn_floor_s() == 2400
    assert kind.unshare_min_bound(0, 3.0) == kind.unshare_min_bound(10_000, 3.0) == 2400
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 3600)
    assert kind.unshare_min_bound(50_000, 3.0) == 7800
    assert kind.lookup_cap(0) == 0 and kind.lookup_cap(1) == 1 and kind.lookup_cap(1000) == 40


def test_a_stored_pass_reads_back_whatever_the_state_holds() -> None:
    assert UnsharePass.of(None) == UnsharePass()
    assert UnsharePass.of({"step": "elsewhere", "cursor": "7"}) == UnsharePass()
    odd = UnsharePass.of({"step": "lookup", "missing": ["a", 3, None], "pages": 2})
    assert (odd.step, odd.missing, odd.pages) == ("lookup", ["a"], 2)
    # A field of another type than the pass writes starts a fresh pass.
    assert UnsharePass.of({"step": "lookup", "pages": "x"}) == UnsharePass()
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    done = UnsharePass(done_at=(now - timedelta(minutes=29)).isoformat())
    assert not kind.unshare_due(done, BOUND, now)
    assert kind.unshare_due(done, BOUND, now + timedelta(minutes=1))
    assert kind.unshare_due(dataclasses.replace(done, step="pages"), BOUND, now)


def test_the_option_takes_15_minutes_to_7_days_and_every_entry_answers_it() -> None:
    assert kinds.parse_kind_options("notion", {"unshare_bound_s": 7200}, prior={}) == {
        "unshare_bound_s": 7200
    }
    for refused in (899, 604_801, True, "7200", 7200.5):
        with pytest.raises(Exception, match="unshare_bound_s"):
            kinds.parse_kind_options("notion", {"unshare_bound_s": refused}, prior={})
    with pytest.raises(ValueError):
        KnowledgeSourceKindOptions(unshare_bound_s=899)
    src = Workspace().source()
    assert kinds.entry_options(src) == {"author_tags": None, "unshare_bound_s": 21_600}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The highest migration every live process runs."""
    state: dict[str, Any] = {"at": NOTION_UNSHARE_MIGRATION}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def test_an_update_below_what_the_rate_budget_meets_is_refused_naming_the_smallest(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    asyncio.run(_added([{"type": "page", "id": PAGE}]))
    key = next(iter(fake.rows))
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], rate_budget={"declared_rps": 3.0, "burst": 1}
    )
    fake.documents["wiki"] = 50_000
    detail = _refusal(_update(kind_options={"unshare_bound_s": 1800}))
    assert (detail["code"], detail["reason"], detail["smallest_s"]) == (
        "VALIDATION_FAILED",
        "cadence_unmeetable",
        2700,
    )
    assert detail["message"] == (
        "unshare_bound_s: an id pass runs in this source's sync turns, 900 s apart at the "
        "least, and lists its 50,000 pages within a quarter of its rate budget; set at least "
        "2,700 s"
    )
    assert "unshare_bound_s" not in _stored(fake).kind_options
    asyncio.run(_update(kind_options={"unshare_bound_s": 2700}))
    assert _stored(fake).kind_options["unshare_bound_s"] == 2700
    # A small source holds no bound below what its sync turns hold.
    fake.documents["wiki"] = 40
    assert _refusal(_update(kind_options={"unshare_bound_s": 2340}))["smallest_s"] == 2400
    # Before every process runs the build that holds the bound, the option is not set.
    fleet["at"] = NOTION_UNSHARE_MIGRATION - 1
    assert _rollout(_update(kind_options={"unshare_bound_s": 7200})) == ROLLOUT
    assert _stored(fake).kind_options["unshare_bound_s"] == 2700


def test_an_add_below_what_the_sync_turns_hold_is_refused(
    fake: _Store, fleet: dict[str, Any], store_answers: list[str]
) -> None:
    page = [{"type": "page", "id": PAGE}]
    detail = _refusal(_added(page, kind_options={"unshare_bound_s": 900}))
    assert (detail["reason"], detail["smallest_s"]) == ("cadence_unmeetable", 2400)
    assert not fake.rows
    asyncio.run(_added(page, kind_options={"unshare_bound_s": 2400}))
    assert _stored(fake).kind_options["unshare_bound_s"] == 2400


def test_an_entry_shows_the_pass_against_the_bound(world: Workspace) -> None:
    _run()  # a turn counts the pages it read before its writes
    src = world.sources[0]
    state = world.states["wiki"]
    detail = json.loads(state["detail"])
    later = world.now + timedelta(minutes=12)
    shown = app._shown_sync(src, state, detail, later, details=True, excluded=())
    assert shown.unshare is not None
    assert (shown.unshare.bound_s, shown.unshare.pass_age_s, shown.unshare.pages) == (
        BOUND,
        720,
        4,
    )
    assert shown.unshare.smallest_bound_s == kind.unshare_turn_floor_s()
    other = dataclasses.replace(src, kind="gdrive", items=[])
    assert app._shown_sync(other, state, detail, later, details=True, excluded=()).unshare is None
    # A source this build does not serve shows no count of its copies.
    mirrored = dataclasses.replace(src, access="mirrored")
    assert (
        app._shown_sync(mirrored, state, detail, later, details=True, excluded=()).unshare is None
    )


def test_the_gauge_reads_the_furthest_source_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    dues = ["2026-12-15T11:00:00+00:00", "2026-12-15T13:00:00+00:00", "", "not a time"]
    assert otel_probes._unshare_series(dues, now) == [(3600.0, {})]
    assert otel_probes._unshare_series(dues[1:], now) == [(0.0, {})]
    assert otel_probes._unshare_series(["", "2026-12-15T11:00:00"], now) == []

    class _Client:
        sql = ""

        def query(self, sql: str) -> Any:
            _Client.sql = sql
            return type("R", (), {"result_rows": [(d,) for d in dues[:2]]})()

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    assert otel_probes._probe_unshare(now) == {"unshare_overdue_s": [(3600.0, {})]}
    assert "source_kind = 'notion'" in _Client.sql
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", False)
    assert otel_probes._probe_unshare(now) == {"unshare_overdue_s": []}


def test_under_postgres_a_sync_pass_feeds_the_gauge(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg, pg_cursors
    from server.knowledge.store import pg_sources
    from server.knowledge.workers import source_sync as sync_worker

    now = datetime(2026, 12, 15, 12, tzinfo=UTC)

    def _frozen() -> Any:
        raise AssertionError("a read of ClickHouse's frozen copy")

    async def _details(consumer: str, kind: str, *, limit: int) -> list[str]:
        if kind != "notion":
            return []
        held = {"unshare": {"step": "done", "due_by": "2026-12-15T11:30:00+00:00"}}
        return [json.dumps(held), json.dumps({"unshare": "x"}), "not an object"]

    async def _copied(record: str) -> None:
        return None

    async def _sync() -> source_sync.PassResult:
        return source_sync.PassResult()

    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_cursors, "require_done", _copied)
    monkeypatch.setattr(pg_sources, "active_details", _details)
    monkeypatch.setattr(sync_worker, "run_sync", _sync)
    monkeypatch.setattr(otel_probes, "_probe_client", _frozen)
    monkeypatch.setattr(otel_probes, "_unshare", None)
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: False)
    probe = otel_probes._state_gauge_probes()["unshare_probe"]
    assert not probe.reads_here() and probe(now) is None
    assert asyncio.run(sync_worker.run_pass()) == source_sync.PassResult()
    assert probe.reads_here()
    assert probe(now) == {"unshare_overdue_s": [(1800.0, {})]}
