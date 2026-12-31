"""A supervised worker's success age and its objective
(`loom.worker.success_age_seconds`, `loom.worker.success_objective_seconds`): the objective
is the stall bound `/v1/admin/workers.status` judges, the age starts at the last pass that
ended ok or idle (or the process start), moves only on a clean pass, is computed at scrape,
and is cleared when the process stops running the worker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.observability import metrics_gauges
from server.workers import pass_context, status_store, supervisor
from server.workers.registry import WorkerSpec, enabled_workers

NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics_gauges, "_worker_success", {})


def _gauges() -> dict[str, Any]:
    """The worker and source gauges' callbacks, by instrument name."""

    class Meter:
        def __init__(self) -> None:
            self.gauges: dict[str, Any] = {}

        def create_observable_gauge(self, *, name: str, callbacks: Any, **_: Any) -> None:
            self.gauges[name] = callbacks[0]

        def create_counter(self, **_: Any) -> Any:
            return AsyncMock()

        def create_histogram(self, **_: Any) -> Any:
            return AsyncMock()

    meter = Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, code_probe=dict)
    return meter.gauges


def _read(name: str) -> dict[str, float]:
    return {o.attributes["worker"]: o.value for o in _gauges()[name](None)}


def test_the_objective_is_the_stall_bound_workers_status_judges() -> None:
    """Fails when the objective drifts from the bound past which a worker reads
    `stalled`, for any of six registered workers."""
    specs = enabled_workers()[:6]
    assert len(specs) == 6
    for spec in specs:
        interval, idle = spec.interval_seconds, spec.idle_interval_seconds or 0
        max_pass = spec.deadline_seconds()
        cadence = max(interval, idle)
        assert status_store.stall_bound_s(interval, idle, max_pass) == max(
            3 * cadence, cadence + max_pass
        )
        bound = supervisor._success_objective(spec)
        assert bound == status_store.stall_bound_s(interval, idle, max_pass)
        row = {
            "effective": True,
            "interval_seconds": interval,
            "idle_interval_seconds": idle,
            "max_pass_seconds": max_pass,
        }
        at_bound = {**row, "last_run_at": (NOW - timedelta(seconds=bound)).isoformat()}
        past = {**row, "last_run_at": (NOW - timedelta(seconds=bound + 1)).isoformat()}
        assert status_store.worker_state(at_bound, NOW) == "healthy"
        assert status_store.worker_state(past, NOW) == "stalled"
    assert status_store.stall_bound_s(0, 0, 900) is None


def _begin_loop(monkeypatch: pytest.MonkeyPatch, spec: WorkerSpec, read: Any) -> None:
    """The supervisor's start of `spec`'s loop, its last passes read through `read`."""
    monkeypatch.setattr(status_store, "last_passes", read)
    monkeypatch.setattr(status_store, "resume_cursor", AsyncMock(return_value=""))
    monkeypatch.setattr(supervisor, "first_pass_is_due", AsyncMock(return_value=False))
    asyncio.run(supervisor._begin_loop(spec))


@pytest.mark.parametrize("recorded", [NOW, None], ids=["recorded", "none"])
def test_the_age_starts_at_the_last_success_or_the_process_start(
    monkeypatch: pytest.MonkeyPatch, recorded: datetime | None
) -> None:
    """Fails when the seed ignores the recorded success, or a worker with none recorded
    exports no age and so never crosses its objective."""
    asked: list[tuple[str, str]] = []

    async def last(worker: str, family: str, **_: Any) -> status_store.LastPasses:
        asked.append((worker, family))
        return status_store.LastPasses(NOW, recorded)

    spec = WorkerSpec("audit_verifier", 300, AsyncMock())
    _begin_loop(monkeypatch, spec, last)
    assert [worker for worker, _ in asked] == ["audit_verifier"]
    at, objective = metrics_gauges._worker_success["audit_verifier"]
    assert at == (recorded.timestamp() if recorded else metrics_gauges._PROCESS_STARTED)
    assert objective == supervisor._success_objective(spec)


def _after_pass(spec: WorkerSpec, *, failed_legs: int) -> None:
    ctx = pass_context.PassContext(spec.name)
    ctx.count = failed_legs
    streaks = supervisor._FailureStreaks()
    supervisor._after_pass(spec, None, ctx, supervisor.LoopState(), started=0.0, failures=streaks)


def test_only_a_pass_with_no_failed_leg_moves_the_age(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a partial pass counts as a success, or a clean one does not."""
    monkeypatch.setattr(supervisor, "_finish_pass", lambda *a, **k: None)
    spec = WorkerSpec("audit_verifier", 300, AsyncMock())
    metrics_gauges.set_worker_success(spec.name, 1000.0, 900.0)
    _after_pass(spec, failed_legs=1)
    assert metrics_gauges._worker_success[spec.name][0] == 1000.0
    _after_pass(spec, failed_legs=0)
    assert metrics_gauges._worker_success[spec.name][0] > 1000.0


def test_a_worker_held_for_an_llm_exports_no_age_and_starts_one_when_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker held under LOOM_LLM_PROVIDER=none runs no pass, and `workers.status`
    reads it off. Fails when it exports an age at boot or reads its last passes there,
    keeps one once `none` holds it or after a pass that ends held, or when its first look
    once released starts no age, or moves one it exports; or when a worker that needs no
    LLM starts an age at a look."""
    held = [True]
    monkeypatch.setattr(supervisor, "held_for_llm", lambda needs_llm: needs_llm and held[0])
    monkeypatch.setattr(supervisor, "_lease_fresh", lambda spec: True)
    monkeypatch.setattr(supervisor, "_finish_pass", lambda *a, **k: None)
    spec = WorkerSpec("structured_profile", 300, AsyncMock(), needs_llm=True)
    read = AsyncMock(return_value=status_store.LastPasses(NOW, NOW))
    _begin_loop(monkeypatch, spec, read)
    read.assert_not_awaited()
    assert metrics_gauges._worker_success == {}
    plain = WorkerSpec("audit_verifier", 300, AsyncMock())
    assert supervisor._hold_back(plain) is None
    assert metrics_gauges._worker_success == {}
    metrics_gauges.set_worker_success(spec.name, 1000.0, 900.0)  # exported before `none`
    assert supervisor._hold_back(spec) == supervisor._llm_recheck_seconds(spec)
    assert metrics_gauges._worker_success == {}
    _after_pass(spec, failed_legs=0)  # admitted before `none` took effect, ended after
    assert metrics_gauges._worker_success == {}
    held[0] = False
    monkeypatch.setattr(supervisor.time, "time", lambda: 7000.0)
    assert supervisor._hold_back(spec) is None
    objective = supervisor._success_objective(spec)
    assert metrics_gauges._worker_success == {spec.name: (7000.0, objective)}
    monkeypatch.setattr(supervisor.time, "time", lambda: 9000.0)
    assert supervisor._hold_back(spec) is None
    assert metrics_gauges._worker_success == {spec.name: (7000.0, objective)}


def test_none_applied_at_runtime_stops_a_held_workers_age_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the apply leaves a held worker's age exported until its next look, an
    interval away for a worker in a long wait, or stops an unheld worker's."""
    monkeypatch.setattr(supervisor, "held_for_llm", lambda needs_llm: needs_llm)
    monkeypatch.setattr(metrics_gauges, "_worker_failure_streaks", {})
    workers = supervisor.WorkerSupervisor()
    workers._workers = [
        WorkerSpec("code_summary", 604800, AsyncMock(), needs_llm=True),
        WorkerSpec("audit_verifier", 300, AsyncMock()),
    ]
    for spec in workers._workers:
        metrics_gauges.set_worker_success(spec.name, 1000.0, 900.0)
    workers.publish_llm_holds()
    assert metrics_gauges._worker_success == {"audit_verifier": (1000.0, 900.0)}


def test_the_age_is_computed_at_scrape_and_cleared_on_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the age freezes at its publish, or a worker this process stopped
    still exports one."""
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: 5000.0)
    metrics_gauges.set_worker_success("audit_verifier", 1000.0, 900.0)
    assert _read("loom.worker.success_age_seconds") == {"audit_verifier": 4000.0}
    assert _read("loom.worker.success_objective_seconds") == {"audit_verifier": 900.0}
    metrics_gauges.clear_worker_success("audit_verifier")
    assert _read("loom.worker.success_age_seconds") == {}
    assert _read("loom.worker.success_objective_seconds") == {}


def test_a_worker_without_a_cadence_exports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a worker with no interval gets an objective it could never meet, or
    reads its last passes for one."""
    read = AsyncMock(return_value=status_store.LastPasses(None, None))
    spec = WorkerSpec("on_demand", 0, AsyncMock(), max_pass_seconds=60)
    _begin_loop(monkeypatch, spec, read)
    supervisor._publish_success(spec, 1000.0)
    assert metrics_gauges._worker_success == {} and read.await_count == 0


class _CH:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> Any:
        self.calls.append((sql, params))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_last_passes_are_one_read_by_the_status_key_prefix() -> None:
    """Fails when the read leaves the (worker, instance label) key, takes two statements,
    counts a failed or partial pass as a success, or raises when the store cannot answer."""
    finished, succeeded = datetime(2026, 3, 2, 11, 0), datetime(2026, 3, 2, 10, 0)
    row = {"finished": finished, "last_wait": 300.0, "last_interval": 3600.0}
    ch = _CH({**row, "succeeded": succeeded})
    got = asyncio.run(status_store.last_passes("audit_verifier", "loom-", ch=ch))
    want = (finished.replace(tzinfo=UTC), succeeded.replace(tzinfo=UTC), False, 300.0, 3600.0)
    assert got == want
    ((sql, params),) = ch.calls
    assert params == {"worker": "audit_verifier", "family": "loom-", "host": ""}
    assert "worker = {worker:String} AND startsWith(instance_label, {family:String})" in sql
    assert "maxIf(pass_finished, status IN ('ok', 'idle')) AS succeeded" in sql
    # No success: the zero time maxIf answers over no matching row; and a store that fails.
    zero = _CH({"finished": finished, "succeeded": datetime(1970, 1, 1)})
    assert asyncio.run(status_store.last_passes("w", "f", ch=zero)).succeeded is None
    down = _CH(TimeoutError())
    got = asyncio.run(status_store.last_passes("w", "f", ch=down))
    assert got == (None, None, False, 0.0, 0.0)
