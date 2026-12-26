"""The entity catalogue worker and its commit: a pass runs only the due catalogues of the
approved declarations, never-run first, and each only while the state it reads under its
run lease is still due and its spec still the approved one; a run that fails at any step
is recorded with a fixed code and changes no record; a commit writes through the records
write path as the catalogue's pipeline actor under the state lease, applying only the
partitions the removal guard accepts; a declaration two complete reads missed a refresh
apart is marked removed once its records are retired, before the pass's runs; records
past the history window are removed after a run and for a removed catalogue; and a pass
publishes the held partitions an admin can act on to their gauge."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import keyed_hash, leases
from server.core.datetimes import iso_utc_ms
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.knowledge.app import entity_catalog as app
from server.knowledge.domain import entity_catalog as ec
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.knowledge.domain.entity_catalog import (
    CatalogState,
    CatalogueRef,
    Declarations,
    Projected,
)
from server.knowledge.workers import entity_catalog as worker
from server.live.app import broker
from server.live.domain.model import Leg, LegResult, Operation, ResultTable, Spec
from server.memory.app.entity_records import PutResult
from server.memory.domain import provenance
from server.memory.domain.entity_kinds import EntitySpec, RecordInput
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import leader
from tests.fixtures.live.registrations import registration
from tests.unit.clock_fake import ManualClock

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}", names=["title"], identity_attributes=["tier"]
)
DECL = CatalogueDeclaration.model_validate(
    {
        "operation": "services",
        "entity_kind": "service",
        "columns": {"key": "id", "names": ["title"], "attributes": {"tier": "tier"}},
        "identity_attributes": ["tier"],
    }
)


def _ref(
    org: str = "acme", ns: str = "eng", source: str = "inventory", op: str = "services"
) -> CatalogueRef:
    return CatalogueRef(org, ns, source, "d1", DECL.model_copy(update={"operation": op}))


@pytest.fixture(autouse=True)
def entity_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)

    async def ensure() -> None:
        return None

    monkeypatch.setattr(app.entity_key, "ensure", ensure)
    worker._BACKOFF.clear()


@pytest.fixture(autouse=True)
def no_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """No catalogue holds a partition, so a pass reads no store for the held gauge."""

    async def held_counts() -> dict[tuple[str, str], int]:
        return {}

    monkeypatch.setattr(app.store, "held_counts", held_counts)


class States:
    """The state rows, in memory, and whether the state lease is free."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, free: bool = True) -> None:
        self.rows: dict[tuple[str, str, str], CatalogState] = {}
        self.free = free
        self.leases: list[str] = []
        # Rows in a form this build cannot read, which `read_state` refuses.
        self.unreadable: set[tuple[str, str, str]] = set()

        async def read_state(org: str, ns: str, key: str, **_: Any) -> CatalogState | None:
            if (org, ns, key) in self.unreadable:
                raise OverloadedError("unreadable", retry_after_s=30, reason="state_unreadable")
            return self.rows.get((org, ns, key))

        async def write_catalog_state(
            org: str, ns: str, key: str, state: CatalogState, **_: Any
        ) -> None:
            self.rows[(org, ns, key)] = state

        @asynccontextmanager
        async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
            self.leases.append(name)
            yield self.free

        monkeypatch.setattr(app.store, "read_state", read_state)
        monkeypatch.setattr(app.store, "write_catalog_state", write_catalog_state)
        monkeypatch.setattr(app.leases, "holding", holding)


def _put(monkeypatch: pytest.MonkeyPatch, **result: Any) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def put_records(
        org: str, ns: str, kind: str, origin: str, rows: list[RecordInput], **kw: Any
    ) -> PutResult:
        calls.append(
            {"org": org, "ns": ns, "kind": kind, "origin": origin, "rows": list(rows), **kw}
        )
        return PutResult(
            written=len(rows),
            unchanged=0,
            refused_foreign_origin=(),
            refused=result.get("refused", {}),
            dropped={},
            refused_rows=result.get("refused_rows", ()),
        )

    monkeypatch.setattr(app, "put_records", put_records)
    return calls


COLUMNS = ["id", "title", "tier"]
ROWS = [("api", "API", "1"), ("web", "Web", "2")]


# ---- the commit


async def test_a_commit_writes_the_records_as_the_catalogues_own_and_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = States(monkeypatch)
    calls = _put(monkeypatch, refused={"foreign_origin": 1}, refused_rows=(1,))
    ref = _ref()
    state = await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    (call,) = calls
    assert (call["kind"], call["origin"]) == ("service", "catalog:inventory/services")
    assert (call["actor"], call["source_class"]) == ("process:entity-catalog", "imported")
    assert [r.key for r in call["rows"]] == ["api", "web"]
    assert (state.state, state.rows, state.spec_digest) == ("fresh", 1, "d1")
    assert state.dropped == {"foreign_origin": 1}
    assert states.rows[("acme", "eng", "inventory:services")] == state
    assert states.leases == [ec.state_lease("acme", "eng", "inventory:services")]


async def test_a_commit_past_the_partition_bound_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the bound counts only the run's own partitions: one whose partition
    column changes value from run to run would grow the state row's held partitions
    without end."""
    states = States(monkeypatch)
    calls = _put(monkeypatch)
    decl = DECL.model_copy(update={"partition_column": "tier"})
    monkeypatch.setattr(app, "PARTITIONS_MAX", 2)
    ref = CatalogueRef("acme", "eng", "inventory", "d1", decl)
    first = await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    assert set(first.partitions) == {"1", "2"}
    # One new partition beside the two the guard holds, which the run did not return.
    later = await app.project(ref, SERVICE, COLUMNS, [("db", "DB", "3")])
    with pytest.raises(ValidationError) as e:
        await app.apply_run(ref, later)
    assert app.failure_code(e.value) == "too_many_partitions"
    assert len(calls) == 1 and states.rows[("acme", "eng", ref.key)] == first
    # A keep ratio of 0 holds nothing: the earlier partitions leave the state, so it fits.
    monkeypatch.setattr(settings, "knowledge_entity_catalog_partition_keep_ratio", 0.0)
    after = await app.apply_run(ref, later)
    assert set(after.partitions) == {"3"}


async def test_a_commit_applies_only_the_partitions_the_guard_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a partition that shrank past the keep ratio reaches the write, or the
    state forgets that it is held."""
    states = States(monkeypatch)
    calls = _put(monkeypatch)
    decl = DECL.model_copy(update={"partition_column": "tier"})
    ref = CatalogueRef("acme", "eng", "inventory", "d1", decl)
    key = ("acme", "eng", "inventory:services")
    accepted = iso_utc_ms(NOW - timedelta(hours=1))
    states.rows[key] = CatalogState(
        state="fresh",
        rows=11,
        partitions={
            "1": ec.PartitionState(rows=1, baseline=1, accepted_at=accepted),
            "2": ec.PartitionState(rows=10, baseline=10, accepted_at=accepted),
        },
    )
    monkeypatch.setattr(settings, "knowledge_entity_catalog_partition_keep_ratio", 0.5)
    state = await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    (call,) = calls
    assert call["held"] == {"2"}
    assert state.state == "held" and set(state.held) == {"2"}
    assert (state.held["2"].proposed, state.partitions["2"].baseline) == (1, 10)


@pytest.mark.parametrize(
    ("runs", "held", "confirmed"),
    [
        (0, {"2": 1}, []),
        (1, {}, [("2", "auto", 1)]),
        (2, {"2": 1}, []),
    ],
)
async def test_a_commit_confirms_a_hold_after_the_settings_count_of_agreeing_runs(
    monkeypatch: pytest.MonkeyPatch,
    runs: int,
    held: dict[str, int],
    confirmed: list[tuple[str, str, int]],
) -> None:
    """Fails when a commit takes the count of agreeing runs that confirms a hold from
    anywhere but `knowledge_entity_catalog_auto_confirm_runs`: the first agreeing run
    applies the held partition at 1, and at 0 or 2 it is counted and confirms nothing."""
    states = States(monkeypatch)
    calls = _put(monkeypatch)
    decl = DECL.model_copy(update={"partition_column": "tier"})
    ref = CatalogueRef("acme", "eng", "inventory", "d1", decl)
    key = ("acme", "eng", "inventory:services")
    accepted = iso_utc_ms(NOW - timedelta(hours=1))
    states.rows[key] = CatalogState(
        state="held",
        rows=11,
        partitions={
            "1": ec.PartitionState(rows=1, baseline=1, accepted_at=accepted),
            "2": ec.PartitionState(rows=10, baseline=10, accepted_at=accepted),
        },
        held={"2": ec.HeldPartition(proposed=1, first_held_at=accepted)},
    )
    monkeypatch.setattr(settings, "knowledge_entity_catalog_partition_keep_ratio", 0.5)
    monkeypatch.setattr(settings, "knowledge_entity_catalog_auto_confirm_runs", runs)
    state = await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    assert calls[-1]["held"] == held.keys()
    assert state.state == ("held" if held else "fresh")
    assert {p: h.agreeing_runs for p, h in state.held.items()} == held
    assert [(c.partition, c.by, c.proposed) for c in state.confirmations] == confirmed


async def test_a_confirmation_lets_the_next_commit_apply_the_held_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = States(monkeypatch)
    calls = _put(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    accepted = iso_utc_ms(NOW - timedelta(hours=1))
    states.rows[key] = CatalogState(
        state="held",
        rows=10,
        partitions={"": ec.PartitionState(rows=10, baseline=10, accepted_at=accepted)},
        held={"": ec.HeldPartition(proposed=2, first_held_at=accepted)},
    )
    states.rows[key] = ec.confirmed(states.rows[key], "", NOW, "req-1")
    ref = _ref()
    state = await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    assert calls[0]["held"] == set()
    assert (state.state, state.rows, state.held) == ("fresh", 2, {})
    assert state.partitions[""].baseline == 2


async def test_a_state_row_this_build_cannot_read_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a state row this build cannot read is taken for a first run's: every
    partition would pass the removal guard and the write would retire every record the
    run did not return. Nor is a failure recorded over it."""
    states = States(monkeypatch)
    calls = _put(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    states.unreadable.add(key)
    ref = _ref()
    with pytest.raises(OverloadedError) as e:
        await app.apply_run(ref, await app.project(ref, SERVICE, COLUMNS, ROWS))
    assert app.failure_code(e.value) == "busy"
    with pytest.raises(OverloadedError):
        await app.record_failure(ref, "busy")
    assert calls == [] and states.rows == {}


async def test_a_busy_state_lease_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    states = States(monkeypatch, free=False)
    calls = _put(monkeypatch)
    with pytest.raises(OverloadedError) as e:
        await app.apply_run(_ref(), await app.project(_ref(), SERVICE, COLUMNS, ROWS))
    assert app.failure_code(e.value) == "busy"
    assert calls == [] and states.rows == {}
    assert await app.record_failure(_ref(), "timeout") is None
    assert states.rows == {}


async def test_a_failure_is_recorded_under_the_state_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    states = States(monkeypatch)
    first = await app.record_failure(_ref(), "timeout")
    assert first is not None and (first.failures, first.last_error, first.entity_kind) == (
        1,
        "timeout",
        "service",
    )
    second = await app.record_failure(_ref(), "unavailable")
    assert second is not None and (second.failures, second.state) == (2, "stale")
    assert states.rows[("acme", "eng", "inventory:services")] == second
    # A failure under a newly approved spec is kept under that spec's digest.
    respecified = CatalogueRef("acme", "eng", "inventory", "d2", DECL)
    third = await app.record_failure(respecified, "rate_limited")
    assert third is not None and (third.spec_digest, third.failures) == ("d2", 3)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (OverloadedError("rollout", retry_after_s=30), "busy"),
        (ValidationError("too many", reason="limit"), "limit"),
        # The kind left between the run's read of it and the write.
        (ValidationError("no spec", reason="kind_unknown"), "kind_removed"),
        (ValidationError("no actor", reason="actor_invalid"), "failed"),
        (leases.ClaimExpired("cut"), "timeout"),
        (BackendUnavailableError("down"), "unavailable"),
        (ConnectionResetError("reset"), "unavailable"),
        (RuntimeError("anything"), "failed"),
    ],
)
def test_each_commit_error_is_a_fixed_code(error: BaseException, code: str) -> None:
    assert app.failure_code(error) == code


# ---- removal


async def test_a_declaration_missed_twice_a_refresh_apart_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one read that missed a declaration marks it removed, or a read that was
    cut marks anything."""
    states = States(monkeypatch)
    retired = _retiring(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    states.rows[key] = CatalogState(state="fresh", rows=3, entity_kind="service")
    gone = Declarations([], complete=True)
    assert (
        await app.mark_removed(
            Declarations([], complete=False),
            dict(states.rows),
            [],
            now=NOW,
            refresh_s=3600,
            stop_at=1e18,
        )
        == 0
    )
    assert states.rows[key].missing_since == ""
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
        == 0
    )
    assert states.rows[key].missing_since == iso_utc_ms(NOW)
    soon = NOW + timedelta(seconds=60)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=soon, refresh_s=3600, stop_at=1e18)
        == 0
    )
    later = NOW + timedelta(seconds=3600)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=later, refresh_s=3600, stop_at=1e18)
        == 1
    )
    assert (states.rows[key].state, states.rows[key].rows) == ("removed", 0)
    # The records retire at the removal time, which the purge counts the window from.
    assert retired == [("acme", "eng", "service", "catalog:inventory/services", later)]
    assert states.rows[key].removed_at == iso_utc_ms(later)
    # Removed with its records retired: no later pass retires again.
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=later, refresh_s=3600, stop_at=1e18)
        == 0
    )
    assert len(retired) == 1


async def test_a_catalogue_removed_without_retiring_its_records_retires_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A catalogue marked removed with no removal time, by a build that retired nothing on
    removal, keeps its records live until this build removes it again."""
    states = States(monkeypatch)
    retired = _retiring(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    missed = iso_utc_ms(NOW - timedelta(hours=2))
    states.rows[key] = CatalogState(
        state="removed", entity_kind="service", rows=3, missing_since=missed
    )
    gone = Declarations([], complete=True)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
        == 1
    )
    assert retired == [("acme", "eng", "service", "catalog:inventory/services", NOW)]
    assert (states.rows[key].removed_at, states.rows[key].rows) == (iso_utc_ms(NOW), 0)


def _retiring(monkeypatch: pytest.MonkeyPatch, *, fails: bool = False) -> list[tuple[Any, ...]]:
    retired: list[tuple[Any, ...]] = []

    async def retire_origin(org: str, ns: str, kind: str, origin: str, at: datetime) -> int:
        if fails:
            raise OverloadedError("busy", retry_after_s=30)
        retired.append((org, ns, kind, origin, at))
        return 3

    monkeypatch.setattr(app, "retire_origin", retire_origin)
    return retired


async def test_a_removal_whose_records_could_not_retire_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a catalogue is marked removed while its records stay live."""
    states = States(monkeypatch)
    _retiring(monkeypatch, fails=True)
    key = ("acme", "eng", "inventory:services")
    missed = iso_utc_ms(NOW - timedelta(hours=2))
    states.rows[key] = CatalogState(state="fresh", entity_kind="service", missing_since=missed)
    gone = Declarations([], complete=True)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
        == 0
    )
    assert states.rows[key].state == "fresh"
    retired = _retiring(monkeypatch)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
        == 1
    )
    assert states.rows[key].state == "removed" and len(retired) == 1


async def test_a_declaration_found_again_clears_its_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    states = States(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    removed = ("acme", "eng", "inventory:hosts")
    states.rows[key] = CatalogState(state="fresh", missing_since=iso_utc_ms(NOW))
    states.rows[removed] = CatalogState(state="removed", missing_since=iso_utc_ms(NOW), rows=3)
    back = Declarations([_ref(), _ref(op="hosts")], complete=True)
    await app.mark_removed(back, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
    assert (states.rows[key].state, states.rows[key].missing_since) == ("fresh", "")
    # A catalogue declared again reads as waiting for its first run, not removed.
    assert (states.rows[removed].state, states.rows[removed].rows) == ("first_run", 3)


async def test_no_miss_is_noted_past_the_removals_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the removals of a pass run past their bound: each retires every live
    record of its catalogue, so many at once would starve the purge and the runs. A
    declaration found again still has its miss cleared, so two misses stay consecutive."""
    states = States(monkeypatch)
    retired = _retiring(monkeypatch)
    missed = iso_utc_ms(NOW - timedelta(hours=2))
    gone, back = ("acme", "eng", "inventory:gone"), ("acme", "eng", "inventory:services")
    states.rows[gone] = CatalogState(state="fresh", entity_kind="service", missing_since=missed)
    states.rows[back] = CatalogState(state="fresh", entity_kind="service", missing_since=missed)
    decls = Declarations([_ref()], complete=True)
    assert (
        await app.mark_removed(decls, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=0.0)
        == 0
    )
    assert (retired, states.rows[gone].state) == ([], "fresh")
    assert states.rows[back].missing_since == ""
    assert (
        await app.mark_removed(decls, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
        == 1
    )
    assert states.rows[gone].state == "removed" and len(retired) == 1


async def test_an_org_that_takes_no_work_keeps_its_catalogues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = States(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    states.rows[key] = CatalogState(
        state="fresh", missing_since=iso_utc_ms(NOW - timedelta(days=1))
    )
    gone = Declarations([], complete=True)
    assert (
        await app.mark_removed(
            gone, dict(states.rows), ["acme"], now=NOW, refresh_s=3600, stop_at=1e18
        )
        == 0
    )
    assert states.rows[key].state == "fresh"


def _removals(monkeypatch: pytest.MonkeyPatch, *answers: int | BaseException) -> list[tuple]:
    calls: list[tuple] = []
    left = list(answers)

    async def remove_expired(
        org: str, ns: str, kind: str, origin: str, history_days: int, **kw: Any
    ) -> int:
        calls.append((org, ns, kind, origin, history_days, kw["actor"], kw["limit"]))
        answer = left.pop(0) if left else 0
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(app, "remove_expired", remove_expired)
    return calls


def _left(monkeypatch: pytest.MonkeyPatch, *origins: str) -> list[str]:
    """The origins still holding a retired record, in or past the window; answers the
    origins asked about."""
    asked: list[str] = []

    async def retired_left(org: str, ns: str, kind: str, origin: str) -> bool:
        asked.append(origin)
        return origin in origins

    monkeypatch.setattr(app, "retired_left", retired_left)
    return asked


def _removed(days_ago: int, **over: Any) -> CatalogState:
    at = iso_utc_ms(NOW - timedelta(days=days_ago))
    return CatalogState(state="removed", entity_kind="service", removed_at=at, **over)


async def test_a_removed_catalogue_past_the_history_window_is_purged_oldest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a removed catalogue's records are never removed, a purged one is read
    again, or one still inside the window loses its records."""
    states = States(monkeypatch)
    calls = _removals(monkeypatch, 5, 0)
    asked = _left(monkeypatch)
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 180)
    old, older, recent = (
        ("acme", "eng", "inventory:old"),
        ("acme", "eng", "inventory:older"),
        ("acme", "eng", "inventory:recent"),
    )
    states.rows.update({old: _removed(200), older: _removed(300), recent: _removed(10)})
    states.rows[("acme", "eng", "inventory:done")] = _removed(400, purged=True)
    states.rows[("paused", "eng", "inventory:old")] = _removed(400)
    decls = Declarations([], complete=True)
    stop = worker.time.monotonic() + 60
    n = await app.purge_removed(decls, dict(states.rows), ["paused"], now=NOW, stop_at=stop)
    assert n == 5
    assert [c[3] for c in calls] == ["catalog:inventory/older", "catalog:inventory/old"]
    assert calls[0][4:] == (180, "process:entity-catalog", app.REMOVE_BATCH)
    assert (states.rows[older].purged, states.rows[old].purged) == (False, True)
    assert not states.rows[recent].purged
    # Only the call that removed nothing asks whether anything is left.
    assert asked == ["catalog:inventory/old"]


async def test_a_removed_catalogue_is_purged_only_once_no_retired_record_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass past the catalogue's window marks it purged while a record the
    window still keeps on the database's clock is left, retired after the removal time:
    no later pass would delete it."""
    states = States(monkeypatch)
    _removals(monkeypatch)
    origin = "catalog:inventory/old"
    _left(monkeypatch, origin)
    key = ("acme", "eng", "inventory:old")
    states.rows[key] = _removed(200)
    gone = Declarations([], complete=True)
    assert await app.purge_removed(gone, dict(states.rows), [], now=NOW, stop_at=1e18) == 0
    assert not states.rows[key].purged
    _left(monkeypatch)
    assert await app.purge_removed(gone, dict(states.rows), [], now=NOW, stop_at=1e18) == 0
    assert states.rows[key].purged


@pytest.mark.parametrize(("failures", "shown"), [(1, "first_run"), (2, "stale")])
async def test_a_catalogue_removed_declared_again_and_failing_is_removed_and_purged_again(
    monkeypatch: pytest.MonkeyPatch, failures: int, shown: str
) -> None:
    """Fails when a catalogue declared again after its removal, whose runs then failed, is
    never removed again once undeclared: a run that failed part way may have left records
    live, which nothing would retire, and the purge would mark it done over them."""
    states = States(monkeypatch)
    retired = _retiring(monkeypatch)
    calls = _removals(monkeypatch)
    _left(monkeypatch)
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 180)
    key = ("acme", "eng", "inventory:services")
    states.rows[key] = _removed(30)
    for _ in range(failures):
        await app.record_failure(_ref(), "failed")
    assert (states.rows[key].state, states.rows[key].removed_at) == (shown, "")
    gone = Declarations([], complete=True)
    later = NOW + timedelta(hours=1)
    await app.mark_removed(gone, dict(states.rows), [], now=NOW, refresh_s=3600, stop_at=1e18)
    assert (
        await app.mark_removed(gone, dict(states.rows), [], now=later, refresh_s=3600, stop_at=1e18)
        == 1
    )
    assert len(retired) == 1
    assert (states.rows[key].state, states.rows[key].removed_at) == ("removed", iso_utc_ms(later))
    due = later + timedelta(days=180)
    await app.purge_removed(gone, dict(states.rows), [], now=due, stop_at=1e18)
    assert [c[3] for c in calls] == ["catalog:inventory/services"]
    assert states.rows[key].purged


async def test_a_purge_declared_again_or_past_its_stop_removes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = States(monkeypatch)
    calls = _removals(monkeypatch)
    states.rows[("acme", "eng", "inventory:services")] = _removed(400)
    back = Declarations([_ref()], complete=True)
    assert await app.purge_removed(back, dict(states.rows), [], now=NOW, stop_at=1e18) == 0
    gone = Declarations([], complete=True)
    assert await app.purge_removed(gone, dict(states.rows), [], now=NOW, stop_at=0.0) == 0
    assert calls == []


async def test_a_failed_purge_is_logged_and_left_to_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = States(monkeypatch)
    _removals(monkeypatch, OverloadedError("busy", retry_after_s=30), 4)
    first, second = ("acme", "eng", "inventory:a"), ("acme", "eng", "inventory:b")
    states.rows.update({first: _removed(300), second: _removed(200)})
    gone = Declarations([], complete=True)
    assert await app.purge_removed(gone, dict(states.rows), [], now=NOW, stop_at=1e18) == 4
    assert not states.rows[first].purged


async def test_a_run_removes_what_its_history_window_left_and_a_failure_stays_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _removals(monkeypatch, 7, BackendUnavailableError("down"))
    assert await app.expire(_ref()) == 7
    assert calls[0][:4] == ("acme", "eng", "service", "catalog:inventory/services")
    assert await app.expire(_ref()) == 0


# ---- the pass


class Pass:
    """A pass's world: the gate, the declarations, the stored states and the runs made."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, refs: list[CatalogueRef], *, fleet: bool = True
    ) -> None:
        self.refs = refs
        self.states: dict[tuple[str, str, str], CatalogState] = {}
        self.ran: list[str] = []
        self.declarations_read = 0
        self.refused: list[str] = []
        self.removals: list[float] = []
        self.purges: list[float] = []

        async def fleet_at(_ch: Any, _migration: int) -> bool:
            return fleet

        async def work_refused() -> list[str]:
            return self.refused

        async def declarations() -> Declarations:
            self.declarations_read += 1
            return Declarations(list(self.refs), complete=True)

        async def read_all() -> tuple[dict[tuple[str, str, str], CatalogState], bool]:
            return dict(self.states), True

        async def mark_removed(*_: Any, **kw: Any) -> int:
            self.removals.append(kw["stop_at"])
            return 0

        async def purge_removed(*_: Any, **kw: Any) -> int:
            self.purges.append(kw["stop_at"])
            return 0

        async def refresh_one(ref: CatalogueRef) -> None:
            self.ran.append(f"{ref.org}/{ref.namespace}/{ref.key}")

        monkeypatch.setattr(worker.machines, "fleet_at", fleet_at)
        monkeypatch.setattr(worker, "get_client", lambda: None)
        monkeypatch.setattr(worker.org_registry, "work_refused", work_refused)
        monkeypatch.setattr(worker.catalogues, "declarations", declarations)
        monkeypatch.setattr(worker.entity_catalog_state, "read_all", read_all)
        monkeypatch.setattr(worker.entity_catalog, "mark_removed", mark_removed)
        monkeypatch.setattr(worker.entity_catalog, "purge_removed", purge_removed)
        monkeypatch.setattr(worker, "_refresh_one", refresh_one)
        monkeypatch.setattr(worker, "utc_now", lambda: NOW)


async def test_no_catalogue_runs_until_every_process_reads_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = Pass(monkeypatch, [_ref()], fleet=False)
    await worker.run_pass()
    assert (world.declarations_read, world.ran) == (0, [])


async def test_a_pass_on_a_cut_read_of_the_declarations_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a read of the declarations cut at its bound leaves the same catalogues
    out of every pass without a word."""
    world = Pass(monkeypatch, [_ref()])

    async def declarations() -> Declarations:
        return Declarations(list(world.refs), complete=False)

    monkeypatch.setattr(worker.catalogues, "declarations", declarations)
    with caplog.at_level("WARNING", logger=worker.log.name):
        await worker.run_pass()
    assert "entity catalogue declarations past the read's bound or unreadable: 1 read" in (
        caplog.text
    )
    assert world.ran == ["acme/eng/inventory:services"]


async def test_a_pass_runs_the_due_catalogues_never_run_first_then_the_oldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refs = [_ref(op="old"), _ref(op="new"), _ref(op="recent"), _ref(op="older"), _ref(org="paused")]
    world = Pass(monkeypatch, refs)
    world.refused = ["paused"]
    ago = lambda s: iso_utc_ms(NOW - timedelta(seconds=s))  # noqa: E731
    world.states[("acme", "eng", "inventory:old")] = CatalogState(
        spec_digest="d1", last_attempt_at=ago(4000)
    )
    world.states[("acme", "eng", "inventory:older")] = CatalogState(
        spec_digest="d1", last_attempt_at=ago(9000)
    )
    world.states[("acme", "eng", "inventory:recent")] = CatalogState(
        spec_digest="d1", last_attempt_at=ago(60)
    )
    monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 3600)
    await worker.run_pass()
    assert world.ran == [
        "acme/eng/inventory:new",
        "acme/eng/inventory:older",
        "acme/eng/inventory:old",
    ]


async def test_a_pass_removes_and_purges_catalogues_each_within_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = Pass(monkeypatch, [])
    before = worker.time.monotonic()
    await worker.run_pass()
    (removals,), (purges,) = world.removals, world.purges
    assert before + worker.REMOVE_S <= removals <= purges
    assert purges <= worker.time.monotonic() + worker.REMOVE_S


async def test_a_catalogue_held_back_waits_for_its_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Pass(monkeypatch, [_ref()])
    worker._BACKOFF[("acme", "eng", "inventory:services")] = worker.time.monotonic() + 60
    await worker.run_pass()
    assert world.ran == []
    worker._BACKOFF[("acme", "eng", "inventory:services")] = worker.time.monotonic() - 1
    await worker.run_pass()
    assert world.ran == ["acme/eng/inventory:services"]
    assert worker._BACKOFF == {}


async def test_a_pass_starts_no_run_it_could_not_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    world = Pass(monkeypatch, [_ref()])
    monkeypatch.setattr(worker.pass_context, "time_left", lambda: worker.RUN_WORK_S - 1)
    await worker.run_pass()
    assert world.ran == []


async def test_a_pass_marks_removals_before_runs_that_fill_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the removals wait for the pass's runs, which may use up its time, so a
    catalogue two complete reads missed a refresh apart is left unmarked or marked late."""
    mark_removed = app.mark_removed
    world = Pass(monkeypatch, [_ref(op="first"), _ref(op="second")])
    monkeypatch.setattr(worker.entity_catalog, "mark_removed", mark_removed)
    states = States(monkeypatch)
    gone = ("acme", "eng", "inventory:gone")
    states.rows[gone] = CatalogState(
        state="fresh", missing_since=iso_utc_ms(NOW - timedelta(seconds=3600))
    )
    world.states = states.rows
    monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 3600)
    left = [worker.RUN_WORK_S + 1]
    seen: list[str] = []

    async def refresh_one(ref: CatalogueRef) -> None:
        seen.append(states.rows[gone].state)
        left[0] = worker.RUN_WORK_S - 1  # this run used up the pass

    monkeypatch.setattr(worker, "_refresh_one", refresh_one)
    monkeypatch.setattr(worker.pass_context, "time_left", lambda: left[0])
    await worker.run_pass()
    assert seen == ["removed"]
    assert states.rows[gone].state == "removed"


async def test_a_catalogue_declared_again_whose_rewrite_fails_stops_no_other_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rewrite of a catalogue declared again escapes the removals: a lease
    store that does not answer, or a state row this build cannot read, would then skip
    the other catalogues' removals, the purge and every run of the pass."""
    mark_removed = app.mark_removed
    world = Pass(monkeypatch, [_ref(op="lease"), _ref(op="unread"), _ref(op="back")])
    monkeypatch.setattr(worker.entity_catalog, "mark_removed", mark_removed)
    states = States(monkeypatch)
    retired = _retiring(monkeypatch)
    lease, unread, back, gone = (
        ("acme", "eng", f"inventory:{op}") for op in ("lease", "unread", "back", "gone")
    )
    missed = iso_utc_ms(NOW - timedelta(seconds=3600))
    for key in (lease, unread, back, gone):
        states.rows[key] = CatalogState(
            state="fresh", spec_digest="d1", entity_kind="service", missing_since=missed
        )
    states.unreadable.add(unread)
    holding = app.leases.holding

    def lease_store_down(name: str, **kw: Any) -> Any:
        if name == ec.state_lease(*lease):
            raise leases.LeaseUnavailable("the lease store did not answer")
        return holding(name, **kw)

    monkeypatch.setattr(app.leases, "holding", lease_store_down)
    world.states = states.rows
    monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 3600)
    await worker.run_pass()
    assert states.rows[back].missing_since == ""
    assert states.rows[lease].missing_since == missed
    assert states.rows[gone].state == "removed" and len(retired) == 1
    assert len(world.purges) == 1
    assert world.ran == [
        "acme/eng/inventory:lease",
        "acme/eng/inventory:unread",
        "acme/eng/inventory:back",
    ]


def _holding(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[tuple[str, str], int],
    inactive: set[tuple[str, str]] | BaseException,
) -> list[list[tuple[str, str]]]:
    """The partitions held per namespace and the namespaces no longer active (or the
    error their read raises); answers the namespaces each read asked about."""
    asked: list[list[tuple[str, str]]] = []

    async def held_counts() -> dict[tuple[str, str], int]:
        return dict(held)

    async def inactive_namespaces(pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        asked.append(pairs)
        if isinstance(inactive, BaseException):
            raise inactive
        return inactive & set(pairs)

    monkeypatch.setattr(app.store, "held_counts", held_counts)
    monkeypatch.setattr(app.source_store, "inactive_namespaces", inactive_namespaces)
    return asked


async def test_the_held_count_leaves_out_a_refused_org_and_an_inactive_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hold of a suspended org or of a deleted namespace, which `ops.incidents`
    does not list, is counted: LoomCatalogueHeld would fire with nothing to act on for as
    long as the org or the namespace stays so."""
    held = {("acme", "eng"): 2, ("acme", "ops"): 1, ("acme", "gone"): 1, ("paused", "eng"): 1}
    asked = _holding(monkeypatch, held, {("acme", "gone")})
    assert await app.held_partitions(["paused"]) == 3
    assert asked == [[("acme", "eng"), ("acme", "gone"), ("acme", "ops")]]


async def test_a_pass_publishes_the_held_count_and_one_it_cannot_count_stops_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass does not publish the held partitions for the gauge to report past
    the next pass's start, or a namespace read that fails cuts the removals and the runs."""
    world = Pass(monkeypatch, [_ref()])
    published: list[tuple[int, float]] = []

    def set_held(count: int, *, fresh_for: float) -> None:
        published.append((count, fresh_for))

    monkeypatch.setattr(worker.metrics_gauges, "set_entity_catalog_held", set_held)
    _holding(monkeypatch, {("acme", "eng"): 1}, set())
    await worker.run_pass()
    assert published == [(1, worker.HELD_GAUGE_FRESH_S)]
    assert worker.HELD_GAUGE_FRESH_S >= worker.MAX_PASS_SECONDS + 60

    _holding(monkeypatch, {("acme", "eng"): 1}, BackendUnavailableError("no answer"))
    world.ran.clear()
    await worker.run_pass()
    assert published == [(1, worker.HELD_GAUGE_FRESH_S)]
    assert len(world.purges) == 2 and world.ran == ["acme/eng/inventory:services"]


def test_the_held_gauge_reports_until_stale_and_only_in_the_lease_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(metrics_gauges.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(leader, "current", lambda: None)  # no lease: workers run anyway
    metrics_gauges.set_entity_catalog_held(3, fresh_for=worker.HELD_GAUGE_FRESH_S)
    [reading] = metrics_gauges._entity_catalog_held_reading(None)
    assert (reading.value, reading.attributes) == (3, None)
    monkeypatch.setattr(leader, "current", lambda: SimpleNamespace(held=False))
    assert metrics_gauges._entity_catalog_held_reading(None) == []
    monkeypatch.setattr(leader, "current", lambda: None)
    clock.advance(worker.HELD_GAUGE_FRESH_S)
    assert metrics_gauges._entity_catalog_held_reading(None) == []


def test_the_run_lease_outlasts_every_step_of_a_run() -> None:
    assert worker.RUN_WORK_S > worker.RUN_DEADLINE_S + worker.APPLY_ATTEMPTS * app.STATE_WAIT_S
    assert worker.RUN_LEASE_TTL_S >= leases.claim_ttl_s(worker.RUN_WORK_S)
    assert worker.MAX_PASS_SECONDS > worker.RUN_WORK_S


# ---- one run


def _leg(
    state: str = "searched", *, rows: list[tuple[str, str, str]] | None = None, exact: bool = True
) -> LegResult:
    held = rows if rows is not None else ROWS
    return LegResult(
        id="l1",
        namespace="eng",
        registration_id="r1",
        source_name="inventory",
        engine="clickhouse",
        operation_id="services",
        credential_mode="service",
        state=state,  # type: ignore[arg-type]
        reason=None,
        rows=len(held),
        bytes=0,
        locators=(),
        table=ResultTable(
            columns=(("id", "String"), ("title", "String"), ("tier", "String")),
            rows=tuple(held),
            total=len(held),
            total_exact=exact,
        ),
    )


class Run:
    """One run's world: the kind, the live call, the commit and the failures recorded."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, kind: EntitySpec | None = SERVICE
    ) -> None:
        self.recorded: list[str] = []
        self.applied: list[tuple[str, int]] = []
        self.calls: list[dict[str, Any]] = []
        self.leg: LegResult | BaseException = _leg()
        self.apply_errors: list[BaseException] = []
        self.record_answers: CatalogState | None = CatalogState()
        self.projections = 0
        self.kinds_read: list[bool] = []
        self.expired: list[str] = []

        async def entity_kind(org: str, ns: str, name: str, *, fresh: bool) -> EntitySpec | None:
            self.kinds_read.append(fresh)
            return kind if name == "service" else None

        async def run_service(
            org: str, ns: str, name: str, op: str, params: Any, deadline: float, **kw: Any
        ) -> LegResult:
            self.calls.append({"name": name, "op": op, "params": params, **kw})
            if isinstance(self.leg, BaseException):
                raise self.leg
            return self.leg

        project = app.project

        async def projected(
            ref: CatalogueRef, spec: EntitySpec, columns: list[str], rows: Any
        ) -> Projected:
            self.projections += 1
            return await project(ref, spec, columns, rows)

        async def apply_run(ref: CatalogueRef, projected: Projected) -> CatalogState:
            if self.apply_errors:
                raise self.apply_errors.pop(0)
            rows = len(projected.records)
            self.applied.append((provenance.pipeline_actor_var.get(), rows))
            return CatalogState(state="fresh", rows=rows)

        async def current_state(ref: CatalogueRef) -> CatalogState | None:
            return None

        async def record_failure(ref: CatalogueRef, code: str) -> CatalogState | None:
            self.recorded.append(code)
            return self.record_answers

        async def still_approved(ref: CatalogueRef) -> bool:
            return True

        async def expire(ref: CatalogueRef) -> int:
            self.expired.append(ref.key)
            return 0

        monkeypatch.setattr(worker, "entity_kind", entity_kind)
        monkeypatch.setattr(worker.catalogues, "still_approved", still_approved)
        monkeypatch.setattr(worker.broker, "run_service", run_service)
        monkeypatch.setattr(worker.entity_catalog, "project", projected)
        monkeypatch.setattr(worker.entity_catalog, "apply_run", apply_run)
        monkeypatch.setattr(worker.entity_catalog, "record_failure", record_failure)
        monkeypatch.setattr(worker.entity_catalog, "current_state", current_state)
        monkeypatch.setattr(worker.entity_catalog, "expire", expire)
        monkeypatch.setattr(worker, "APPLY_RETRY_S", 0.0)


async def test_a_run_calls_the_operation_with_no_parameters_and_commits_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(monkeypatch)
    await worker._run(_ref())
    (call,) = run.calls
    assert (call["name"], call["op"], call["params"]) == ("inventory", "services", {})
    assert call["max_rows"] == ec.PUT_ROWS_MAX
    assert call["fields"] == {"id", "title", "tier"}
    assert run.applied == [("process:entity-catalog", 2)]
    assert run.recorded == []
    # Past the cache, which may predate a kind registered on another replica.
    assert run.kinds_read == [True]
    assert run.expired == ["inventory:services"]


@pytest.mark.parametrize(
    ("leg", "code"),
    [
        # Fewer rows than the run's bound, and more upstream: the operation's own bound.
        (_leg(exact=False), "operation_cap"),
        (_leg("rate_limited"), "rate_limited"),
        (_leg("unavailable"), "unavailable"),
        # run_service's own: the registration or its operation left since the read.
        (LookupError("gone"), "not_found"),
        # A fault in the call, which never reads as an operation the upstream lacks.
        (KeyError("class"), "failed"),
        (BackendUnavailableError("down"), "unavailable"),
    ],
)
async def test_a_run_that_read_no_whole_catalogue_commits_nothing(
    monkeypatch: pytest.MonkeyPatch, leg: LegResult | BaseException, code: str
) -> None:
    run = Run(monkeypatch)
    run.leg = leg
    await worker._run(_ref())
    assert (run.applied, run.recorded, run.expired) == ([], [code], [])


async def test_the_live_call_keeps_only_the_declared_columns_in_the_operations_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an undeclared column enters the answer, its byte bound or its memory."""
    reg = registration("inventory", engine="clickhouse")
    op = Operation(
        id="services",
        kind="query",
        title="Services",
        description="",
        body={"sql": "SELECT 1"},
        params=(),
        columns=tuple((c, "String") for c in ("note", "tier", "id", "secret", "title")),
    )
    legs: list[Leg] = []

    async def head(org: str, ns: str, name: str, **_: Any) -> Any:
        return reg

    async def active_spec(_reg: Any) -> Spec:
        return Spec("d1", reg.namespace, reg.source_name, {op.id: op})

    async def run_service_legs(sent: list[Leg], deadline: float) -> list[LegResult]:
        legs.extend(sent)
        return [_leg()]

    monkeypatch.setattr(broker.registrations, "head", head)
    monkeypatch.setattr(broker.registrations, "active_spec", active_spec)
    monkeypatch.setattr(broker, "run_service_legs", run_service_legs)
    deadline = worker.time.monotonic() + 5
    await broker.run_service(
        "acme", "eng", "inventory", "services", {}, deadline, fields=ec.declared_columns(DECL)
    )
    await broker.run_service("acme", "eng", "inventory", "services", {}, deadline)
    assert [leg.fields for leg in legs] == [("tier", "id", "title"), None]


async def test_a_kind_no_longer_registered_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(monkeypatch, kind=None)
    await worker._run(_ref())
    assert (run.calls, run.recorded) == ([], ["kind_removed"])


async def test_a_dropped_connection_in_the_commit_is_retried_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(monkeypatch)
    run.apply_errors = [ConnectionResetError("reset")]
    await worker._run(_ref())
    assert (len(run.applied), run.recorded, run.projections) == (1, [], 1)
    run.apply_errors = [ConnectionResetError("reset"), ConnectionResetError("reset")]
    await worker._run(_ref())
    assert run.recorded == ["unavailable"]


async def test_a_refused_commit_is_recorded_by_its_code(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Run(monkeypatch)
    run.apply_errors = [ValidationError("bound", reason="limit")]
    await worker._run(_ref())
    assert (run.applied, run.recorded) == ([], ["limit"])


async def test_a_failure_the_state_lease_kept_out_holds_the_catalogue_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(monkeypatch)
    run.leg = _leg("unavailable")
    run.record_answers = None
    await worker._run(_ref())
    assert worker._BACKOFF[("acme", "eng", "inventory:services")] > worker.time.monotonic()


async def test_a_run_another_replica_holds_is_left_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[CatalogueRef] = []

    @asynccontextmanager
    async def held(name: str, **_: Any) -> AsyncIterator[bool]:
        yield False

    async def run(ref: CatalogueRef) -> None:
        ran.append(ref)

    monkeypatch.setattr(worker.leases, "holding", held)
    monkeypatch.setattr(worker, "_run", run)
    await worker._refresh_one(_ref())
    assert ran == []


async def test_a_run_another_copy_made_since_the_pass_read_is_not_made_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass whose read of the states came before another copy's commit runs
    the catalogue again once the run lease frees, repeating its upstream read."""
    states = States(monkeypatch)
    ran: list[CatalogueRef] = []

    async def run(ref: CatalogueRef) -> None:
        ran.append(ref)

    async def still_approved(ref: CatalogueRef) -> bool:
        return True

    monkeypatch.setattr(worker, "_run", run)
    monkeypatch.setattr(worker.catalogues, "still_approved", still_approved)
    monkeypatch.setattr(worker, "utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 3600)
    key = ("acme", "eng", "inventory:services")
    ago = lambda s: iso_utc_ms(NOW - timedelta(seconds=s))  # noqa: E731
    states.rows[key] = CatalogState(spec_digest="d1", state="fresh", last_attempt_at=ago(60))
    await worker._refresh_one(_ref())
    assert ran == []
    states.rows[key] = states.rows[key].model_copy(update={"last_attempt_at": ago(3600)})
    await worker._refresh_one(_ref())
    assert ran == [_ref()]


async def test_a_spec_approved_since_the_declarations_read_is_not_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run goes on under a declaration a newer approval dropped or changed
    while the pass ran others: the approval is the admin's consent to the scheduled read,
    and the live call would resolve the operation from the spec approved now."""
    States(monkeypatch)
    ran: list[CatalogueRef] = []
    reads: list[bool] = []
    approved = ["d1"]

    async def head(org: str, ns: str, name: str, *, fresh: bool = False) -> Any:
        reads.append(fresh)
        return registration(name, org=org, namespace=ns, active_spec=approved[0])

    async def run(ref: CatalogueRef) -> None:
        ran.append(ref)

    monkeypatch.setattr(worker.catalogues.registrations, "head", head)
    monkeypatch.setattr(worker, "_run", run)
    await worker._refresh_one(_ref())
    assert (ran, reads) == ([_ref()], [True])
    approved[0] = "d2"
    await worker._refresh_one(_ref())
    assert ran == [_ref()]


async def test_a_state_row_this_build_cannot_read_holds_the_catalogue_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a catalogue whose state row a later build wrote is tried at every check:
    the pass reads that row as a first run's, always due, and neither a run nor its
    failure can be recorded on it."""
    states = States(monkeypatch)
    ran: list[CatalogueRef] = []

    async def run(ref: CatalogueRef) -> None:
        ran.append(ref)

    monkeypatch.setattr(worker, "_run", run)
    key = ("acme", "eng", "inventory:services")
    states.unreadable.add(key)
    await worker._refresh_one(_ref())
    assert ran == [] and worker._BACKOFF[key] > worker.time.monotonic()
    # Any other refusal is the pass's to log, and holds nothing back.
    worker._BACKOFF.clear()

    async def busy(ref: CatalogueRef) -> CatalogState | None:
        raise OverloadedError("busy", retry_after_s=5)

    monkeypatch.setattr(worker.entity_catalog, "current_state", busy)
    with pytest.raises(OverloadedError):
        await worker._refresh_one(_ref())
    assert worker._BACKOFF == {}


async def test_a_catalogue_declared_with_another_kind_than_its_records_runs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a catalogue whose spec changed its kind runs: a run, a retirement and a
    removal each read one kind, so its records of the old kind would stay live."""
    states = States(monkeypatch)
    ran: list[CatalogueRef] = []

    async def run(ref: CatalogueRef) -> None:
        ran.append(ref)

    async def still_approved(ref: CatalogueRef) -> bool:
        return True

    monkeypatch.setattr(worker, "_run", run)
    monkeypatch.setattr(worker.catalogues, "still_approved", still_approved)
    key = ("acme", "eng", "inventory:services")
    states.rows[key] = CatalogState(spec_digest="d0", state="fresh", entity_kind="host", rows=2)
    await worker._refresh_one(_ref())
    assert ran == []
    refused = states.rows[key]
    assert (refused.last_error, refused.entity_kind, refused.rows) == ("kind_changed", "host", 2)
    # Recorded as a failure, it waits for the next refresh.
    await worker._refresh_one(_ref())
    assert (ran, states.rows[key].failures) == ([], 1)


async def test_a_run_its_lease_cut_is_recorded_as_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Run(monkeypatch)

    @asynccontextmanager
    async def cut(name: str, **_: Any) -> AsyncIterator[bool]:
        yield True
        raise leases.ClaimExpired("cut")

    monkeypatch.setattr(worker.leases, "holding", cut)
    await worker._refresh_one(_ref())
    assert run.recorded == ["timeout"]


async def test_a_timeout_on_a_state_row_this_build_cannot_read_holds_the_catalogue_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run its lease cut, whose state row a later build wrote meanwhile,
    leaves the catalogue due at the next check: the timeout cannot be recorded on that
    row, and the pass reads it as a first run's."""
    Run(monkeypatch)
    refusal = OverloadedError("unreadable", retry_after_s=30, reason="state_unreadable")

    async def refused(ref: CatalogueRef, code: str) -> CatalogState | None:
        raise refusal

    @asynccontextmanager
    async def cut(name: str, **_: Any) -> AsyncIterator[bool]:
        yield True
        raise leases.ClaimExpired("cut")

    monkeypatch.setattr(worker.entity_catalog, "record_failure", refused)
    monkeypatch.setattr(worker.leases, "holding", cut)
    await worker._refresh_one(_ref())
    assert worker._BACKOFF[("acme", "eng", "inventory:services")] > worker.time.monotonic()
    # Any other refusal is the pass's to log, and holds nothing back.
    worker._BACKOFF.clear()
    refusal = OverloadedError("busy", retry_after_s=5)
    with pytest.raises(OverloadedError):
        await worker._refresh_one(_ref())
    assert worker._BACKOFF == {}


async def test_a_failing_catalogue_of_a_newly_approved_spec_runs_once_a_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a catalogue whose approved spec changed is run again on every pass while
    its runs under that spec fail, spending the registration's budget each minute."""
    states = States(monkeypatch)
    key = ("acme", "eng", "inventory:services")
    states.rows[key] = CatalogState(
        spec_digest="d1", state="fresh", rows=2, last_attempt_at=iso_utc_ms(NOW)
    )
    ref = CatalogueRef("acme", "eng", "inventory", "d2", DECL)
    calls: list[str] = []
    clock = [NOW + timedelta(seconds=60)]

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    async def work_refused() -> list[str]:
        return []

    async def declarations() -> Declarations:
        return Declarations([ref], complete=True)

    async def read_all() -> tuple[dict[tuple[str, str, str], CatalogState], bool]:
        return dict(states.rows), True

    async def entity_kind(org: str, ns: str, name: str, **_: Any) -> EntitySpec | None:
        return SERVICE

    async def run_service(*args: Any, **kw: Any) -> LegResult:
        calls.append(args[3])
        return _leg("rate_limited")

    async def still_approved(ref: CatalogueRef) -> bool:
        return True

    monkeypatch.setattr(worker.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(worker, "get_client", lambda: None)
    monkeypatch.setattr(worker.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(worker.catalogues, "declarations", declarations)
    monkeypatch.setattr(worker.entity_catalog_state, "read_all", read_all)
    monkeypatch.setattr(worker, "entity_kind", entity_kind)
    monkeypatch.setattr(worker.broker, "run_service", run_service)
    monkeypatch.setattr(worker.catalogues, "still_approved", still_approved)
    monkeypatch.setattr(worker, "utc_now", lambda: clock[0])
    monkeypatch.setattr(app, "utc_now", lambda: clock[0])
    monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 3600)

    await worker.run_pass()
    assert calls == ["services"]
    failed = states.rows[key]
    assert (failed.spec_digest, failed.last_error, failed.rows) == ("d2", "rate_limited", 2)
    clock[0] += timedelta(seconds=60)
    await worker.run_pass()
    assert calls == ["services"]
    clock[0] += timedelta(seconds=3600)
    await worker.run_pass()
    assert calls == ["services", "services"]
    assert (states.rows[key].failures, states.rows[key].state) == (2, "stale")
