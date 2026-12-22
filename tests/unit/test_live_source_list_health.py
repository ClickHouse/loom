# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A namespace admin's live source list carries each source's breaker, outcomes, upstream
budget and the org's cap, and the spec it waits to approve with what approving changes,
read at once and only as the projection asks; a reader below admin reads none of them, and
a read that fails leaves its columns null with a note, never the list."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import gcra, ttl_cache
from server.core.errors import ValidationError
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import sync_health
from server.live.api.models_sources import LiveSourceListInput, LiveSourceRow
from server.live.app import broker, egress_hosts
from server.live.app import sources as handlers
from server.live.domain.model import SourceRow
from server.observability import degradations
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.test_live_sources import Store
from tests.unit.test_live_spec_ops import (  # noqa: F401 — fixture reuse
    _OPS,
    _PASSED,
    DIGEST,
    SpecCH,
    _approve,
    _next,
    _set,
    ch,
    golden,
    store,
)
from tests.unit.upstream_budget_fake import FakeBudgets

OPENED = datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC)


def _leg(source_id: str = "src-1", **over: Any) -> broker.LiveLegState:
    return broker.LiveLegState(
        **{
            "namespace": "team",
            "source_id": source_id,
            "source_name": "events",
            "engine": "clickhouse",
            "breaker": "closed",
            "opened_at": None,
            "outcomes_24h": {},
            "in_flight": None,
            "org_cap": settings.live_legs_in_flight_per_org,
        }
        | over
    )


class Legs:
    """`broker.leg_states`, answering `states` or raising `error`, counting its reads."""

    def __init__(self, states: list[broker.LiveLegState] | None = None) -> None:
        self.states = states or []
        self.error: BaseException | None = None
        self.reads: list[tuple[str, list[str]]] = []

    async def __call__(self, org: str, namespaces: Any) -> list[broker.LiveLegState]:
        self.reads.append((org, list(namespaces)))
        if self.error is not None:
            raise self.error
        return self.states


@pytest.fixture
def legs(monkeypatch: pytest.MonkeyPatch) -> Legs:
    found = Legs()
    monkeypatch.setattr(broker, "leg_states", found)
    return found


async def _list(**fields: Any) -> list[LiveSourceRow]:
    out = await handlers.handle_list(LiveSourceListInput(org="acme", namespace="team", **fields))
    return out.sources


def _as_viewer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def viewer(org: str, ns: str, role: Any = None) -> bool | None:
        return False

    monkeypatch.setattr(authz, "row_reach", viewer)


async def test_an_admin_reads_the_health_columns_and_a_viewer_none(
    store: Store, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed()
    store.seed(source_name="metrics", source_id="src-2")
    outcomes = {"searched": 4, "unavailable:breaker_open": 2}
    legs.states = [_leg(breaker="open", opened_at=OPENED, outcomes_24h=outcomes)]
    events, metrics = await _list()
    assert (events.breaker, events.opened_at, events.outcomes_24h) == ("open", OPENED, outcomes)
    # A source no leg ran on in the last day reads closed, with no outcome.
    assert (metrics.breaker, metrics.opened_at, metrics.outcomes_24h) == ("closed", None, {})
    assert events.org_cap == metrics.org_cap == settings.live_legs_in_flight_per_org
    assert events.rate is not None and events.rate.state == "unknown"
    assert legs.reads == [("acme", ["team"])]

    _as_viewer(monkeypatch)
    [row, _] = await _list()
    shown = row.model_dump()
    assert {k: shown[k] for k in ("breaker", "opened_at", "outcomes_24h", "org_cap", "rate")} == (
        dict.fromkeys(("breaker", "opened_at", "outcomes_24h", "org_cap", "rate"))
    )
    assert legs.reads == [("acme", ["team"])]


async def test_a_projection_without_health_reads_no_leg(store: Store, legs: Legs) -> None:
    store.seed()
    await _list(fields=["check_state"])
    assert legs.reads == []


async def test_an_unknown_field_is_refused_before_any_read(
    store: Store, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed()
    listed: list[str] = []

    async def list_namespace(org: str, ns: str, limit: int) -> list[Any]:
        listed.append(ns)
        return []

    monkeypatch.setattr(handlers.sources, "list_namespace", list_namespace)
    with pytest.raises(ValidationError) as refused:
        await _list(fields=["name", "breaker", "in_flight"])
    assert refused.value.extra["unknown_fields"] == ["in_flight"]
    assert listed == [] and legs.reads == []


async def test_the_health_tab_s_projection_reads_no_budget_and_no_spec(
    store: Store, ch: SpecCH, legs: Legs, upstream_budgets: FakeBudgets
) -> None:
    store.seed(pending_spec=DIGEST)
    # Down, so a budget read would leave a note.
    upstream_budgets.down = True
    degradations.begin()
    ch.statements.clear()
    [row] = await _list(fields=["name", "engine", "breaker", "opened_at", "outcomes_24h"])
    assert (row.name, row.engine, row.breaker, row.outcomes_24h) == (
        "events",
        "clickhouse",
        "closed",
        {},
    )
    assert legs.reads == [("acme", ["team"])]
    assert ch.statements == [] and degradations.current() == []


async def test_the_leg_states_budgets_and_pending_specs_are_read_at_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed()
    reading: set[str] = set()
    together: list[set[str]] = []

    async def read(name: str, answer: Any) -> Any:
        reading.add(name)
        await asyncio.sleep(0)
        together.append(set(reading))
        await asyncio.sleep(0)
        reading.discard(name)
        return answer

    monkeypatch.setattr(handlers, "_leg_states", lambda org, ns: read("legs", {}))
    monkeypatch.setattr(sync_health, "rate_views_for", lambda *_, **__: read("rates", {}))
    monkeypatch.setattr(handlers, "_pending_specs", lambda org, rows: read("pending", [None]))
    [row] = await _list()
    assert row.breaker == "closed"
    assert {"legs", "rates", "pending"} in together


# Fails when a read that raises leaves the others running after the list has failed.
async def test_a_read_that_raises_stops_the_others_before_the_list_fails(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed()
    stopped: list[str] = []

    async def hangs(name: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append(name)
            raise

    async def fails(org: str, rows: Any) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("pending")

    monkeypatch.setattr(handlers, "_leg_states", lambda org, ns: hangs("legs"))
    monkeypatch.setattr(sync_health, "rate_views_for", lambda *_, **__: hangs("rates"))
    monkeypatch.setattr(handlers, "_pending_specs", fails)
    with pytest.raises(RuntimeError, match="pending"):
        await _list()
    assert sorted(stopped) == ["legs", "rates"]


async def test_a_failed_leg_read_leaves_the_health_null_with_a_note(
    store: Store, legs: Legs
) -> None:
    store.seed()
    legs.error = TimeoutError("audit")
    degradations.begin()
    [row] = await _list()
    assert (row.breaker, row.opened_at, row.outcomes_24h) == (None, None, None)
    assert row.check_state == "pending" and row.org_cap == settings.live_legs_in_flight_per_org
    assert any("leg_states_unread" in note for note in degradations.current())


async def test_leg_states_are_kept_15_s_and_a_failure_is_not(
    store: Store, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic, time=time.time)
    monkeypatch.setattr(ttl_cache, "time", seam)
    monkeypatch.setattr(handlers, "time", seam)
    store.seed()
    await _list()
    clock.advance(10)
    await _list()
    assert len(legs.reads) == 1
    clock.advance(6)
    await _list()
    assert len(legs.reads) == 2
    clock.advance(16)
    legs.error = TimeoutError("audit")
    await _list()
    await _list()
    assert len(legs.reads) == 4


async def test_a_budget_store_that_does_not_answer_reads_no_rate(
    store: Store, legs: Legs, upstream_budgets: FakeBudgets
) -> None:
    store.seed()
    upstream_budgets.down = True
    degradations.begin()
    [row] = await _list()
    assert row.rate is None and row.breaker == "closed"
    assert any("rate_unread" in note for note in degradations.current())


async def test_a_pause_on_a_registrations_budget_shows_on_its_row_alone(
    store: Store, legs: Legs, upstream_budgets: FakeBudgets
) -> None:
    paused = SourceRow.of({**store.seed(), "credential_enc": ""})
    store.seed(source_name="metrics", source_id="src-2")
    # The key the broker's legs on the registration draw from (`budget_scope`).
    credential, upstream = broker.budget_prefix(paused.registration())
    until = upstream_budgets.now + 120
    upstream_budgets.rows[BudgetKey("acme", credential, upstream, "default")] = dataclasses.replace(
        gcra.EMPTY, paused_until=until
    )
    events, metrics = await _list()
    assert events.rate is not None and events.rate.state == "paused"
    assert events.rate.paused_until == sync_health.paused_text(datetime.fromtimestamp(until, UTC))
    assert metrics.rate is not None and metrics.rate.state == "unknown"


async def test_an_admin_reads_the_pending_spec_with_its_diff_and_hosts(
    store: Store, ch: SpecCH, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress_hosts, "pending_hosts", lambda row: ["db.example"])
    store.seed(check_items=_PASSED)
    store.seed(source_name="metrics", source_id="src-2")
    await handlers.handle_set_spec(_set())
    events, metrics = await _list()
    assert events.pending is not None and metrics.pending is None
    pending = events.pending
    assert pending.digest == DIGEST and pending.diff.added == _OPS
    assert [c.id for c in pending.diff.changes] == _OPS
    assert {c.change for c in pending.diff.changes} == {"added"}
    assert pending.hosts_added == ["db.example"]
    assert pending.set_by == "explicit" and pending.set_at is not None

    _as_viewer(monkeypatch)
    [row, _] = await _list()
    assert row.pending is None and row.pending_spec == DIGEST


async def test_the_pending_specs_of_a_list_are_read_in_one_statement(
    store: Store, ch: SpecCH, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(egress_hosts, "pending_hosts", lambda row: [])
    store.seed(check_items=_PASSED)
    store.seed(source_name="metrics", source_id="src-2", check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_set_spec(_set(name="metrics"))
    ch.statements.clear()
    events, metrics = await _list(fields=["pending"])
    assert events.pending is not None and metrics.pending is not None
    [(_, params)] = ch.statements
    assert sorted(params["keys"]) == [
        ("team", "events", events.pending.digest),
        ("team", "metrics", metrics.pending.digest),
    ]


async def test_a_moved_source_waits_on_its_approved_spec_with_no_change(
    store: Store, ch: SpecCH, golden: Any, legs: Legs
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    # A re-add to another target leaves the approved spec waiting again.
    _next(store, pending_spec=DIGEST)
    [row] = await _list()
    assert row.active_spec == row.pending_spec == DIGEST
    assert row.pending is not None and row.pending.digest == DIGEST
    assert row.pending.diff.changes == [] and row.pending.diff.header is None
    # Its rows were last written by the approval, so no time of setting is claimed.
    assert row.pending.set_by == "explicit" and row.pending.set_at is None


async def test_a_failed_spec_read_leaves_pending_null_with_a_note(
    store: Store, legs: Legs, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(pending_spec=DIGEST)

    async def fails(*_: Any, **__: Any) -> Any:
        raise TimeoutError("specs")

    monkeypatch.setattr(handlers.spec_store, "keyed_rows", fails)
    degradations.begin()
    [row] = await _list()
    assert row.pending is None and row.pending_spec == DIGEST
    assert any("pending_unread" in note for note in degradations.current())
