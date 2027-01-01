"""A restart does not move a worker's next pass.

A worker whose last pass in this deployment family (on this pod, for a workers pod's sharded
worker) is known runs its first pass when the wait that pass chose ends (its row's
`next_wait_s`, bounded by the current settings), plus a phase its name picks within
DUE_SPREAD_SECONDS; an unknown last pass keeps the crc32 stagger (fail-quiet)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from server.observability import metrics_gauges
from server.workers import leader, status_store, supervisor
from server.workers.registry import WorkerSpec
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.clock_fake import ManualClock

DAY = 86400.0
FAMILY_FINISHED = datetime(2026, 3, 1, 9)
WEEK = 7 * DAY
# Any instant: the supervisor reads it from the test's clock.
NOW = 1_800_000_000.0


def _spec(name: str = "code_backport_gaps", interval: float = DAY) -> WorkerSpec:
    return WorkerSpec(name, interval, AsyncMock())


def _ago(hours: float) -> datetime:
    return datetime.fromtimestamp(NOW - hours * 3600, UTC)


def _phase(spec: WorkerSpec) -> float:
    spread = min(supervisor.boot_stagger(spec), supervisor.DUE_SPREAD_SECONDS)
    return supervisor._name_phase(spec, spread)


async def _begin(
    monkeypatch: pytest.MonkeyPatch,
    spec: WorkerSpec,
    finished: datetime | None,
    *,
    due: bool = False,
    cut: bool = False,
    wait: float | None = None,
    interval: float | None = None,
) -> tuple[float, str]:
    """`_begin_loop` at NOW, the worker's last pass finished at `finished`, cut by a stop
    when `cut`, having run with `interval` and chosen `wait` (each the spec's interval by
    default)."""
    monkeypatch.setattr(supervisor.time, "time", ManualClock(t=NOW).time)
    ran = spec.interval_seconds if interval is None else interval
    chosen = ran if wait is None else wait
    last = status_store.LastPasses(finished, None, cut=cut, wait=chosen, interval=ran)
    read = AsyncMock(return_value=last)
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
    ("spec", "hours_ago", "left", "trigger", "left_vs_stagger"),
    [
        # A daily pass 22.6 h old at boot runs 1.4 h later, not after its 15 h stagger.
        (_spec(), 22.6, 1.4 * 3600, "interval", "<"),
        # A weekly pass a day old waits its six days, not its 4-day stagger.
        (_spec("code_summary", WEEK), 24.0, 6 * DAY, "interval", ">"),
        (_spec(), 50.0, 0.0, "overdue", None),
        # A last pass a skewed clock wrote an hour ahead waits one interval, no more.
        (_spec(), -1.0, DAY, "interval", None),
    ],
    ids=["due-before-the-stagger", "due-after-the-stagger", "overdue", "clock-ahead"],
)
@pytest.mark.asyncio
async def test_a_known_last_pass_sets_the_first_pass_at_its_due_time(
    monkeypatch: pytest.MonkeyPatch,
    spec: WorkerSpec,
    hours_ago: float,
    left: float,
    trigger: str,
    left_vs_stagger: str | None,
) -> None:
    """Fails when a worker whose last pass is known waits its crc32 stagger instead of the
    time left in its interval, starts every due worker in one tick, or names a trigger the
    worker_status row does not keep."""
    stagger = supervisor.boot_stagger(spec)
    assert stagger > supervisor.DUE_SPREAD_SECONDS and _phase(spec) > 0
    # Each side of the bug: the old wait was the stagger, longer or shorter than `left`.
    if left_vs_stagger == "<":
        assert left < stagger
    elif left_vs_stagger == ">":
        assert left > stagger
    delay, got = await _begin(monkeypatch, spec, _ago(hours_ago))
    assert got == trigger and delay == pytest.approx(left + _phase(spec))
    at = datetime.now(UTC)
    row = status_store.build_row(spec.name, status="ok", started=at, finished=at, trigger=got)
    assert row["trigger"] == trigger


@pytest.mark.parametrize(
    ("hours_ago", "cut", "wait", "due_in", "note"),
    [
        (22.6, False, DAY, 1.4 * 3600, ""),
        (50.0, False, DAY, -26 * 3600, ""),
        (-1.0, False, DAY, DAY, ""),
        (2.0, False, 600.0, -2 * 3600 + 600, ""),
        (2.0, True, 0.0, -2 * 3600, ", cut by a stop"),
        (2.0, True, DAY, DAY - 2 * 3600, ", cut by a stop"),
    ],
    ids=["not-due", "overdue", "clock-ahead", "chosen-wait", "cut", "cut-rerun"],
)
@pytest.mark.asyncio
async def test_the_due_time_is_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    hours_ago: float,
    cut: bool,
    wait: float,
    due_in: float,
    note: str,
) -> None:
    """Fails when the line names another time or wait than the ones the delay counts, such
    as the skewed finish plus the wait when the delay counts from now, or hides that a stop
    cut the last pass, a rerun included."""
    caplog.set_level(logging.INFO, logger=supervisor.__name__)
    await _begin(monkeypatch, _spec(), _ago(hours_ago), cut=cut, wait=wait)
    due = datetime.fromtimestamp(NOW + due_in, UTC).isoformat(timespec="seconds")
    lines = [r.getMessage() for r in caplog.records if "next due at" in r.getMessage()]
    assert lines and f"ago{note}, next due at {due} ({wait:.0f}s wait)" in lines[0]


@pytest.mark.asyncio
async def test_an_unknown_last_pass_keeps_the_stagger(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec()
    assert await _begin(monkeypatch, spec, None) == (supervisor.boot_stagger(spec), "boot")


@pytest.mark.parametrize("hours_ago", [0.1, 24.0], ids=["recent", "a-day-old"])
@pytest.mark.asyncio
async def test_a_pass_a_stop_cut_is_due_at_once(
    monkeypatch: pytest.MonkeyPatch, hours_ago: float
) -> None:
    """Fails when the pass after one a deploy cut, whose row chose no wait, waits an
    interval or the crc32 stagger instead of running at once, or its row does not say
    `rerun`."""
    spec = _spec()
    delay, trigger = await _begin(monkeypatch, spec, _ago(hours_ago), cut=True, wait=0.0)
    assert (delay, trigger) == (_phase(spec), "rerun")
    at = datetime.now(UTC)
    row = status_store.build_row(spec.name, status="ok", started=at, finished=at, trigger=trigger)
    assert row["trigger"] == "rerun"


@pytest.mark.parametrize(
    ("hours_ago", "left", "trigger"),
    [(0.1, DAY - 0.1 * 3600, "interval"), (30.0, 0.0, "overdue")],
    ids=["recent", "older-than-the-interval"],
)
@pytest.mark.asyncio
async def test_a_rerun_a_stop_cut_again_waits_its_interval(
    monkeypatch: pytest.MonkeyPatch, hours_ago: float, left: float, trigger: str
) -> None:
    """A cut rerun whose row carries its interval as its wait (a lapse cut it, and a hold of
    the event loop may have caused the lapse) waits it. Fails when it reruns at once: a hold
    that lapses the lease would then stop every worker again within minutes."""
    spec = _spec()
    got = await _begin(monkeypatch, spec, _ago(hours_ago), cut=True, wait=DAY)
    assert got[1] == trigger and got[0] == pytest.approx(left + _phase(spec))


@pytest.mark.parametrize(
    ("spec", "wait", "seconds_ago", "trigger"),
    [
        # A daily worker catching up a backlog chose its behind wait.
        (_spec(), 600.0, 100.0, "interval"),
        # A pass with a failed leg retries an hour later.
        (_spec(), 3600.0, 100.0, "interval"),
        # A failed pass backs off.
        (_spec(), 8.0, 2.0, "interval"),
        # An idle pass of a minute worker waits its hour, longer than its interval.
        (
            WorkerSpec("graph_relink", 60.0, AsyncMock(), idle_interval_seconds=3600.0),
            3600.0,
            100.0,
            "interval",
        ),
        (_spec(), 600.0, 700.0, "overdue"),
    ],
    ids=["behind", "failed-leg", "backoff", "idle-longer-than-the-interval", "past"],
)
@pytest.mark.asyncio
async def test_the_first_pass_waits_the_wait_the_last_pass_chose(
    monkeypatch: pytest.MonkeyPatch, spec: WorkerSpec, wait: float, seconds_ago: float, trigger: str
) -> None:
    """Fails when a restart counts the plain interval instead of the wait the last pass
    chose: a worker catching up a backlog would wait up to a day, and an idle minute worker
    would run an hour early."""
    finished = datetime.fromtimestamp(NOW - seconds_ago, UTC)
    delay, got = await _begin(monkeypatch, spec, finished, wait=wait)
    left = max(0.0, wait - seconds_ago)
    assert got == trigger and delay == pytest.approx(left + _phase(spec))


@pytest.mark.parametrize(
    ("spec", "interval", "wait", "seconds_ago", "left", "trigger"),
    [
        # The interval was lowered from a day to an hour; the last pass finished 2 h ago.
        (_spec(interval=3600.0), DAY, DAY, 7200.0, 0.0, "overdue"),
        (_spec(interval=3600.0), DAY, DAY, 1800.0, 1800.0, "interval"),
        # The interval of a worker whose idle wait is longer was lowered from 900 to 300.
        (
            WorkerSpec("knowledge_source_sync", 300.0, AsyncMock(), idle_interval_seconds=1800.0),
            900.0,
            900.0,
            60.0,
            240.0,
            "interval",
        ),
        # A behind wait chosen under a longer interval counts at most the current one.
        (_spec(interval=3600.0), DAY, 7200.0, 600.0, 3000.0, "interval"),
        # The idle interval was lowered from an hour to ten minutes.
        (
            WorkerSpec("graph_relink", 60.0, AsyncMock(), idle_interval_seconds=600.0),
            60.0,
            3600.0,
            100.0,
            500.0,
            "interval",
        ),
        # A behind wait longer than the interval is one the current settings still give.
        (
            WorkerSpec("w", 60.0, AsyncMock(), behind_interval_seconds=600.0),
            60.0,
            600.0,
            100.0,
            500.0,
            "interval",
        ),
        # A behind wait lowered from 600 to 60 under a day's interval: the row keeps no kind
        # of wait, and the 600 s the last pass chose is within the interval, so the first
        # pass keeps it and the lowered wait applies from the pass after it.
        (
            WorkerSpec("content_recount", DAY, AsyncMock(), behind_interval_seconds=60.0),
            DAY,
            600.0,
            100.0,
            500.0,
            "interval",
        ),
        # A behind wait lowered from 600 to 300 that is still longer than the interval
        # bounds a wait longer than the interval on a worker with no idle interval.
        (
            WorkerSpec("w", 60.0, AsyncMock(), behind_interval_seconds=300.0),
            60.0,
            600.0,
            100.0,
            200.0,
            "interval",
        ),
        # A behind wait lowered from 600 to 30, below the interval, leaves the interval as
        # the bound, so the pass waits the rest of the interval.
        (
            WorkerSpec("w", 60.0, AsyncMock(), behind_interval_seconds=30.0),
            60.0,
            600.0,
            40.0,
            20.0,
            "interval",
        ),
        # An idle wait under an idle interval shorter than the interval is within the
        # interval, so the interval bounds it, not the idle interval lowered from 30 to 10.
        (
            WorkerSpec("w", 60.0, AsyncMock(), idle_interval_seconds=10.0),
            60.0,
            30.0,
            5.0,
            25.0,
            "interval",
        ),
    ],
    ids=[
        "interval-lowered-overdue",
        "interval-lowered",
        "interval-lowered-under-a-longer-idle",
        "interval-lowered-under-a-behind-wait",
        "idle-lowered",
        "behind-kept",
        "behind-lowered",
        "behind-lowered-longer-than-the-interval",
        "behind-lowered-below-the-interval",
        "idle-below-the-interval-lowered",
    ],
)
@pytest.mark.asyncio
async def test_a_setting_lowered_before_the_restart_bounds_the_wait(
    monkeypatch: pytest.MonkeyPatch,
    spec: WorkerSpec,
    interval: float,
    wait: float,
    seconds_ago: float,
    left: float,
    trigger: str,
) -> None:
    """The last pass ran with `interval`. Fails when the first pass waits past the bound the
    current settings give, or less than the wait its last pass chose within that bound: an
    interval lowered from a day to an hour would hold the first pass up to a day after the
    restart."""
    finished = datetime.fromtimestamp(NOW - seconds_ago, UTC)
    delay, got = await _begin(monkeypatch, spec, finished, wait=wait, interval=interval)
    assert got == trigger and delay == pytest.approx(left + _phase(spec))


@pytest.mark.asyncio
async def test_a_worker_whose_name_hashes_to_no_stagger_still_waits_for_its_due_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec("code_pr_history", 900.0)
    assert supervisor.boot_stagger(spec) == 0  # its name hashes to 0 mod 900
    assert await _begin(monkeypatch, spec, _ago(0.1)) == (pytest.approx(540.0), "interval")


@pytest.mark.asyncio
async def test_a_sub_two_second_loop_starts_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _begin(monkeypatch, _spec("hot", 1.0), _ago(0.0001)) == (0.0, "boot")


@pytest.mark.parametrize(
    ("workers_pod", "left"),
    [(True, 1.4 * 3600), (False, DAY - 3600)],
    ids=["workers-pod", "leader"],
)
@pytest.mark.asyncio
async def test_a_sharded_worker_on_a_workers_pod_is_due_from_this_pods_pass(
    monkeypatch: pytest.MonkeyPatch, workers_pod: bool, left: float
) -> None:
    """This pod last ran the worker 22.6 h ago, another pod an hour ago. Fails when a
    workers pod's sharded worker, which runs only this pod's entries, waits from the other
    pod's pass, or when a worker the leader runs reads one host's passes."""

    class _CH:
        async def query_one(self, sql: str, params: dict[str, str]) -> dict[str, datetime]:
            host = {"loom-workers-1:": _ago(22.6), "": _ago(1.0)}[params["host"]]
            return {
                "host_finished": host,
                "host_wait": DAY,
                "host_interval": DAY,
                "finished": _ago(1.0),
                "last_wait": DAY,
                "last_interval": DAY,
                "succeeded": _ago(1.0),
            }

    monkeypatch.setattr(supervisor.time, "time", ManualClock(t=NOW).time)
    monkeypatch.setattr(leader, "runs_shards", lambda: workers_pod)
    monkeypatch.setattr(status_store, "_client", _CH)
    monkeypatch.setattr(status_store, "_stamps", lambda: {"instance": "loom-workers-1:9"})
    monkeypatch.setattr(status_store, "resume_cursor", AsyncMock(return_value=""))
    monkeypatch.setattr(supervisor, "first_pass_is_due", AsyncMock(return_value=False))
    monkeypatch.setattr(metrics_gauges, "_worker_success", {})
    spec = WorkerSpec("code_backport_gaps", DAY, AsyncMock(), sharded=True)
    delay, state = await supervisor._begin_loop(spec)
    assert state.trigger == "interval" and delay == pytest.approx(left + _phase(spec))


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


GREEN, BLUE = "deploy:workers:green", "deploy:workers:blue"
POD0, POD1 = "loom-workers-0:7", "loom-workers-1:9"
# (worker, label, process, status, trigger, finished at), each written before the wait was
# recorded, with an interval of an hour
_PASSES = [
    ("w", GREEN, POD0, "ok", "boot", "2026-03-02 08:00:00"),
    ("w", GREEN, POD0, "timeout", "interval", "2026-03-02 09:00:00"),
    ("w", BLUE, POD1, "cancelled", "rerun", "2026-03-02 10:00:00"),
    ("w", BLUE, POD1, "ok", "boot", "2026-03-02 07:00:00"),
    ("w", "iso:bench-7", "loom-workers-1:3", "ok", "interval", "2026-03-02 11:00:00"),
    ("cut", GREEN, POD0, "cancelled", "interval", "2026-03-02 10:00:00"),
    # Each other status ends a pass; only `ok` and `idle` succeed.
    ("failed", GREEN, POD0, "failed", "interval", "2026-03-02 06:00:00"),
    ("partial", GREEN, POD0, "partial", "interval", "2026-03-02 06:00:00"),
    ("idle", GREEN, POD0, "idle", "interval", "2026-03-02 06:00:00"),
    # An operator's run after a cut pass: it counts as a success, never as the newest pass.
    ("operator", GREEN, POD0, "cancelled", "interval", "2026-03-02 10:00:00"),
    ("operator", GREEN, POD0, "ok", "manual", "2026-03-02 11:00:00"),
]
_ZERO = "1970-01-01 00:00:00.000"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_last_pass_read_answers_the_newest_pass_and_how_it_ended() -> None:
    """Fails when the read misses a pass a stop cut, which is due again at once, takes a
    pass of another deployment, takes another host's pass for one host, takes the wait or
    the interval of another pass than the newest, takes an operator's run or a cut pass's
    late row for the newest pass or that late row's cursor for the newest cursor, or counts
    a pass that did not end ok or idle as a success; or when a row written before the wait
    was recorded reads another wait than the interval, or 0 for a pass a stop cut that was
    no rerun."""
    rows = ", ".join(
        f"('{w}', '{label}', '{process}', '{s}', '{g}', '{at}')"
        for w, label, process, s, g, at in _PASSES
    )
    setup = [
        ddl("worker_status"),
        # The rows are past the table's 30-day TTL: no merge may drop them before the read.
        "SYSTEM STOP TTL MERGES loom.worker_status",
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, process, status, "
        "trigger, interval_s, pass_started, pass_finished, version) "
        "SELECT generateUUIDv4(), w, l, p, s, g, 3600, t, t, 1 "
        f"FROM values('w String, l String, p String, s String, g String, t DateTime64(3)', {rows})",
        # A stop slower than its drain writes the cut pass's row, stamped when it lands,
        # after the next process on the same pod finished a pass; its version, the finish
        # stamp as `build_row` sets it, is the larger.
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, process, status, "
        "trigger, interval_s, pass_started, pass_finished, resume_cursor, version) "
        "SELECT generateUUIDv4(), 'late', l, p, s, 'interval', 3600, b, f, c, "
        "toUnixTimestamp64Nano(f) "
        "FROM values('l String, p String, s String, b DateTime64(3), f DateTime64(3), c String', "
        f"('{GREEN}', '{POD0}', 'cancelled', '2026-03-02 08:50:00', '2026-03-02 09:40:00', 'k=1'), "
        f"('{GREEN}', 'loom-workers-0:8', 'ok', '2026-03-02 09:00:00', '2026-03-02 09:30:00', 'k=2'))",
        # Rows that record the wait their pass chose and the interval it ran with: the
        # newest one's are read.
        "INSERT INTO loom.worker_status (pass_id, worker, instance_label, process, status, "
        "trigger, interval_s, next_wait_s, pass_started, pass_finished, version) "
        "SELECT generateUUIDv4(), 'chosen', l, p, s, 'interval', i, n, t, t, 1 "
        "FROM values('l String, p String, s String, i Float32, n Float32, t DateTime64(3)', "
        f"('{GREEN}', '{POD0}', 'ok', 1800, 600, '2026-03-02 09:00:00'), "
        f"('{GREEN}', '{POD1}', 'cancelled', 900, 0, '2026-03-02 08:00:00'), "
        f"('{GREEN}', '{POD1}', 'idle', 3600, 7200, '2026-03-02 07:00:00'))",
    ]

    def read(worker: str, host: str = "") -> dict[str, object]:
        params = {"worker": worker, "family": "deploy:workers:", "host": host}
        (row,) = run(setup, status_store.LAST_PASSES_SQL, params)
        return row

    def last(worker: str, host: str = "") -> tuple[object, ...]:
        row = read(worker, host)
        host_columns = ("host_finished", "host_status", "host_wait")
        family_columns = ("finished", "last_status", "last_wait", "succeeded")
        return tuple(row[c] for c in host_columns + family_columns)

    def intervals(worker: str, host: str = "") -> tuple[object, object]:
        row = read(worker, host)
        return row["host_interval"], row["last_interval"]

    ten, nine, eight = (f"2026-03-02 {h}:00:00.000" for h in ("10", "09", "08"))
    hour = 3600
    # The cut rerun keeps its interval.
    family = (ten, "cancelled", hour, eight)
    assert last("w") == (ten, "cancelled", hour, *family)
    assert last("w", "loom-workers-0:") == (nine, "timeout", hour, *family)
    assert last("w", "loom-workers-1:") == (ten, "cancelled", hour, *family)
    # A host with no pass of its own, such as a container renamed at each deploy.
    assert last("w", "a1b2c3d4e5f6:") == (_ZERO, "", 0, *family)
    # A cut pass that was no rerun is due at once.
    assert last("cut") == (ten, "cancelled", 0, ten, "cancelled", 0, _ZERO)
    eleven = "2026-03-02 11:00:00.000"
    newest = (ten, "cancelled", 0)
    assert last("operator") == (*newest, *newest, eleven)
    assert last("operator", "loom-workers-0:") == (*newest, *newest, eleven)
    half_past = "2026-03-02 09:30:00.000"
    newest = (half_past, "ok", hour)
    assert last("late") == (*newest, *newest, half_past)
    # Here the newest-started pass with a cursor is the one the due time counts from: the
    # cut pass's late row loses on both reads.
    (family_row,) = run(setup, status_store.RESUME_CURSOR_SQL, {"worker": "late"})
    host_params = {"worker": "late", "host": "loom-workers-0:"}
    (host_row,) = run(setup, status_store.HOST_RESUME_CURSOR_SQL, host_params)
    assert (family_row["cursor"], host_row["cursor"]) == ("k=2", "k=2")
    six = "2026-03-02 06:00:00.000"
    assert [last(w) for w in ("failed", "partial", "idle")] == [
        (six, "failed", hour, six, "failed", hour, _ZERO),
        (six, "partial", hour, six, "partial", hour, _ZERO),
        (six, "idle", hour, six, "idle", hour, six),
    ]
    assert last("chosen") == (nine, "ok", 600, nine, "ok", 600, nine)
    assert last("chosen", "loom-workers-1:") == (eight, "cancelled", 0, nine, "ok", 600, nine)
    assert intervals("chosen") == (1800, 1800)
    assert intervals("chosen", "loom-workers-1:") == (900, 1800)
    assert intervals("chosen", "a1b2c3d4e5f6:") == (0, 1800)


@pytest.mark.parametrize(
    ("host_finished", "host_status", "host_wait", "finished", "cut", "wait", "interval"),
    [
        (datetime(2026, 3, 1, 7), "ok", 600.0, datetime(2026, 3, 1, 7), False, 600.0, 900.0),
        (datetime(2026, 3, 1, 7), "cancelled", 0.0, datetime(2026, 3, 1, 7), True, 0.0, 900.0),
        (datetime(1970, 1, 1), "", 0.0, FAMILY_FINISHED, True, 3600.0, 3600.0),
    ],
    ids=["this-host", "this-host-cut", "family"],
)
@pytest.mark.asyncio
async def test_a_host_with_no_pass_of_its_own_takes_the_familys(
    host_finished: datetime,
    host_status: str,
    host_wait: float,
    finished: datetime,
    cut: bool,
    wait: float,
    interval: float,
) -> None:
    """Fails when a sharded worker on a host with no pass recorded, such as a container
    whose host name changes at each deploy, reads no last pass and so waits its crc32
    stagger, when a host with its own pass takes the family's instead, or when the cut
    mark, the wait or the interval comes from another pass than the one the time does."""

    class _CH:
        async def query_one(self, *_: object) -> dict[str, object]:
            family = FAMILY_FINISHED
            return {
                "host_finished": host_finished,
                "host_status": host_status,
                "host_wait": host_wait,
                "host_interval": 900.0 if host_status else 0.0,
                "finished": family,
                "last_status": "cancelled",
                "last_wait": 3600.0,
                "last_interval": 3600.0,
                "succeeded": family,
            }

    got = await status_store.last_passes("w", "deploy:workers:", this_host=True, ch=_CH())
    family = FAMILY_FINISHED.replace(tzinfo=UTC)
    assert got == (finished.replace(tzinfo=UTC), family, cut, wait, interval)


@pytest.mark.asyncio
async def test_the_store_read_is_fail_quiet() -> None:
    class _Broken:
        async def query_one(self, *_: object, **__: object) -> None:
            raise RuntimeError("no clickhouse")

    got = await status_store.last_passes("w", "deploy:workers:", ch=_Broken())
    assert got == (None, None, False, 0.0, 0.0)
