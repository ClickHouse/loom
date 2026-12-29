"""A restart neither pushes a pass back nor adds one.

A worker whose last pass in this deployment family is known runs its first pass when that
pass's interval ends, plus a phase its name picks within DUE_SPREAD_SECONDS; an unknown
last pass keeps the crc32 stagger (fail-quiet)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from server.observability import metrics_gauges
from server.workers import status_store, supervisor
from server.workers.registry import WorkerSpec
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.clock_fake import ManualClock

DAY = 86400.0
WEEK = 7 * DAY
# Any instant: the supervisor reads it from the test's clock.
NOW = 1_800_000_000.0


def _spec(name: str = "code_backport_gaps", interval: float = DAY) -> WorkerSpec:
    return WorkerSpec(name, interval, AsyncMock())


def _ago(hours: float) -> datetime:
    return datetime.fromtimestamp(NOW - hours * 3600, UTC)


def _phase(spec: WorkerSpec) -> float:
    spread = min(supervisor.first_pass_delay(spec), supervisor.DUE_SPREAD_SECONDS)
    return supervisor._name_phase(spec, spread)


async def _begin(
    monkeypatch: pytest.MonkeyPatch,
    spec: WorkerSpec,
    finished: datetime | None,
    *,
    due: bool = False,
) -> tuple[float, str]:
    """`_begin_loop` at NOW, the worker's last pass finished at `finished`."""
    monkeypatch.setattr(supervisor.time, "time", ManualClock(t=NOW).time)
    read = AsyncMock(return_value=status_store.LastPasses(finished, None))
    monkeypatch.setattr(status_store, "last_passes", read)
    monkeypatch.setattr(status_store, "resume_cursor", AsyncMock(return_value=""))
    monkeypatch.setattr(supervisor, "first_pass_is_due", AsyncMock(return_value=due))
    monkeypatch.setattr(metrics_gauges, "_worker_success", {})
    delay, state = await supervisor._begin_loop(spec)
    return delay, state.trigger


def test_label_family_spans_the_colours_and_nothing_else() -> None:
    assert status_store.label_family("deploy:workers:green") == "deploy:workers:"
    assert status_store.label_family("deploy:workers:blue") == "deploy:workers:"
    assert status_store.label_family("iso:bench-7") == "iso:bench-7"
    assert status_store.label_family("") == ""


@pytest.mark.parametrize(
    ("spec", "hours_ago", "left", "trigger"),
    [
        # A daily pass 22.6 h old at boot runs 1.4 h later, not after its 15 h stagger.
        (_spec(), 22.6, 1.4 * 3600, "interval"),
        # A weekly pass a day old waits its six days, not its 4-day stagger.
        (_spec("code_summary", WEEK), 24.0, 6 * DAY, "interval"),
        (_spec(), 50.0, 0.0, "overdue"),
        # A last pass a skewed clock wrote an hour ahead waits one interval, no more.
        (_spec(), -1.0, DAY, "interval"),
    ],
    ids=["due-before-the-stagger", "due-after-the-stagger", "overdue", "clock-ahead"],
)
@pytest.mark.asyncio
async def test_a_known_last_pass_sets_the_first_pass_at_its_due_time(
    monkeypatch: pytest.MonkeyPatch, spec: WorkerSpec, hours_ago: float, left: float, trigger: str
) -> None:
    """Fails when a worker whose last pass is known waits its crc32 stagger instead of the
    time left in its interval, starts every due worker in one tick, or names a trigger the
    worker_status row does not keep."""
    stagger = supervisor.first_pass_delay(spec)
    assert stagger > supervisor.DUE_SPREAD_SECONDS and _phase(spec) > 0
    delay, got = await _begin(monkeypatch, spec, _ago(hours_ago))
    assert got == trigger and delay == pytest.approx(left + _phase(spec))
    at = datetime.now(UTC)
    row = status_store.build_row(spec.name, status="ok", started=at, finished=at, trigger=got)
    assert row["trigger"] == trigger


@pytest.mark.asyncio
async def test_the_due_time_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=supervisor.__name__)
    await _begin(monkeypatch, _spec(), _ago(22.6))
    due = datetime.fromtimestamp(NOW + 1.4 * 3600, UTC).isoformat(timespec="seconds")
    lines = [r.getMessage() for r in caplog.records if "next due at" in r.getMessage()]
    assert lines and f"next due at {due} (24.0 h interval)" in lines[0]


@pytest.mark.asyncio
async def test_an_unknown_last_pass_keeps_the_stagger(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec()
    assert await _begin(monkeypatch, spec, None) == (supervisor.first_pass_delay(spec), "boot")


@pytest.mark.asyncio
async def test_missing_output_still_runs_in_the_boot_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _begin(monkeypatch, _spec(), _ago(1.0), due=True) == (0.0, "first_pass")


@pytest.mark.asyncio
async def test_a_worker_held_for_an_llm_keeps_its_held_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a held worker reads its last pass or waits for its due time instead of
    looking within one held wait."""
    monkeypatch.setattr(supervisor, "held_for_llm", lambda needs_llm: needs_llm)
    spec = WorkerSpec("code_summary", WEEK, AsyncMock(), needs_llm=True)
    held = supervisor._name_phase(spec, supervisor._llm_recheck_seconds(spec))
    assert await _begin(monkeypatch, spec, _ago(24.0)) == (held, "boot")
    read = status_store.last_passes
    assert isinstance(read, AsyncMock) and read.await_count == 0


@pytest.mark.asyncio
async def test_begin_loop_marks_the_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the loop reads the last passes outside this deployment family or more
    than once, an overdue worker keeps its stagger, or a worker with no success recorded
    does not count its age from the process start."""
    asked: list[tuple[str, str]] = []

    async def last(worker: str, family: str, **_: object) -> status_store.LastPasses:
        asked.append((worker, family))
        return status_store.LastPasses(datetime.now(UTC) - timedelta(days=3), None)

    async def not_due(spec: object) -> bool:
        return False

    async def no_cursor(worker: str, **_: object) -> str:
        return ""

    monkeypatch.setattr(status_store, "last_passes", last)
    monkeypatch.setattr(status_store, "resume_cursor", no_cursor)
    monkeypatch.setattr(supervisor, "first_pass_is_due", not_due)
    monkeypatch.setattr(metrics_gauges, "_worker_success", {})
    monkeypatch.setenv("LOOM_INSTANCE_LABEL", "deploy:workers:green")
    delay, state = await supervisor._begin_loop(_spec())
    assert asked == [("code_backport_gaps", "deploy:workers:")]
    assert state.trigger == "overdue" and delay < supervisor.DUE_SPREAD_SECONDS
    started, _ = metrics_gauges._worker_success["code_backport_gaps"]
    assert started == metrics_gauges._PROCESS_STARTED
    # ...and the row keeps it: a trigger outside the store's vocabulary is written as ''.
    now = datetime.now(UTC)
    row = status_store.build_row("w", status="ok", started=now, finished=now, trigger=state.trigger)
    assert row["trigger"] == "overdue"


# (worker, label, status, finished at)
_PASSES = [
    ("w", "deploy:workers:green", "ok", "2026-03-02 08:00:00"),
    ("w", "deploy:workers:green", "timeout", "2026-03-02 09:00:00"),
    ("w", "deploy:workers:blue", "cancelled", "2026-03-02 10:00:00"),  # a stop cut it
    ("w", "iso:bench-7", "ok", "2026-03-02 11:00:00"),  # another deployment's row
    ("cut", "deploy:workers:green", "cancelled", "2026-03-02 10:00:00"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_pass_a_stop_cut_is_not_the_last_pass() -> None:
    """Fails when a cancelled pass counts as the last one, which would hold the next pass a
    whole interval after a deploy cut it, or when a timed-out pass does not count, or a pass
    of another deployment does."""
    rows = ", ".join(f"('{w}', '{label}', '{s}', '{at}')" for w, label, s, at in _PASSES)
    setup = [
        ddl("worker_status"),
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, status, "
        "pass_started, pass_finished, version) SELECT generateUUIDv4(), w, l, s, t, t, 1 "
        f"FROM values('w String, l String, s String, t DateTime64(3)', {rows})",
    ]

    def last(worker: str) -> dict[str, str]:
        params = {"worker": worker, "family": "deploy:workers:"}
        (row,) = run(setup, status_store.LAST_PASSES_SQL, params)
        return row

    assert last("w") == {
        "finished": "2026-03-02 09:00:00.000",
        "succeeded": "2026-03-02 08:00:00.000",
    }
    assert last("cut") == {
        "finished": "1970-01-01 00:00:00.000",
        "succeeded": "1970-01-01 00:00:00.000",
    }


@pytest.mark.asyncio
async def test_the_store_read_is_fail_quiet() -> None:
    class _Broken:
        async def query_one(self, *_: object, **__: object) -> None:
            raise RuntimeError("no clickhouse")

    assert await status_store.last_passes("w", "deploy:workers:", ch=_Broken()) == (None, None)
