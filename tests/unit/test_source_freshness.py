"""Source freshness for the alert (`source_freshness.publish`, the gauges
`loom.knowledge.source.success_age_seconds` and `loom.knowledge.source.behind`): each
counted source is dated by its last successful turn, or its registration before any, and
measured against its freshness bound; paused sources, those their environment tier holds
and statuses this build does not know are left out; the count is read at scrape, by kind
alone; and the snapshot is cleared when this process stops running the sync worker."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.knowledge.app import dependency_holds, source_freshness, source_sync, sync_health
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.domain.sources import KnowledgeSource, source_key
from server.knowledge.store import sources as store
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import leader, status_store, supervisor
from server.workers.registry import WorkerSpec
from tests.unit.test_coverage_state import _assigned

INTERVAL, FACTOR = 600, 3.0
BOUND = content_bound_s(INTERVAL, FACTOR)
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture(autouse=True)
def _bound(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    monkeypatch.setattr(settings, "knowledge_source_age_objective_factor", FACTOR)
    yield
    metrics_gauges.clear_source_freshness()


def _ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


def _src(name: str, kind: str = "gdrive", *, created: float = 10 * BOUND) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="team",
        name=name,
        kind=kind,
        source_id=f"s-{name}",
        created_at=_ago(created),
    )


def _state(**detail: Any) -> dict[str, str]:
    shown = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in detail.items()}
    return {"state_value": "", "detail": json.dumps(shown)}


def _publish(sources: list[KnowledgeSource], states: dict[str, dict[str, str]]) -> Any:
    """Publish `sources` from their stored `states` (by name), decoded as the pass does."""
    keyed = {
        source_key(s.org, s.namespace, s.name): json.loads(states[s.name]["detail"])
        for s in sources
        if s.name in states
    }
    source_freshness.publish(sources, keyed, NOW)
    return metrics_gauges._source_freshness


def _behind(at: float | None = None) -> dict[str, int]:
    """The behind gauge's observations at scrape, by kind; at `at` when given."""
    if at is not None:
        clock = SimpleNamespace(time=lambda: at)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(metrics_gauges, "time", clock)
            return _behind()
    found = metrics_gauges._sources_behind(None)
    assert all(set(o.attributes) == {"kind"} for o in found), "the kind is the one label"
    return {o.attributes["kind"]: o.value for o in found}


def test_paused_sources_and_unknown_statuses_are_left_out() -> None:
    """Fails when a paused source or one whose status this build does not know exports a
    series: a zero would still make one, and a paused source raises nothing."""
    paused = _assigned(paused=True)
    mystery = _src("mystery", "notion")
    late = _src("late")
    states = {
        paused.name: _state(verified_at=_ago(10 * BOUND)),
        mystery.name: _state(status="from_a_later_build", last_synced_at=_ago(10 * BOUND)),
        late.name: _state(status="failed", last_synced_at=_ago(10), last_ok_at=_ago(BOUND + 60)),
    }
    snapshot = _publish([paused, mystery, late], states)
    assert set(snapshot.oldest_by_kind) == set(snapshot.deadlines_by_kind) == {"gdrive"}
    assert _behind() == {"gdrive": 1}


def test_a_source_held_for_its_tier_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a source its environment tier holds, which no turn syncs until a person
    acts, raises the behind alert: `loom.knowledge.source.tier_held` counts it."""
    monkeypatch.setattr(settings, "environment_tier", "production")
    held = dataclasses.replace(_src("held"), tier="staging")
    late = _src("late")
    states = {
        name: _state(status="blocked", last_synced_at=_ago(10), last_ok_at=_ago(BOUND + 60))
        for name in (held.name, late.name)
    }
    snapshot = _publish([held, late], states)
    assert snapshot.oldest_by_kind == {"gdrive": _ago(BOUND + 60).timestamp()}
    assert len(snapshot.deadlines_by_kind["gdrive"]) == 1
    assert _behind() == {"gdrive": 1}


def test_a_source_withheld_for_an_acknowledgement_is_left_out() -> None:
    """Fails when a source withheld past the deadline of an acknowledgement it lacks, whose
    turns fetch nothing new, raises the behind alert: `loom.knowledge.collection_wide_ack.due`
    counts it."""
    held = dataclasses.replace(
        _src("held"),
        items=[{"type": "folder", "id": "f1"}],
        credential_mode="shared",
        ack_due_at=_ago(60).isoformat(),
    )
    assert source_freshness.collection_wide_ack.withheld(held)
    late = _src("late")
    states = {
        held.name: _state(status="failed", last_synced_at=_ago(10), last_ok_at=_ago(2 * BOUND)),
        late.name: _state(status="failed", last_synced_at=_ago(10), last_ok_at=_ago(BOUND + 60)),
    }
    snapshot = _publish([held, late], states)
    assert snapshot.oldest_by_kind == {"gdrive": _ago(BOUND + 60).timestamp()}
    assert len(snapshot.deadlines_by_kind["gdrive"]) == 1
    assert _behind() == {"gdrive": 1}


def test_publish_reads_no_store_and_counts_a_budget_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when publishing reads the states or the budgets again, or leaves out a source
    a budget pause keeps past its bound."""
    reads = AsyncMock(side_effect=AssertionError("no read"))
    monkeypatch.setattr(store, "read_states_of", reads)
    monkeypatch.setattr(sync_health, "rate_states", reads)
    late = _src("late")
    _publish([late], {late.name: _state(status="rate_limited", last_synced_at=_ago(BOUND + 60))})
    assert reads.await_count == 0
    assert _behind() == {"gdrive": 1}


def test_a_source_held_by_a_dependency_past_its_bound_is_behind() -> None:
    """Fails when a held turn, which stamps `last_synced_at` as every turn does, keeps a
    source an outage holds from reading behind."""
    held = _src("held")
    state = _state(status="dependency_hold", last_synced_at=_ago(30), last_ok_at=_ago(BOUND + 1))
    snapshot = _publish([held], {held.name: state})
    assert snapshot.oldest_by_kind == {"gdrive": _ago(BOUND + 1).timestamp()}
    assert _behind() == {"gdrive": 1}


def test_a_source_that_never_succeeded_counts_from_its_registration() -> None:
    """Fails when a source failing since it was added, one no turn wrote a state for, or
    one whose add wrote an empty state, is dated by its last failed turn, or never reads
    behind."""
    failing, unturned = _src("failing", created=BOUND + 60), _src("unturned", created=BOUND + 30)
    added, young = _src("added", created=BOUND + 20), _src("young", created=60)
    states = {
        failing.name: _state(status="failed", last_synced_at=_ago(10)),
        added.name: _state(),
        young.name: _state(status="failed", last_synced_at=_ago(10)),
    }
    sources = [failing, unturned, added, young]
    snapshot = _publish(sources, states)
    assert snapshot.oldest_by_kind == {"gdrive": failing.created_at.timestamp()}
    assert snapshot.deadlines_by_kind["gdrive"] == tuple(
        sorted(s.created_at.timestamp() + BOUND for s in sources)
    )
    assert _behind(NOW.timestamp()) == {"gdrive": 3}


def test_a_failing_source_counts_from_its_last_ok_turn() -> None:
    """Fails when a failing source is dated by its last failed turn, or an ok state an
    older build wrote without `last_ok_at` is not dated by its last turn."""
    failing, older = _src("failing"), _src("older")
    states = {
        failing.name: _state(status="failed", last_synced_at=_ago(10), last_ok_at=_ago(300)),
        older.name: _state(status="ok", last_synced_at=_ago(200)),
    }
    snapshot = _publish([failing, older], states)
    assert snapshot.oldest_by_kind == {"gdrive": _ago(300).timestamp()}
    assert snapshot.deadlines_by_kind["gdrive"] == (
        _ago(300).timestamp() + BOUND,
        _ago(200).timestamp() + BOUND,
    )


def _projects(*ages: float) -> dict[str, dict[str, str]]:
    """A source's container entries, one project read whole `age` seconds ago for each of
    `ages`; one past the bound is failing."""
    return {
        f"p{i}": {
            "name": f"p{i}",
            "health": "failing" if age > BOUND else "ok",
            "synced_through": _ago(age).isoformat(),
        }
        for i, age in enumerate(ages)
    }


def test_a_source_behind_through_one_container_counts_once_by_its_kind() -> None:
    """Fails when a source whose turns end ok while one of its projects is past the bound
    does not count as behind, when it counts once a container, or when its series carries
    a label beyond its kind (`_behind` checks that)."""
    lagging, fresh = _src("lagging", "linear"), _src("fresh", "linear")
    states = {
        lagging.name: _state(
            status="ok", last_synced_at=_ago(30), containers=_projects(60, BOUND + 60, 90)
        ),
        fresh.name: _state(status="ok", last_synced_at=_ago(30), containers=_projects(60, 90)),
    }
    snapshot = _publish([lagging, fresh], states)
    assert snapshot.oldest_by_kind == {"linear": _ago(BOUND + 60).timestamp()}
    assert _behind() == {"linear": 1}
    three = [_src(f"lagging-{i}", "linear") for i in range(3)]
    late = _state(status="ok", last_synced_at=_ago(30), containers=_projects(BOUND + 60, 60))
    _publish(three, dict.fromkeys((s.name for s in three), late))
    assert _behind() == {"linear": 3}


def test_an_ok_turn_records_when_it_ended_and_a_failed_one_keeps_it() -> None:
    """Fails when a failed turn moves the time a source last succeeded, or an ok one
    does not record it."""
    detail: dict[str, Any] = {}
    ok = source_sync.TurnResult()
    source_sync._record_turn(detail, ok, "2026-03-02T12:00:00+00:00", transcribing=False)
    assert detail["last_ok_at"] == "2026-03-02T12:00:00+00:00"
    failed = source_sync.TurnResult()
    failed.fail("failed", "http_500")
    source_sync._record_turn(detail, failed, "2026-03-02T12:10:00+00:00", transcribing=False)
    assert detail["last_ok_at"] == "2026-03-02T12:00:00+00:00"
    assert detail["last_synced_at"] == "2026-03-02T12:10:00+00:00"


def test_a_turn_over_an_older_build_s_ok_state_keeps_when_it_succeeded() -> None:
    """Fails when the first turn that does not end ok over an ok state an older build
    wrote, which holds no `last_ok_at`, loses the time of that ok turn, so the source
    reads behind from its registration."""
    stamped = _ago(BOUND / 2).isoformat()
    detail: dict[str, Any] = {"status": "ok", "last_synced_at": stamped}
    limited = source_sync.TurnResult()
    limited.fail("rate_limited", "rate_limited")
    source_sync._record_turn(detail, limited, _ago(60).isoformat(), transcribing=False)
    assert (detail["status"], detail["last_ok_at"]) == ("rate_limited", stamped)
    upgraded = _src("upgraded")
    snapshot = _publish([upgraded], {upgraded.name: _state(**detail)})
    assert snapshot.deadlines_by_kind["gdrive"] == (_ago(BOUND / 2).timestamp() + BOUND,)
    assert _behind(NOW.timestamp()) == {"gdrive": 0}


def test_a_state_an_older_build_left_failing_counts_from_its_last_complete_turn() -> None:
    """Fails when a source an older build left failing, with no `last_ok_at`, is dated
    from its registration though its last complete turn, which every build stamps on an
    ok turn, is known; or when the earlier of that and `last_ok_at` dates it."""
    failing, both = _src("failing"), _src("both")
    states = {
        failing.name: _state(status="failed", last_synced_at=_ago(10), last_complete_at=_ago(300)),
        both.name: _state(
            status="failed",
            last_synced_at=_ago(10),
            last_ok_at=_ago(400),
            last_complete_at=_ago(200),
        ),
    }
    snapshot = _publish([failing, both], states)
    assert snapshot.deadlines_by_kind["gdrive"] == (
        _ago(300).timestamp() + BOUND,
        _ago(200).timestamp() + BOUND,
    )


def _channel(synced: datetime, health: str = "ok") -> dict[str, Any]:
    at = synced.isoformat()
    return {"name": "design", "health": health, "synced_through": at, "first_seen": at}


def test_a_source_whose_turns_complete_counts_behind_while_one_of_its_containers_is() -> None:
    """Fails when a source whose last turns completed is dated by them while one of its
    channels is past its bound, or when a stopped channel, which no turn reads, holds it
    back. The series names the kind alone, never the channel."""
    late, archived = _src("late", "slack"), _src("archived", "slack")
    recent = {"status": "ok", "last_synced_at": _ago(60), "last_complete_at": _ago(60)}
    states = {
        late.name: _state(
            **recent, containers={"C1": _channel(_ago(BOUND + 60)), "C2": _channel(_ago(60))}
        ),
        archived.name: _state(
            **recent,
            containers={"C1": _channel(_ago(10 * BOUND), "stopped"), "C2": _channel(_ago(60))},
        ),
    }
    snapshot = _publish([late, archived], states)
    assert snapshot.oldest_by_kind == {"slack": _ago(BOUND + 60).timestamp()}
    assert _behind() == {"slack": 1}


def test_every_late_source_counts_in_one_series_per_kind() -> None:
    """Fails when the oldest is not the minimum, a counted source's deadline is dropped or
    out of order, or the count past a cap is cut."""
    late = [_src(f"late-{n}") for n in range(60)]
    states = {
        s.name: _state(status="ok", last_synced_at=_ago(BOUND + 1 + n)) for n, s in enumerate(late)
    }
    snapshot = _publish(late, states)
    assert snapshot.oldest_by_kind == {"gdrive": _ago(BOUND + 60).timestamp()}
    deadlines = snapshot.deadlines_by_kind["gdrive"]
    assert len(deadlines) == 60 and list(deadlines) == sorted(deadlines)
    assert _behind() == {"gdrive": 60}
    ages = metrics_gauges._source_success_age(None)
    assert [(o.attributes, round(o.value) >= BOUND + 60) for o in ages] == [
        ({"kind": "gdrive"}, True)
    ]


def test_a_source_crosses_its_bound_at_scrape_with_no_new_publish() -> None:
    """Fails when the count is fixed at publish, so a pass that stops publishing would
    never let a source read behind."""
    fresh = _src("fresh")
    _publish([fresh], {fresh.name: _state(status="ok", last_synced_at=_ago(60))})
    deadline = _ago(60).timestamp() + BOUND
    assert _behind(deadline - 1) == {"gdrive": 0}
    assert _behind(deadline + 1) == {"gdrive": 1}


def test_a_pass_over_every_source_publishes_and_a_filtered_one_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass narrowed to an org or a source replaces the snapshot of every
    source, a pass over all of them does not publish, or a held pass, which reads no
    state, replaces it."""
    published: list[list[str]] = []
    monkeypatch.setattr(
        source_freshness,
        "publish",
        lambda found, states, now: published.append([s.name for s in found]),
    )
    src = _src("docs")
    monkeypatch.setattr(store, "all_active_sources", AsyncMock(return_value=[src]))
    monkeypatch.setattr(store, "pending_delete_sources", AsyncMock(return_value=[]))
    monkeypatch.setattr(store, "inactive_namespaces", AsyncMock(return_value=set()))
    monkeypatch.setattr(store, "read_states_across", AsyncMock(return_value={}))
    monkeypatch.setattr(source_sync, "_sync_one", AsyncMock())
    monkeypatch.setattr(source_sync.repo_registry, "refresh_db_repos", AsyncMock())
    asyncio.run(source_sync.run_sync(org="acme"))
    asyncio.run(source_sync.run_sync(org="acme", namespace="team", only="docs"))
    assert published == []
    asyncio.run(source_sync.run_sync())
    assert published == [["docs"]]
    # A pass a shared dependency holds stops before it reads a state: the last snapshot
    # stands, and its deadlines still pass at scrape.
    held = dependency_holds.Hold("embedder", NOW, NOW + timedelta(seconds=30), 30.0)
    monkeypatch.setattr(dependency_holds, "held_shared", lambda: held)
    asyncio.run(source_sync.run_sync())
    assert published == [["docs"]]


def test_source_freshness_cleared_on_lost_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a process that stops running the sync worker keeps exporting its
    snapshot, whose deadlines would all pass within one bound, or a workers pod that
    keeps the worker running drops it."""
    assert supervisor.SOURCE_SYNC_WORKER == source_sync.WORKER
    monkeypatch.setattr(status_store, "drain", AsyncMock())
    monkeypatch.setattr(leader, "runs_shards", lambda: True)
    # No worker ages to start with: another test's supervisor start may have left one.
    monkeypatch.setattr(metrics_gauges, "_worker_success", {})
    sync = WorkerSpec(source_sync.WORKER, 60, AsyncMock(), sharded=True)
    other = WorkerSpec("other", 60, AsyncMock())

    async def stop(*, keep_sharded: bool) -> None:
        sup = supervisor.WorkerSupervisor()
        sup._workers = [sync, other]
        sup._tasks = [
            asyncio.create_task(asyncio.Event().wait(), name=supervisor._task_name(s))
            for s in (sync, other)
        ]
        await sup.stop_all(drain_timeout_s=1, keep_sharded=keep_sharded)
        for task in sup._tasks:
            task.cancel()

    passed = (_ago(10 * BOUND).timestamp(),)
    metrics_gauges.set_source_freshness({"gdrive": passed[0]}, {"gdrive": passed})
    metrics_gauges.set_worker_success(sync.name, None, 900.0)
    metrics_gauges.set_worker_success(other.name, None, 900.0)
    asyncio.run(stop(keep_sharded=True))
    assert _behind() == {"gdrive": 1} and set(metrics_gauges._worker_success) == {sync.name}
    asyncio.run(stop(keep_sharded=False))
    assert metrics_gauges._sources_behind(None) == []
    assert metrics_gauges._source_success_age(None) == []
    assert metrics_gauges._worker_success == {}
