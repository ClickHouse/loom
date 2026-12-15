"""The review leg of the decision_cascade worker (`decision_review.review_records_leg`):
it rewrites the attestation of every decision whose records moved since its cursor,
keeps a decision it could not repair pending under its own namespace, pages by keyset
across passes, and stores an upgrade record for each attestation no record explains."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.store import MemoryRow
from tests.unit.test_decision_review import MID, SHA, T0, _decision, _World

OTHER = "33333333-3333-4333-8333-333333333333"


class _Clock:
    def __init__(self) -> None:
        self.mono = 0.0

    def monotonic(self) -> float:
        return self.mono

    def time(self) -> float:
        return T0.timestamp()


class _Leg:
    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.state: dict[str, Any] = {}
        self.saved: list[dict[str, Any]] = []
        self.heads: dict[tuple[str, str], MemoryRow] = {}
        self.head_reads: list[tuple[str, list[str]]] = []
        self.pages: list[tuple[Any, ...]] = []
        self.reviewed: list[tuple[str, str]] = []
        self.attested: dict[str, list[str]] = {}
        self.writes: list[dict[str, Any]] = []
        self.clock = _Clock()
        self.stop_after_pages = 0
        leg = self

        async def leg_state(org: str, **kw: Any) -> dict[str, Any]:
            return dict(leg.state)

        async def save_leg_state(org: str, detail: Any, **kw: Any) -> None:
            leg.state = dict(detail)
            leg.saved.append(dict(detail))

        async def reviewed_since(org: str, since: Any, *, after: Any, limit: int, **kw: Any) -> Any:
            leg.pages.append((since, after, limit))
            if leg.stop_after_pages and len(leg.pages) >= leg.stop_after_pages:
                leg.clock.mono = 1e9
            rest = [p for p in sorted(leg.reviewed) if after is None or p > tuple(after)]
            return rest[:limit]

        async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
            leg.head_reads.append((ns, sorted(ids)))
            return {i: leg.heads[(ns, i)] for i in ids if (ns, i) in leg.heads}

        async def namespaces(org: str, **kw: Any) -> list[str]:
            return sorted(leg.attested)

        async def attested_without_records(org: str, ns: str, *, limit: int, **kw: Any) -> Any:
            have = {r.memory_id for r in world.records}
            return [{"mid": m} for m in leg.attested.get(ns, []) if m not in have][:limit]

        async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str) -> int:
            leg.writes.append(
                {"id": str(row.memory_id), "actor": actor, "verified_at": verified_at}
            )
            return int(row.version) + 1

        monkeypatch.setattr(dr.store, "leg_state", leg_state)
        monkeypatch.setattr(dr.store, "save_leg_state", save_leg_state)
        monkeypatch.setattr(dr.store, "reviewed_since", reviewed_since)
        monkeypatch.setattr(dr.store, "namespaces_with_attested_decisions", namespaces)
        monkeypatch.setattr(dr.store, "attested_without_records", attested_without_records)
        monkeypatch.setattr(dr, "heads_by_ids", heads_by_ids)
        monkeypatch.setattr(dr, "time", self.clock)
        monkeypatch.setattr(dr, "_now", lambda: T0)
        monkeypatch.setattr(dr.org_registry, "takes_work", lambda org, refused: org not in refused)
        monkeypatch.setattr(mv, "write_attestation", write)

    async def run(self, org: str = "o", refused: tuple[str, ...] = ()) -> dr.LegCounts:
        return await dr.review_records_leg(org, refused, stop_at=100.0)


@pytest.fixture
def leg(monkeypatch: pytest.MonkeyPatch) -> _Leg:
    world = _World(monkeypatch)
    return _Leg(world, monkeypatch)


def _mid(n: int) -> str:
    return f"{n:08d}-0000-4000-8000-000000000000"


async def test_a_decision_whose_columns_disagree_is_rewritten(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    counts = await leg.run()
    assert counts.reconciled == 1
    assert leg.writes == [
        {
            "id": MID,
            "actor": "human:alice",
            "verified_at": (T0 + timedelta(seconds=1)).replace(tzinfo=None),
        }
    ]
    names = [(n, kw["actor"]) for n, kw in leg.world.audits]
    assert names == [
        ("decision.review.projection", dr.RECONCILE_ACTOR),
        ("decision.review.reconcile", dr.RECONCILE_ACTOR),
    ]
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_an_agreeing_decision_takes_no_lease(leg: _Leg) -> None:
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    assert (await leg.run()).reconciled == 0
    assert leg.world.leases == [] and leg.writes == []


async def test_a_busy_decision_stays_pending_under_its_namespace(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]] and leg.writes == []
    leg.world.busy = False
    leg.reviewed = []
    leg.head_reads.clear()
    leg.world.reads.clear()
    assert (await leg.run()).reconciled == 1
    assert leg.head_reads[0] == ("B", [MID]) and leg.world.reads[0] == [("B", MID)]
    assert leg.state["pending"] == []


async def test_a_row_another_write_fixed_or_removed_is_neither_audited_nor_counted(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read outside the lease disagrees; the read under it finds the attestation a
    concurrent verify wrote, then no head at all: nothing is written, audited or kept."""
    alice = leg.world.add("confirm", "human:alice", 1)
    fixed = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    leg.reviewed = [("ns", MID)]
    reads: list[dict[str, MemoryRow]] = []

    async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> Any:
        return reads.pop(0)

    monkeypatch.setattr(dr, "heads_by_ids", heads_by_ids)
    for under_lease in ({MID: fixed}, {}):
        reads[:] = [{MID: _decision()}, under_lease]
        leg.state.pop("reconciled_through", None)
        assert (await leg.run()).reconciled == 0
        assert reads == [] and leg.writes == [] and leg.world.audits == []
        assert leg.state["pending"] == []


async def test_a_pair_that_fails_again_is_pending_once(leg: _Leg) -> None:
    leg.world.add("confirm", "human:alice", 1)
    leg.heads[("B", MID)] = _decision(namespace="B")
    leg.state = {"converges": list(dr.CONVERGES), "pending": [["B", MID]]}
    leg.reviewed = [("B", MID)]
    leg.world.busy = True
    await leg.run()
    assert leg.state["pending"] == [["B", MID]]


async def test_an_idle_pass_stores_no_state(leg: _Leg) -> None:
    through = (T0 - timedelta(hours=1)).isoformat()
    leg.state = {
        "converges": list(dr.CONVERGES),
        "pending": [],
        "reconciled_through": through,
        "backfill_completed_at": T0.isoformat(),
    }
    await leg.run()
    assert leg.saved == [] and len(leg.pages) == 1
    # A record since moves the cursor.
    alice = leg.world.add("confirm", "human:alice", 1)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert len(leg.saved) == 1 and leg.state["reconciled_through"] != through


async def test_a_decision_past_the_record_limit_is_neither_repaired_nor_pending(leg: _Leg) -> None:
    leg.world.over_cap.add(MID)
    leg.heads[("ns", MID)] = _decision()
    leg.reviewed = [("ns", MID)]
    await leg.run()
    assert leg.writes == [] and leg.state["pending"] == []


async def test_the_reconcile_pages_by_keyset_across_passes(
    leg: _Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dr, "BACKFILL_ROWS", 2)
    leg.reviewed = [("a", _mid(i)) for i in range(3)] + [("b", _mid(i)) for i in range(2)]
    leg.stop_after_pages = 1
    await leg.run()
    assert leg.state["after"] == ["a", _mid(1)] and leg.state["run_started_at"] == T0.isoformat()
    assert "reconciled_through" not in leg.state
    leg.stop_after_pages = 0
    leg.clock.mono = 0.0
    await leg.run()
    afters = [p[1] for p in leg.pages]
    assert afters == [None, ("a", _mid(1)), ("b", _mid(0))]
    examined = [ids for _ns, ids in leg.head_reads]
    assert sorted(i for ids in examined for i in ids) == sorted(m for _n, m in leg.reviewed)
    assert "after" not in leg.state
    assert (
        leg.state["reconciled_through"]
        == (T0 - timedelta(seconds=dr.RECONCILE_MARGIN_S)).isoformat()
    )


async def test_the_backfill_stores_one_upgrade_record_per_attestation(leg: _Leg) -> None:
    at = T0.replace(tzinfo=None)
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=at
    )
    leg.heads[("ns", OTHER)] = _decision(
        memory_id=OTHER, verified_by="process:ci", verified_sha256=SHA, verified_at=at
    )
    leg.attested = {"ns": [MID, OTHER]}
    assert (await leg.run()).backfilled == 2
    assert sorted(leg.world.actions()) == [
        ("confirm", "human:carol", "upgrade"),
        ("process_checked", "process:ci", "upgrade"),
    ]
    assert "backfill_completed_at" not in leg.state
    # The next run finds none, and says the backfill is done.
    leg.state.pop("backfill_completed_at", None)
    assert (await leg.run()).backfilled == 0
    assert len(leg.world.records) == 2 and leg.state["backfill_completed_at"] == T0.isoformat()


async def test_a_busy_backfill_candidate_is_left_for_the_next_run(leg: _Leg) -> None:
    leg.heads[("ns", MID)] = _decision(
        verified_by="human:carol", verified_sha256=SHA, verified_at=T0
    )
    leg.attested = {"ns": [MID]}
    leg.world.busy = True
    assert (await leg.run()).backfilled == 0 and leg.world.records == []


async def test_a_refused_org_and_a_fleet_behind_read_nothing(leg: _Leg) -> None:
    leg.reviewed = [("ns", MID)]
    assert await leg.run(refused=("o",)) == dr.LegCounts()
    leg.world.fleet = False
    assert await leg.run() == dr.LegCounts()
    assert leg.pages == [] and leg.saved == []


def test_the_leg_reads_its_state_through_the_store_only() -> None:
    from pathlib import Path

    assert "code_index_state" not in Path(dr.__file__).read_text()
