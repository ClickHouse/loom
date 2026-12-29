"""The daily advice leg over fake stores: one generation of one row per source still
registered, a marker row when no move holds, a failed read cancelling the others and
carrying the stored moves while their figures stand, no reads counted until answers
wrote receipts over a whole window, the namespace's lease and the pass's deadline, the
statement deadline and the org's context over the reads, nothing written before the
replicas run the stats table's migration, the governance pass running the leg last, and
`clear` after an admin's mode change or a Drive source's new window."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core import ch, leases
from server.core.errors import BackendUnavailableError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import (
    catalog_admin,
    catalog_stats,
    contract_view,
    mode_advice,
    sources,
)
from server.knowledge.domain import modes
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET, CardContract
from server.knowledge.domain.mode_advice import Advice, Move, advice_json, parse_advice
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import (
    Contract,
    DataSet,
    LagBounds,
    QualificationReport,
    Terms,
    Word,
    WordResult,
    capabilities_from,
)
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.workers import source_governance
from server.live.app.broker import LegSignals
from server.llm import customer
from server.workers import pass_context
from tests.unit import test_knowledge_sources as registry
from tests.unit.card_world import CardWorld, update
from tests.unit.card_world import src as card_src
from tests.unit.card_world import world as world  # the fixture
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ORG, NS = "acme", "eng"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DIGEST = "e" * 64
WORDS: tuple[Word, ...] = ("listing", "list_changes", "removal_evidence", "live_ops")
BOUNDS = LagBounds(content_s=900, permissions_s=3600, discoverability_s=3600, deletion_s=86400)
BUSY = LegSignals(
    calls=1800, p95_share=0.6, rate_limited_share=0.0, identity_skips=2, repeat_share=0.0
)
COVERED = {"first_full_at": (NOW - timedelta(days=60)).isoformat()}
RECORDED = NOW - timedelta(days=40)  # answers have written receipts since: a whole window


def _src(name: str, **over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": name,
        "kind": "web",
        "source_id": f"s-{name}",
    }
    return KnowledgeSource(**(fields | over))


def _standing(choice: Rung | None, data_sets: Iterable[str] = ("documents",)) -> Any:
    held = frozenset(WORDS)
    report = QualificationReport(
        DIGEST, "offline", "v1", tuple(WordResult(w, "proven", "", "f") for w in held), NOW
    )
    caps = capabilities_from(held, report, DIGEST)
    sets = tuple(DataSet(n, held) for n in data_sets)
    terms = Terms("allowed")
    flags = modes.ModeFlags(team_namespace=False, access="namespace")
    contract = Contract(
        version=2,
        engine="native",
        data_sets=sets,
        capabilities=caps,
        lag_bounds=BOUNDS,
        terms=terms,
        credential_mode="service",
        rate_budget=None,
    )
    found = tuple((ds, choice, modes.mode(caps, ds, terms, choice, **flags)) for ds in sets)
    return contract_view.Standing(
        _src("docs"), {}, CardContract(), contract, None, terms, BOUNDS, flags, None, found
    )


@dataclass
class _Reads:
    sources: list[KnowledgeSource]
    inactive: set[tuple[str, str]] = field(default_factory=set)

    async def active_sources(self) -> list[KnowledgeSource]:
        return self.sources

    async def inactive_namespaces(self, pairs: Any) -> set[tuple[str, str]]:
        return {p for p in pairs if p in self.inactive}


@dataclass
class _World:
    """The stores the leg reads and writes, by source name where they differ."""

    standings: dict[str, Any] = field(default_factory=dict)
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    legs: dict[str, LegSignals] = field(default_factory=dict)
    reads: dict[str, int] = field(default_factory=dict)
    costs: dict[str, tuple[float, float]] = field(default_factory=dict)
    advised: dict[tuple[str, str, str], datetime] = field(default_factory=dict)
    newest: dict[tuple[str, str], tuple[datetime, str]] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)  # reads that fail in every namespace
    broken: set[tuple[str, str]] = field(default_factory=set)  # (read, namespace) that fail
    hang: set[str] = field(default_factory=set)  # reads that answer only when cancelled
    cancelled: list[str] = field(default_factory=list)
    receipts: bool = True  # answers write their receipts
    registry: list[KnowledgeSource] = field(default_factory=list)  # registered at the write
    retired: set[str] = field(default_factory=set)  # sources removed since the pass read them
    now: datetime = NOW
    busy: bool = False
    fleet: bool = True  # every live replica runs the stats table's migration
    written: list[list[dict[str, Any]]] = field(default_factory=list)
    asked: dict[str, Any] = field(default_factory=dict)
    seen: list[tuple[str, float | None, str]] = field(default_factory=list)
    billed: set[tuple[str, str]] = field(default_factory=set)  # the org context of each read
    events: list[tuple[str, int]] = field(default_factory=list)
    leases: list[str] = field(default_factory=list)

    async def note(self, name: str, namespace: str = NS) -> None:
        """A read ran: under which statement deadline and query tag."""
        self.seen.append((name, ch.statement_timeout_var.get(), ch.current_query_tag()))
        who = customer.attribution()
        self.billed.add((who.org, who.namespace))
        if name in self.fail or (name, namespace) in self.broken:
            raise RuntimeError(f"the {name} read failed")
        if name in self.hang:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.append(name)
                raise

    def stored(self) -> dict[tuple[str, str], tuple[datetime, str]]:
        """{(source id, kind): its newest row}: the seeded ones, then each write's."""
        out = dict(self.newest)
        for rows in self.written:
            out |= {(r["source_id"], r["kind"]): (r["computed_at"], r["body"]) for r in rows}
        return out

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _World:
        store, signals = mode_advice.catalog_store, mode_advice.mode_signals

        async def advised_at(orgs: Any) -> Any:
            written = [r for rows in self.written for r in rows]
            return self.advised | {
                (r["org"], r["namespace"], r["source_id"]): r["computed_at"] for r in written
            }

        async def newest_of(org: str, ns: str, ids: Any, kinds: Any) -> Any:
            await self.note("newest", ns)
            return {k: v for k, v in self.stored().items() if k[0] in ids}

        async def read_shown_cards(org: str, ns: str, keys: Any) -> Any:
            await self.note("cards", ns)
            return {k: {} for k in keys}

        async def read_states_of(org: str, sources: Any) -> Any:
            await self.note("sync_states")
            return {
                (ns, name): {"detail": json.dumps(self.details.get(name, {}))}
                for ns, name in sources
            }

        async def active_sources_in(org: str, namespaces: list[str]) -> Any:
            await self.note("registered", namespaces[0])
            return [
                s for s in self.registry if s.namespace in namespaces and s.name not in self.retired
            ]

        async def write_stats(rows: Any) -> None:
            if rows:  # as the store: no rows, no insert
                self.written.append([dict(r) for r in rows])

        async def source_reads(org: str, ns: str, ids: Any, *, days: int) -> Any:
            await self.note("receipts", ns)
            self.asked["receipts"] = list(ids)
            return {i: n for i, n in self.reads.items() if i in ids}

        async def source_costs(org: str, ns: str, ids: Any, *, days: int) -> Any:
            await self.note("sync_cost", ns)
            self.asked["costs"] = (list(ids), days)
            return {i: c for i, c in self.costs.items() if i in ids}

        async def leg_signals(org: str, ns: str, *, days: int, lags: Any) -> Any:
            await self.note("live_legs", ns)
            self.asked["lags"] = dict(lags)
            return self.legs

        @contextlib.asynccontextmanager
        async def cluster_lease(name: str, **_: Any) -> AsyncIterator[None]:
            if self.busy:
                raise leases.LeaseBusy(name)
            self.leases.append(name)
            yield

        def standing(src: KnowledgeSource, detail: Any, stored: Any) -> Any:
            return self.standings[src.name]

        async def work_refused() -> list[str]:
            return []

        async def require_stats_fleet() -> bool:
            return self.fleet

        monkeypatch.setattr(store, "advised_at", advised_at)
        monkeypatch.setattr(store, "newest_of", newest_of)
        monkeypatch.setattr(store, "read_shown_cards", read_shown_cards)
        monkeypatch.setattr(store, "write_stats", write_stats)
        monkeypatch.setattr(store, "source_costs", source_costs)
        monkeypatch.setattr(mode_advice.source_store, "read_states_of", read_states_of)
        monkeypatch.setattr(mode_advice.source_store, "active_sources_in", active_sources_in)
        monkeypatch.setattr(signals, "source_reads", source_reads)
        monkeypatch.setattr(mode_advice.broker, "leg_signals", leg_signals)
        monkeypatch.setattr(mode_advice.leases, "cluster_lease", cluster_lease)
        monkeypatch.setattr(mode_advice.contract_view, "standing", standing)
        monkeypatch.setattr(mode_advice.org_registry, "work_refused", work_refused)
        monkeypatch.setattr(catalog_stats, "require_stats_fleet", require_stats_fleet)
        monkeypatch.setattr(mode_advice.read_receipts, "recording", lambda: self.receipts)
        monkeypatch.setattr(mode_advice, "utc_now", lambda: self.now)
        monkeypatch.setattr(
            mode_advice.metrics, "record_mode_advice", lambda e, n=1: self.events.append((e, n))
        )
        return self

    def bodies(self) -> dict[str, Advice | None]:
        """The one generation written, by source name."""
        (rows,) = self.written
        return {r["source_name"]: parse_advice(r["body"]) for r in rows}

    def last(self) -> dict[str, Advice | None]:
        """The newest generation written, by source name."""
        return {r["source_name"]: parse_advice(r["body"]) for r in self.written[-1]}

    def recorded(self, *srcs: KnowledgeSource) -> None:
        """A generation of none two days old for each of `srcs`, from runs that saw
        answers write receipts since RECORDED."""
        stored = advice_json(Advice(30, read_at=NOW - timedelta(days=2), receipts_since=RECORDED))
        self.newest |= {(s.source_id, "advice"): (NOW - timedelta(days=2), stored) for s in srcs}


@pytest.fixture
def world_(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World().install(monkeypatch)


def _advise(world: _World, srcs: list[KnowledgeSource]) -> int | None:
    world.registry = list(srcs)
    return asyncio.run(mode_advice.advise_namespace(ORG, NS, srcs))


def test_a_busy_slow_live_source_is_advised_and_a_quiet_one_gets_a_marker(
    world_: _World,
) -> None:
    busy, quiet = _src("issues"), _src("wiki")
    world_.standings = {"issues": _standing(Rung("live")), "wiki": _standing(Rung("live"))}
    world_.legs = {busy.source_id: BUSY}
    assert _advise(world_, [busy, quiet]) == 1
    (rows,) = world_.written
    assert {r["kind"] for r in rows} == {"advice"} and {r["computed_at"] for r in rows} == {NOW}
    assert all(
        (r["namespace"], r["home_namespace"], r["agent"], r["user_id"], r["session_id"])
        == (NS, NS, "-", "-", "-")
        for r in rows
    )
    bodies = world_.bodies()
    # The marker: advised, no move; receipts seen written from now on.
    assert bodies["wiki"] == Advice(30, read_at=NOW, receipts_since=NOW)
    advice = bodies["issues"]
    assert advice is not None
    (move,) = advice.moves
    assert (move.rule, move.to, move.reasons) == (
        "promote_index",
        Rung("index"),
        ("reads_high", "latency_over_share"),
    )
    assert move.signals["live_calls_per_day"] == 60.0 and move.signals["identity_skips"] == 2.0
    assert world_.events == [("issued", 1), ("dismissed", 0)]
    assert world_.leases == [f"mode-advice:{ORG}:{NS}"]
    # Each source's lag is its permission bound.
    assert world_.asked["lags"] == {busy.source_id: 3600, quiet.source_id: 3600}


def test_a_failed_read_cancels_the_others_and_carries_the_stored_advice_for_a_day(
    world_: _World,
) -> None:
    advised, fresh = _src("issues"), _src("fresh")
    world_.standings = {"issues": _standing(Rung("live")), "fresh": _standing(Rung("live"))}
    world_.legs = {advised.source_id: BUSY}
    world_.registry = [advised, fresh]
    stored = _stored(_move(DEFAULT_DATA_SET, Rung("index")))
    world_.newest = {(advised.source_id, "advice"): stored}
    world_.fail, world_.hang = {"receipts"}, {"sync_cost", "live_legs"}

    async def advise() -> list[str]:
        with pytest.raises(BackendUnavailableError, match="the receipts read failed: Runtime"):
            await mode_advice.advise_namespace(ORG, NS, [advised, fresh])
        return sorted(world_.cancelled)

    # The reads still running are cancelled before the call ends, never left behind it.
    assert asyncio.run(asyncio.wait_for(advise(), 5)) == ["live_legs", "sync_cost"]
    # The stored moves stand unchanged, the marker where none was, none is dismissed...
    (rows,) = world_.written
    assert {r["source_name"]: (r["computed_at"], r["body"]) for r in rows} == {
        "issues": (NOW, stored[1]),
        "fresh": (NOW, advice_json(Advice(30, receipts_since=NOW))),
    }
    assert world_.events == []
    # ...and the namespace waits a day, as one advised does.
    world_.fail, world_.hang = set(), set()
    assert _advise(world_, [advised, fresh]) is None
    world_.now = NOW + timedelta(days=1)
    assert _advise(world_, [advised, fresh]) == 1


def test_a_read_failing_day_after_day_keeps_the_moves_only_while_their_figures_stand(
    world_: _World,
) -> None:
    src = _src("issues")
    world_.standings = {"issues": _standing(Rung("live"))}
    given = replace(_given(_move(DEFAULT_DATA_SET, Rung("index"))), read_at=NOW - timedelta(days=4))
    world_.newest = {(src.source_id, "advice"): (NOW - timedelta(days=1), advice_json(given))}
    world_.fail = {"live_legs"}

    def failed_day(n: int) -> Advice | None:
        world_.now = NOW + timedelta(days=n)
        with pytest.raises(BackendUnavailableError):
            _advise(world_, [src])
        return world_.last()["issues"]

    # The moves stand, still dated when their figures were read, through two failed days...
    assert failed_day(0) == given and failed_day(1) == given
    # ...until those figures are as old as a catalogue count stands.
    assert failed_day(2) == Advice(30, receipts_since=RECORDED)
    assert world_.events == []


def test_reads_are_counted_only_once_answers_wrote_receipts_over_a_whole_window(
    world_: _World,
) -> None:
    src = _src("archive")
    world_.standings = {"archive": _standing(None)}  # read at index
    world_.details = {"archive": COVERED}
    world_.costs = {src.source_id: (4.0, 2.0)}

    def day(n: int, *, receipts: bool = True) -> tuple[int | None, datetime | None]:
        world_.receipts, world_.now = receipts, NOW + timedelta(days=n)
        moves = _advise(world_, [src])
        advice = world_.last()["archive"]
        assert advice is not None
        return moves, advice.receipts_since

    # Idle and costly by its receipts, which are not written: no move drops its copies,
    # and no receipts statement is sent.
    assert day(0, receipts=False) == (0, None) and world_.asked["receipts"] == []
    # Written from day 1, off on day 2, written again from day 3: the receipts cover a
    # whole window on day 33 alone, and only then are they asked for.
    assert day(1) == (0, NOW + timedelta(days=1))
    assert day(2, receipts=False) == (0, None)
    assert day(3) == (0, NOW + timedelta(days=3))
    assert day(32) == (0, NOW + timedelta(days=3)) and world_.asked["receipts"] == []
    assert day(33) == (1, NOW + timedelta(days=3))
    assert world_.asked["receipts"] == [src.source_id]
    advice = world_.last()["archive"]
    assert advice is not None and [m.rule for m in advice.moves] == ["demote_live"]
    assert advice.moves[0].signals["sync_cost_usd"] == 6.0


def test_a_source_still_backfilling_or_mirrored_is_not_demoted(world_: _World) -> None:
    fresh = _src("fresh")
    mirrored = _src("private", access=MIRRORED_ACCESS)
    world_.standings = {"fresh": _standing(None), "private": _standing(None)}
    world_.details = {"fresh": {"first_full_at": NOW.isoformat()}, "private": COVERED}
    world_.costs = {s.source_id: (10.0, 0.0) for s in (fresh, mirrored)}
    world_.recorded(fresh, mirrored)
    assert _advise(world_, [fresh, mirrored]) == 0
    # A mirrored source's reads and spend are its mirror's: not asked for here.
    assert world_.asked["receipts"] == [fresh.source_id]
    assert world_.asked["costs"] == ([fresh.source_id], 30)


def test_a_source_with_two_data_sets_is_given_no_move(world_: _World) -> None:
    src = _src("tracker")
    world_.standings = {"tracker": _standing(Rung("live"), ("issues", "comments"))}
    world_.legs = {src.source_id: BUSY}
    assert _advise(world_, [src]) == 0


def test_the_reads_run_under_the_statement_deadline_and_the_query_tag(world_: _World) -> None:
    world_.standings = {"issues": _standing(Rung("live"))}
    _advise(world_, [_src("issues")])
    names = {name for name, _, _ in world_.seen}
    assert names == {
        "newest",
        "cards",
        "sync_states",
        "receipts",
        "sync_cost",
        "live_legs",
        "registered",
    }
    assert {(s, tag) for _, s, tag in world_.seen} == {(60.0, "knowledge.mode_advice")}
    # In the org's context, so the statements are the org's usage.
    assert world_.billed == {(ORG, NS)}


def test_a_source_removed_or_replaced_since_the_pass_read_it_gets_no_row(
    world_: _World,
) -> None:
    kept, gone = _src("issues"), _src("wiki")
    world_.standings = {"issues": _standing(Rung("live")), "wiki": _standing(Rung("live"))}
    world_.legs = {kept.source_id: BUSY, gone.source_id: BUSY}
    world_.registry = [kept, _src("wiki", source_id="s-wiki-2")]  # replaced under its name
    assert asyncio.run(mode_advice.advise_namespace(ORG, NS, [kept, gone])) == 1
    assert [r["source_name"] for r in world_.written[-1]] == ["issues"]
    assert world_.events == [("issued", 1), ("dismissed", 0)]
    # A namespace's erasure retires its sources first: no row lands after it.
    world_.retired, world_.written = {"issues", "wiki"}, []
    assert _advise(world_, [kept, gone]) is None
    assert world_.written == []


def test_a_namespace_advised_since_the_pass_looked_is_not_advised_again(
    world_: _World,
) -> None:
    src = _src("issues")
    world_.standings = {"issues": _standing(Rung("live"))}
    world_.newest = {(src.source_id, "advice"): (NOW - timedelta(hours=1), advice_json(Advice(30)))}
    assert _advise(world_, [src]) is None
    assert world_.written == []


def _pass(world: _World, srcs: list[KnowledgeSource], stop_at: float) -> mode_advice.Tally:
    world.standings = {s.name: _standing(Rung("live")) for s in srcs}
    world.registry = list(srcs)
    return asyncio.run(mode_advice.run_pass(_Reads(srcs), stop_at=stop_at))  # type: ignore[arg-type]


def test_a_namespace_whose_read_keeps_failing_waits_a_day_and_the_next_is_advised(
    world_: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        mode_advice.pass_context, "note_failure", lambda e, what: noted.append((what, str(e)))
    )
    failing, fine = _src("a", namespace="a-failing"), _src("b", namespace="b-fine")
    world_.broken = {("live_legs", "a-failing")}
    # Each pass starts one namespace: the clock passes the stop after the first.
    clock = iter([10.0, 200.0, 10.0, 10.0, 200.0])
    monkeypatch.setattr(mode_advice, "time", SimpleNamespace(monotonic=lambda: next(clock)))

    def advised() -> list[str]:
        return [rows[0]["namespace"] for rows in world_.written]

    _pass(world_, [failing, fine], stop_at=100.0)
    assert advised() == ["a-failing"]  # its stored advice carried
    world_.now = NOW + timedelta(hours=1)
    tally = _pass(world_, [failing, fine], stop_at=100.0)
    # The failing namespace waits a day, so the other one starts.
    assert advised() == ["a-failing", "b-fine"] and tally.namespaces == 1
    world_.now = NOW + timedelta(days=1, hours=1)
    _pass(world_, [failing, fine], stop_at=100.0)
    # The oldest again a day on: it fails again and waits another day.
    assert advised() == ["a-failing", "b-fine", "a-failing"]
    assert noted == [("mode advice", "the live_legs read failed: RuntimeError")] * 2


def test_nothing_is_read_or_written_before_the_replicas_run_the_stats_migration(
    world_: _World,
) -> None:
    world_.fleet = False
    tally = _pass(world_, [_src("issues")], stop_at=time.monotonic() + 60)
    assert tally.counts() == {"advice_namespaces": 0, "advice_moves": 0}
    assert world_.written == [] and world_.seen == []


def test_a_held_lease_skips_the_namespace(world_: _World) -> None:
    world_.busy = True
    tally = _pass(world_, [_src("issues")], stop_at=time.monotonic() + 60)
    assert tally.counts() == {"advice_namespaces": 0, "advice_moves": 0}
    assert world_.written == []


def test_due_namespaces_go_oldest_first_and_none_starts_past_the_stop(
    world_: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _src("old", namespace="a-old")
    never = _src("never", namespace="b-never")
    late = _src("late", namespace="c-late")
    recent = _src("recent", namespace="d-recent")
    world_.advised = {
        (ORG, "a-old", old.source_id): NOW - timedelta(days=2),
        (ORG, "c-late", late.source_id): NOW - timedelta(days=1, hours=1),
        (ORG, "d-recent", recent.source_id): NOW - timedelta(hours=2),
    }
    clock = iter([10.0, 20.0, 200.0])
    # The leg's clock alone: the event loop keeps the real one.
    monkeypatch.setattr(mode_advice, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    tally = _pass(world_, [old, never, late, recent], stop_at=100.0)
    # The never-advised namespace first, then the oldest; the third due one would start
    # past the stop, and the recent one is not due.
    assert [rows[0]["namespace"] for rows in world_.written] == ["b-never", "a-old"]
    assert tally.namespaces == 2


def _legs(
    monkeypatch: pytest.MonkeyPatch, advice: mode_advice.Tally, *, failing: Collection[str] = ()
) -> list[tuple[str, float | None]]:
    """The governance pass's legs stubbed, each noting a failure when `failing` names it
    (the floor count raises, as its read does, and the pass notes it); the legs run, in
    order, with the stop each was given."""
    order: list[tuple[str, float | None]] = []

    def leg(name: str, answer: Any) -> Any:
        async def run(*_: Any, stop_at: float | None = None, **__: Any) -> Any:
            order.append((name, stop_at))
            if name in failing:
                pass_context.note_failure(RuntimeError(name), name)
            return answer

        return run

    async def none_overdue(**_: Any) -> int:
        return 0

    async def floor(*, stop_at: float) -> int:
        order.append(("floor", stop_at))
        if "floor" in failing:
            raise RuntimeError("floor")
        return 0

    monkeypatch.setattr(source_governance, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    monkeypatch.setattr(
        source_governance.revocation_purge,
        "run_leg",
        leg("revocation", source_governance.revocation_purge.Tally()),
    )
    monkeypatch.setattr(source_governance.revocation_queue, "overdue", none_overdue)
    monkeypatch.setattr(
        source_governance.source_governance,
        "run_once",
        leg("sources", source_governance.source_governance.Tally()),
    )
    monkeypatch.setattr(
        source_governance.rolling_sweep,
        "run_once",
        leg("rolling", source_governance.rolling_sweep.Tally()),
    )
    monkeypatch.setattr(source_governance.hold_release, "run_pass", leg("release", _Release()))
    monkeypatch.setattr(
        source_governance.catalog_leg,
        "run_once",
        leg("catalog", source_governance.catalog_leg.Tally()),
    )
    monkeypatch.setattr(
        source_governance.attribution_optout,
        "optout_leg",
        leg("optout", source_governance.attribution_optout.LegTally()),
    )
    monkeypatch.setattr(source_governance.link_audits, "below_floor_count", floor)
    monkeypatch.setattr(mode_advice, "run_pass", leg("advice", advice))
    return order


def test_the_governance_pass_runs_the_advice_leg_last_with_its_own_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order = _legs(monkeypatch, mode_advice.Tally(1, 2))
    counts = asyncio.run(source_governance.run_pass())
    assert [name for name, _ in order] == [
        "revocation",
        "sources",
        "rolling",
        "release",
        "catalog",
        "optout",
        "floor",
        "advice",
    ]
    # Four statement deadlines in turn and a margin before the pass's end.
    assert order[-1] == ("advice", 1000.0 + 600 - 300)
    assert counts["advice_namespaces"] == 1 and counts["advice_moves"] == 2


@pytest.mark.parametrize(
    ("failing", "skips"),
    [
        ({"advice"}, True),
        ({"floor"}, True),
        ({"floor", "advice"}, True),
        ({"sources", "advice"}, False),
        ({"sources", "floor"}, False),
        ({"optout"}, False),
        (set(), False),
    ],
)
def test_a_pass_whose_only_failures_are_the_floor_and_advice_legs_waits_the_interval(
    monkeypatch: pytest.MonkeyPatch, failing: set[str], skips: bool
) -> None:
    """A failed advice namespace is due again a day later and the floor leg's gauge keeps
    its last count until it ages out: no sooner pass repeats the other legs for either,
    while any other leg's failure keeps the sooner retry."""
    _legs(monkeypatch, mode_advice.Tally(), failing=failing)

    async def run() -> pass_context.PassContext:
        with pass_context.ensure_pass(source_governance.WORKER) as ctx:
            await source_governance.run_pass()
            return ctx

    ctx = asyncio.run(run())
    assert ctx.count == len(failing) and ctx.skip_partial_retry is skips


@dataclass
class _Release:
    released: int = 0
    cancelled: int = 0
    held_unreadable: int = 0
    erasures_finished: int = 0
    behind: bool = False

    def outcome(self) -> dict[str, int]:
        return {}

    def counts(self) -> dict[str, int]:
        return {}

    def any(self) -> bool:
        return False


def _given(*moves: Move) -> Advice:
    """A generation whose figures were read three hours ago."""
    return Advice(30, moves, read_at=NOW - timedelta(hours=3), receipts_since=RECORDED)


def _stored(*moves: Move) -> tuple[datetime, str]:
    return NOW - timedelta(hours=3), advice_json(_given(*moves))


def _move(data_set: str, to: Rung) -> Move:
    return Move(data_set, Rung("live"), to, "promote_index", ("reads_high",), {})


def test_clear_keeps_the_other_data_sets_moves_and_counts_applied_or_dismissed(
    world_: _World,
) -> None:
    src = _src("tracker")
    a, b, c = _move("a", Rung("index")), _move("b", Rung("index")), _move("c", Rung("index"))
    world_.newest = {(src.source_id, "advice"): _stored(a, b, c)}
    with ch.query_tag("knowledge.source.update req-1"):
        asyncio.run(mode_advice.clear(src, {"a": Rung("index"), "b": None}))
    # A step of the request's statements: the op and the request id stay first.
    assert [tag for _, _, tag in world_.seen] == ["knowledge.source.update req-1 mode_advice"]
    (rows,) = world_.written
    (row,) = rows
    assert parse_advice(row["body"]) == _given(c)
    # A generation one millisecond after the one it replaces: the daily clock stays.
    assert row["computed_at"] == NOW - timedelta(hours=3) + timedelta(milliseconds=1)
    assert sorted(world_.events) == [("applied", 1), ("dismissed", 1)]


def test_clear_writes_nothing_without_a_move_it_settles_and_never_raises(
    world_: _World,
) -> None:
    src = _src("tracker")
    world_.newest = {(src.source_id, "advice"): _stored(_move("a", Rung("index")))}
    asyncio.run(mode_advice.clear(src, {"other": Rung("live")}))
    assert world_.written == []
    world_.fail = {"newest"}
    asyncio.run(mode_advice.clear(src, {"a": Rung("index")}))  # logged, not raised
    assert world_.written == [] and world_.events == []


def test_a_committed_drive_window_change_clears_its_move(world_: _World) -> None:
    before = _src("drive", kind="gdrive", kind_options={"rolling_days": 14})
    after = _src("drive", kind="gdrive", kind_options={"rolling_days": 28})
    window = mode_advice.applied_window(before, after)
    assert window == {DEFAULT_DATA_SET: Rung("rolling", days=28)}
    move = _move(DEFAULT_DATA_SET, Rung("rolling", days=28))
    world_.newest = {(after.source_id, "advice"): _stored(move)}
    asyncio.run(mode_advice.clear(after, window))
    assert world_.events == [("applied", 1)]
    # The same window, or a kind that keeps no window, clears nothing.
    assert mode_advice.applied_window(after, after) == {}
    other = _src("site", kind_options={"rolling_days": 28})
    assert mode_advice.applied_window(_src("site"), other) == {}


def test_a_drive_update_that_moves_the_window_clears_its_move(
    fake: registry._Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through `knowledge.source.update`: the window it commits is the rung cleared."""

    async def fleet_at(ch: Any, migration: int) -> bool:
        return True

    cleared: list[tuple[str, dict[str, Rung | None]]] = []

    async def clear(src: KnowledgeSource, applied: Any) -> None:
        cleared.append((src.name, dict(applied)))

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(mode_advice, "clear", clear)
    asyncio.run(sources.handle_knowledge_source_add(registry._add()))  # rolling(28)

    def send(**sent: Any) -> None:
        body = KnowledgeSourceUpdateInput(
            org=registry.ORG, namespace=registry.NS, name="design-decks", **sent
        )
        asyncio.run(sources.handle_knowledge_source_update(body))

    send(kind_options={"rolling_days": 14})
    assert cleared == [("design-decks", {DEFAULT_DATA_SET: Rung("rolling", days=14)})]
    # The window it keeps, or a change of another field, clears nothing.
    send(kind_options={"rolling_days": 14})
    send(include=["pdf"])
    assert len(cleared) == 1


async def test_a_modes_update_clears_the_advice_it_settles(
    world: CardWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def read_states(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    cleared: list[tuple[str, dict[str, Rung | None]]] = []

    async def clear(src: KnowledgeSource, applied: Any) -> None:
        cleared.append((src.name, dict(applied)))

    monkeypatch.setattr(catalog_admin.store, "read_states", read_states)
    monkeypatch.setattr(catalog_admin.mode_advice, "clear", clear)
    world.sources["team-chat"] = card_src(kind="notion", credential_mode="connected")
    await catalog_admin.update_card(
        world.sources["team-chat"], update(modes={DEFAULT_DATA_SET: {"name": "index"}})
    )
    assert cleared == [("team-chat", {DEFAULT_DATA_SET: Rung("index")})]
    # A card change that names no mode clears nothing.
    await catalog_admin.update_card(world.sources["team-chat"], update(description="Notes"))
    assert len(cleared) == 1
