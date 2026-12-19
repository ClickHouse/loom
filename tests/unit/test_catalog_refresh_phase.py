"""The catalogue leg's refresh phase (`catalog_leg.refresh_phase`): which sources it
refreshes, in which order, under which bounds, and that it runs before any retag; and
the refresh at the end of a mirrored source's sync turn (`catalog_leg.in_turn`)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import pass_budget
from server.core import leases, org_registry
from server.core.ch import current_query_tag
from server.core.errors import OverloadedError
from server.knowledge.app import catalog_leg, catalog_stats, catalog_tags
from server.knowledge.app.catalog_tags import Owner, RetagResult
from server.knowledge.domain.card_tags import Wanted
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from tests.unit.clock_fake import ManualClock

ORG, NS = "acme", "support"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
MIRROR = "acl-" + "e" * 24


def _source(name: str, **over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": name,
        "kind": "gdrive",
        "source_id": f"id-{name}",
    }
    return KnowledgeSource(**(fields | over))


def _owner(name: str) -> Owner:
    owner = catalog_tags.source_owner(_source(name))
    assert owner is not None
    return owner


class _Phase:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = ManualClock(t=1000.0)
        self.fleet = True
        self.newest: dict[tuple[str, str], datetime] = {}
        self.events: list[str] = []
        self.tags: list[str] = []
        self.only_due: list[bool] = []
        self.failures: list[tuple[str, str]] = []
        self.failing: set[str] = set()
        self.busy: set[str] = set()
        self.slow: dict[str, float] = {}  # seconds a source's refresh takes
        self.clock_reads: list[str] = []

        async def require_stats_fleet() -> bool:
            return self.fleet

        async def newest_clocks(org: str) -> dict[tuple[str, str], datetime]:
            self.clock_reads.append(org)
            return dict(self.newest)

        async def refresh(src: KnowledgeSource, *, now: datetime, only_due: bool = False) -> Any:
            self.events.append(f"refresh:{src.name}")
            self.tags.append(current_query_tag())
            self.only_due.append(only_due)
            self.clock.advance(self.slow.get(src.name, 0.0))
            if src.name in self.failing:
                raise OverloadedError("the stats write failed")
            return catalog_stats.RefreshResult(rows=1, counts="read")

        @contextlib.asynccontextmanager
        async def cluster_lease(name: str, *, ttl_s: float) -> AsyncIterator[None]:
            if name in self.busy:
                raise leases.LeaseBusy(name)
            yield

        async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource:
            return _source(name)

        def note_failure(e: BaseException, what: str) -> None:
            self.failures.append((what, type(e).__name__))

        monkeypatch.setattr(catalog_stats, "require_stats_fleet", require_stats_fleet)
        monkeypatch.setattr(catalog_stats, "refresh", refresh)
        monkeypatch.setattr(catalog_store, "newest_clocks", newest_clocks)
        monkeypatch.setattr(leases, "cluster_lease", cluster_lease)
        monkeypatch.setattr(source_store, "get_source", get_source)
        monkeypatch.setattr(catalog_leg, "utc_now", lambda: NOW)
        monkeypatch.setattr(catalog_leg.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(pass_budget.time, "monotonic", self.clock.monotonic)
        monkeypatch.setattr(catalog_leg.pass_context, "note_failure", note_failure)

    def run(self, owners: list[Owner], *, seconds: float = 60.0) -> catalog_leg.Tally:
        tally = catalog_leg.Tally()
        asyncio.run(catalog_leg.refresh_phase(owners, stop_at=self.clock.t + seconds, tally=tally))
        return tally


@pytest.fixture
def phase(monkeypatch: pytest.MonkeyPatch) -> _Phase:
    return _Phase(monkeypatch)


def test_missing_rows_go_first_then_the_oldest_and_a_fresh_one_is_left(phase: _Phase) -> None:
    phase.newest = {
        (NS, "id-old"): NOW - timedelta(hours=3),
        (NS, "id-older"): NOW - timedelta(hours=5),
        (NS, "id-fresh"): NOW - timedelta(seconds=catalog_stats.REFRESH_AFTER_S - 1),
    }
    owners = [_owner(n) for n in ("old", "fresh", "missing", "older")]
    tally = phase.run(owners)
    assert phase.events == ["refresh:missing", "refresh:older", "refresh:old"]
    assert tally.refreshed == 3 and not tally.behind
    assert set(phase.tags) == {catalog_stats.ROUTE}
    assert phase.only_due == [True] * 3  # read again under the lease
    assert phase.clock_reads == [ORG]


def test_no_refresh_starts_past_its_stop_and_the_tally_is_behind(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    phase.slow = {"a": 61.0}
    tally = phase.run([_owner("a"), _owner("b")], seconds=60.0)
    assert phase.events == ["refresh:a"]
    assert tally.refreshed == 1 and tally.behind


def test_a_failing_refresh_is_noted_and_the_others_run(phase: _Phase) -> None:
    phase.failing = {"b"}
    phase.busy = {_owner("c").lease}
    tally = phase.run([_owner("a"), _owner("b"), _owner("c"), _owner("d")])
    assert sorted(phase.events) == ["refresh:a", "refresh:b", "refresh:d"]
    assert phase.failures == [("catalog refresh", "OverloadedError")]
    assert tally.refreshed == 2


def test_nothing_is_read_until_the_fleet_runs_the_migration(phase: _Phase) -> None:
    phase.fleet = False
    tally = phase.run([_owner("a")])
    assert phase.events == [] and phase.clock_reads == []
    assert tally.refreshed == 0 and not tally.behind


def test_the_refresh_phase_runs_before_a_retag_that_takes_its_whole_budget(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners = [_owner("a"), _owner("b"), _owner("c")]

    async def found(reads: Any) -> list[Owner]:
        return owners

    async def work_refused() -> list[str] | None:
        return []

    async def read_owner_states(keys: Any) -> dict[Any, Any]:
        return {}

    async def wanted_of(items: Any) -> list[Wanted]:
        return [Wanted(admin=("team:a",)) for _ in items]

    async def retag(owner: Owner, w: Wanted, state: Any, budget: Any, **kw: Any) -> RetagResult:
        phase.events.append(f"retag:{owner.card_key}")
        phase.clock.t = budget.stop_after  # the first retag runs to the leg's stop
        return RetagResult(rewritten=1)

    monkeypatch.setattr(catalog_leg, "owners", found)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(catalog_store, "read_owner_states", read_owner_states)
    monkeypatch.setattr(catalog_tags, "wanted_of", wanted_of)
    monkeypatch.setattr(catalog_tags, "retag", retag)
    monkeypatch.setattr(catalog_leg, "CATALOG_CONCURRENCY", 1)
    monkeypatch.setattr(catalog_leg.metrics_gauges, "set_tags_pending", lambda n: None)
    tally = asyncio.run(
        catalog_leg.run_once(
            refresh_stop_at=phase.clock.t + 30, stop_at=phase.clock.t + 90, reads=object()
        )
    )
    assert phase.events[:3] == ["refresh:a", "refresh:b", "refresh:c"]
    assert phase.events[3:] == ["retag:a"]
    assert tally.refreshed == 3 and tally.counts()["cards_refreshed"] == 3


def test_a_mirrored_turn_refreshes_its_source_when_due(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fresh(owner: Owner) -> Any:
        return Wanted(), None

    monkeypatch.setattr(catalog_leg, "_fresh", fresh)
    monkeypatch.setattr(catalog_leg, "due", lambda w, state, now: False)
    src = _source("private", access=MIRRORED_ACCESS, mirror=MIRROR)
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    assert phase.events == ["refresh:private"] and phase.only_due == [True]

    phase.failing = {"private"}
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    # A mirror's failure is its one code, never its text.
    assert phase.failures == [("catalog refresh", "RuntimeError")]

    phase.fleet = False
    phase.events.clear()
    asyncio.run(catalog_leg.in_turn(src, pass_end=phase.clock.t + 600))
    assert phase.events == []
