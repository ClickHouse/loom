"""The patch fold worker (`server/erasure/workers/patch_fold.py`) and its mutation check
(`server/erasure/store/patch_fold.py`): which partitions a pass folds and in what order,
how a fold already done or failing is read, and the gauges it publishes."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import patch_parts, replicas
from server.core.patch_parts import Unfolded
from server.core.replicas import REPLICA_SKEW_S
from server.erasure.store import patch_fold as store
from server.erasure.store import retention_recalc as recalc_store
from server.erasure.store import retention_restamp as rr_store
from server.erasure.store.mutations import MutationFailed
from server.erasure.workers import patch_fold as worker
from server.settings import settings
from server.storage import retention_state
from server.workers import registry

NOW = datetime(2026, 6, 1, 12, 0)
LIMIT = 1_000_000
# A fold counts once it was created more than the clock margin after the oldest patch.
PAST_MARGIN = timedelta(seconds=REPLICA_SKEW_S + 1)
_REAL_CHECK = store.check_or_submit_fold


class _Table:
    """The unfolded partitions, the patch bytes and the folds a pass submits."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[Unfolded]) -> None:
        self.rows = rows
        self.bytes: dict[str, int] = {}
        self.folds: list[tuple[str, str, datetime]] = []
        self.failing: set[str] = set()
        self.clusters: list[str] = []
        monkeypatch.setattr(replicas, "cluster", self.cluster)
        monkeypatch.setattr(patch_parts, "unfolded", self.unfolded)
        monkeypatch.setattr(recalc_store, "server_now", self.server_now)
        monkeypatch.setattr(rr_store, "patch_bytes", self.patch_bytes)
        monkeypatch.setattr(rr_store, "patch_limit", self.patch_limit)
        monkeypatch.setattr(store, "check_or_submit_fold", self.check_or_submit_fold)
        monkeypatch.setattr(worker, "_seen", set())

    async def cluster(self, ch: Any) -> str:
        return "loom"

    async def unfolded(self, *, cluster: str, ch: Any = None) -> list[Unfolded]:
        self.clusters.append(cluster)
        return list(self.rows)

    async def server_now(self, ch: Any = None) -> datetime:
        return NOW

    async def patch_bytes(self, table: str, **_: Any) -> tuple[int, int]:
        return self.bytes.get(table, 0), 0

    async def patch_limit(self, table: str, **_: Any) -> int:
        return LIMIT

    async def check_or_submit_fold(
        self, table: str, partition_id: str, *, since: datetime, ch: Any = None
    ) -> bool:
        if partition_id in self.failing:
            raise MutationFailed(f"mutation 7 on {table} failed: no memory")
        self.folds.append((table, partition_id, since))
        return False


def _row(table: str, partition: str, minutes: int, rows: int = 10) -> Unfolded:
    return Unfolded(table, partition, rows, NOW - timedelta(minutes=minutes))


@pytest.mark.asyncio
async def test_a_partition_is_folded_by_age_or_when_its_table_passes_half_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _Table(
        monkeypatch,
        [
            _row("loom.memory", "202605", 11),
            _row("loom.memory", "202606", 9),
            _row("loom.chunks", "202606", 1),
        ],
    )
    world.bytes["loom.chunks"] = LIMIT // 2 + 1
    out = await worker.fold_pass(None)
    assert world.folds == [
        ("loom.memory", "202605", NOW - timedelta(minutes=11) + PAST_MARGIN),
        ("loom.chunks", "202606", NOW - timedelta(minutes=1) + PAST_MARGIN),
    ]
    assert out == {"partitions_unfolded": 3, "due": 2, "folds_waiting": 2, "folds_failed": 0}
    assert world.clusters == ["loom"]


@pytest.mark.asyncio
async def test_a_pass_folds_the_oldest_first_and_at_most_its_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_row("loom.memory", f"p{i:03d}", 20 + i) for i in range(60)]
    world = _Table(monkeypatch, rows)
    out = await worker.fold_pass(None)
    assert len(world.folds) == worker.PARTITIONS_PER_PASS
    assert [p for _, p, _ in world.folds[:2]] == ["p059", "p058"]
    assert out["due"] == 60


@pytest.mark.asyncio
async def test_a_failing_fold_is_counted_and_the_pass_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _Table(monkeypatch, [_row("loom.memory", "a", 30), _row("loom.memory", "b", 20)])
    world.failing = {"a"}
    out = await worker.fold_pass(None)
    assert [p for _, p, _ in world.folds] == ["b"]
    assert (out["folds_failed"], out["folds_waiting"]) == (1, 1)


@pytest.mark.asyncio
async def test_the_gauges_read_each_table_and_fall_to_zero_once_folded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _Table(
        monkeypatch,
        [_row("loom.memory", "a", 40, rows=5), _row("loom.memory", "b", 15, rows=7)],
    )
    await worker.fold_pass(None)
    key = (("table", "loom.memory"),)
    assert retention_state.readings("patch_rows_unfolded")[key] == 12.0
    assert retention_state.readings("patch_oldest_unfolded_age_seconds")[key] == 2400.0
    world.rows = []
    await worker.fold_pass(None)
    assert retention_state.readings("patch_rows_unfolded")[key] == 0.0
    assert retention_state.readings("patch_oldest_unfolded_age_seconds")[key] == 0.0


def test_the_gauges_stay_current_for_three_of_the_workers_own_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fold worker passes every PASS_S, the registry's interval, whatever interval the
    retention workers that publish beside it run at: a short one does not drop its gauges
    between passes."""
    assert registry.worker_spec(worker.WORKER).interval_seconds == worker.PASS_S
    monkeypatch.setattr(settings, "retention_reconcile_interval_seconds", 5)
    clock = [1000.0]
    monkeypatch.setattr(retention_state, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(worker, "_seen", set())
    worker._publish([_row("loom.memory", "a", 40, rows=5)], NOW)
    key = (("table", "loom.memory"),)
    clock[0] += 3 * worker.PASS_S - 1
    assert retention_state.readings("patch_rows_unfolded") == {key: 5.0}
    clock[0] += 1
    assert retention_state.readings("patch_rows_unfolded") == {}


class _Mutations:
    """The folds in the mutation log, oldest first: `latest_mutation` answers the newest one
    created at or after the `since` asked, as `system.mutations` would."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *folds: dict[str, Any]) -> None:
        self.folds = list(folds)
        self.asked: list[tuple[str, str, datetime]] = []
        self.folded: list[tuple[str, str, bool]] = []
        self.killed: list[str] = []
        monkeypatch.setattr(store, "latest_mutation", self.latest_mutation)
        monkeypatch.setattr(store, "kill_mutation", self.kill_mutation)
        monkeypatch.setattr(patch_parts, "fold", self.fold)

    async def latest_mutation(
        self, table: str, tag: str, *, since: datetime, ch: Any = None
    ) -> dict[str, Any] | None:
        self.asked.append((table, tag, since))
        return next((f for f in reversed(self.folds) if f["create_time"] >= since), None)

    async def kill_mutation(self, table: str, mutation_id: str, **_: Any) -> None:
        self.killed.append(mutation_id)

    async def fold(self, table: str, partition_id: str, *, wait: bool, ch: Any = None) -> None:
        self.folded.append((table, partition_id, wait))


def _fold(mutation_id: str, at: datetime, *, done: bool, fail: str = "") -> dict[str, Any]:
    return {
        "mutation_id": mutation_id,
        "create_time": at,
        "is_done": int(done),
        "latest_fail_reason": fail,
    }


@pytest.mark.asyncio
async def test_with_no_fold_since_the_patch_one_is_submitted_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _Mutations(monkeypatch)
    assert not await store.check_or_submit_fold("loom.memory", "202606", since=NOW)
    assert log.asked == [("loom.memory", "APPLY PATCHES IN PARTITION ID '202606'", NOW)]
    assert log.folded == [("loom.memory", "202606", False)]


@pytest.mark.asyncio
async def test_a_done_fold_since_the_patch_counts_as_folded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = _Mutations(monkeypatch, _fold("m1", NOW, done=True))
    assert await store.check_or_submit_fold("loom.memory", "202606", since=NOW)
    assert log.folded == [] and log.killed == []
    log.folds.append(_fold("m2", NOW + timedelta(seconds=1), done=False))
    assert not await store.check_or_submit_fold("loom.memory", "202606", since=NOW)
    assert log.folded == [] and log.killed == []


@pytest.mark.parametrize(
    "fold_at",
    [
        # APPLY PATCHES skips a patch written after the fold was created.
        timedelta(seconds=-3),
        # Both times count whole seconds, and the writer's clock may run behind the fold's:
        # a fold in the patch's own second, or within the margin, may have skipped it.
        timedelta(0),
        timedelta(seconds=REPLICA_SKEW_S),
    ],
)
@pytest.mark.asyncio
async def test_a_fold_created_before_or_within_the_margin_of_the_oldest_patch_does_not_cover_it(
    monkeypatch: pytest.MonkeyPatch, fold_at: timedelta
) -> None:
    oldest = NOW - timedelta(minutes=12)
    world = _Table(monkeypatch, [Unfolded("loom.memory", "202606", 4, oldest)])
    monkeypatch.setattr(store, "check_or_submit_fold", _REAL_CHECK)
    log = _Mutations(monkeypatch, _fold("m0", oldest + fold_at, done=True))
    out = await worker.fold_pass(None)
    tag = "APPLY PATCHES IN PARTITION ID '202606'"
    assert log.asked == [("loom.memory", tag, oldest + PAST_MARGIN)]
    assert log.folded == [("loom.memory", "202606", False)]
    assert out["folds_waiting"] == 1 and world.folds == []
    # One created past the margin covers it.
    log.folds.append(_fold("m1", oldest + PAST_MARGIN, done=True))
    log.folded = []
    assert (await worker.fold_pass(None))["folds_waiting"] == 0
    assert log.folded == []


@pytest.mark.asyncio
async def test_a_failing_fold_is_killed(monkeypatch: pytest.MonkeyPatch) -> None:
    log = _Mutations(monkeypatch, _fold("m3", NOW, done=False, fail="MEMORY_LIMIT"))
    with pytest.raises(MutationFailed, match="m3 on loom.memory failed: MEMORY_LIMIT"):
        await store.check_or_submit_fold("loom.memory", "202606", since=NOW)
    assert log.killed == ["m3"]
