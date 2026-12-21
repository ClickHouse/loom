"""The transcribe stage reports itself without a file's name or text: each run's end is
counted once in loom.knowledge.stt.jobs by state and backend, an answered call's seconds in
loom.knowledge.stt.audio_seconds, and the age of the oldest open job, with whether a
route answers, in loom.knowledge.stt.queue_age_seconds, which LoomTranscriberQueueOld
reads. Work in a mirror records none of them. Over the in-memory stores and the stub
transcriber of `test_media_ingest`."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError
from server.knowledge.app import extractors, ingest_jobs, ingest_run, private_sync
from server.knowledge.domain import media
from server.knowledge.store.ingestions import Lane
from server.knowledge.workers import transcribe
from server.observability import metrics, metrics_gauges
from server.observability.otel import traced
from tests.unit.test_ingest_transcript import Maps, maps  # noqa: F401
from tests.unit.test_knowledge_ingest import World, world  # noqa: F401
from tests.unit.test_media_ingest import (  # noqa: F401
    Transcriber,
    _artifact,
    _held,
    _Hosts,
    _job,
    _queued,
    _transcribe,
    stt,
)

Counted = list[tuple[str, dict[str, Any]]]


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> Counted:
    """What the stage recorded, in order: ("job", attributes) and ("seconds", ...)."""
    seen: Counted = []
    monkeypatch.setattr(metrics, "record_stt_job", lambda **kw: seen.append(("job", kw)))
    monkeypatch.setattr(metrics, "record_stt_seconds", lambda **kw: seen.append(("seconds", kw)))
    return seen


def _ends(seen: Counted) -> list[dict[str, Any]]:
    return [kw for kind, kw in seen if kind == "job"]


# ---- each run's end, counted once ----------------------------------------------------


def test_a_transcribed_run_counts_its_seconds_and_its_end(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
) -> None:
    job_id = _queued(world)
    assert _transcribe(world, job_id) == "pending"
    assert counted == [
        ("seconds", {"seconds": 95.0, "backend": "local"}),
        ("job", {"state": "transcribed", "backend": "local"}),
    ]


def test_a_run_that_waits_counts_waiting(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
) -> None:
    from starlette.responses import Response

    stt.answer = lambda: Response(b"", status_code=429, headers={"Retry-After": "45"})
    job_id = _queued(world)
    assert _transcribe(world, job_id) == "pending"
    assert _job(world, job_id)["error_code"] == "extractor_busy"
    assert counted == [("job", {"state": "waiting", "backend": "local"})]


def test_a_route_that_cannot_be_read_counts_waiting_under_no_backend(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = _queued(world)
    extractors._declared.clear()
    extractors._unreadable.clear()
    monkeypatch.setattr(extractors, "transport", _Hosts({}))
    assert _transcribe(world, job_id) == "pending"
    assert _job(world, job_id)["error_code"] == media.Waits.EXTRACTOR_UNAVAILABLE
    assert counted == [("job", {"state": "waiting", "backend": "none"})]


def test_a_failed_run_counts_failed(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
) -> None:
    from starlette.responses import Response

    blank = [{"speaker": "", "start": 0.0, "end": 1.0, "text": " "}]
    stt.answer = lambda: Response(_artifact(turns=blank))
    job_id = _queued(world)
    assert _transcribe(world, job_id) == "failed"
    assert _ends(counted) == [{"state": "failed", "backend": "local"}]


def test_a_run_tried_again_counts_retried(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
) -> None:
    from server.knowledge.app import media as app_media

    stt.ledger_fails = len(app_media.LEDGER_TRIES)
    job_id = _queued(world)
    assert _transcribe(world, job_id) == "pending"
    assert _job(world, job_id)["error_code"] == "retrying"
    assert _ends(counted) == [{"state": "retried", "backend": "local"}]


def test_an_erased_or_cancelled_run_counts_cut(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    counted: Counted,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ingest_run, "WATCH_S", 0.01)
    erased_id = _queued(world)

    async def erased() -> bool:
        world.jobs = [j for j in world.jobs if j["ingestion_id"] != erased_id]
        return False

    assert _held(world, stt, erased_id, erased) is None
    stt.started = asyncio.Event()  # the next run's loop
    cancelled_id = _queued(world)

    async def cancelled() -> bool:
        world.cancels.append(cancelled_id)
        return False

    assert _held(world, stt, cancelled_id, cancelled) == "cancelled"
    assert stt.cut == 2
    assert counted == [
        ("job", {"state": "cut", "backend": "local"}),
        ("job", {"state": "cut", "backend": "local"}),
    ]


# ---- what the instruments carry --------------------------------------------------------


class _Counter:
    def __init__(self) -> None:
        self.added: list[tuple[float, dict[str, str]]] = []

    def add(self, value: float, attributes: dict[str, str]) -> None:
        self.added.append((value, attributes))


def test_the_counters_carry_the_state_and_the_backend_alone_and_nothing_in_a_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an attribute is added (a file name, a namespace) or a value runs long, or
    when a job in a mirror is counted."""
    jobs, seconds = _Counter(), _Counter()
    monkeypatch.setattr(metrics, "_stt_jobs", jobs)
    monkeypatch.setattr(metrics, "_stt_audio_seconds", seconds)
    metrics.record_stt_job(state="transcribed", backend="openai_compatible")
    metrics.record_stt_seconds(seconds=95.5, backend="local")
    assert jobs.added == [(1, {"state": "transcribed", "backend": "openai_compatible"})]
    assert seconds.added == [(95.5, {"backend": "local"})]
    metrics.record_stt_job(state="x" * 40, backend="y" * 40)
    assert jobs.added[-1][1] == {"state": "x" * 16, "backend": "y" * 24}
    with private_sync.scope():
        metrics.record_stt_job(state="transcribed", backend="local")
        metrics.record_stt_seconds(seconds=95.5, backend="local")
        # The call's span is not opened either.
        with traced("knowledge.transcribe", backend="local", model="m") as span:
            assert span is None
    assert len(jobs.added) == 2 and len(seconds.added) == 1


# ---- the queue's age ---------------------------------------------------------------------


class _Meter:
    def __init__(self) -> None:
        self.gauges: dict[str, tuple[Any, str]] = {}

    def create_observable_gauge(
        self, *, name: str, callbacks: Any, unit: str = "", **_: Any
    ) -> None:
        self.gauges[name] = (callbacks[0], unit)

    def __getattr__(self, _name: str) -> Any:
        return lambda **_kw: None


@pytest.fixture
def age_gauge(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The queue-age gauge's callback as the meter registers it, from no reading."""
    monkeypatch.setattr(metrics_gauges, "_stt_queue_age", [])
    monkeypatch.setattr(transcribe, "_aged_at", None)
    meter = _Meter()
    metrics_gauges._register_worker_gauges(meter)
    callback, unit = meter.gauges["loom.knowledge.stt.queue_age_seconds"]
    # Read by Prometheus as loom_knowledge_stt_queue_age_seconds, the alert's series.
    assert unit == "s"
    return callback


def _read(callback: Any) -> list[tuple[float, dict[str, str]]]:
    return [(o.value, dict(o.attributes)) for o in callback(None)]


def test_the_age_ages_since_its_reading_and_goes_stale_after_ten_minutes(
    age_gauge: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(metrics_gauges.time, "time", lambda: now[0])
    metrics_gauges.set_stt_queue_age(3_700.0, route_up=False)
    assert _read(age_gauge) == [(3_700.0, {"route": "down"})]
    now[0] += 60
    assert _read(age_gauge) == [(3_760.0, {"route": "down"})]
    now[0] += 541
    assert _read(age_gauge) == []
    # An empty queue stays at 0, whatever time passes.
    metrics_gauges.set_stt_queue_age(0.0, route_up=True)
    now[0] += 300
    assert _read(age_gauge) == [(0.0, {"route": "up"})]


def test_a_pass_reads_the_age_with_whether_a_route_answers(
    age_gauge: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unreadable route counts as up, the reading runs at every pass, or a
    store that cannot answer sets a figure."""
    reads: list[Lane] = []
    oldest = naive_utc_now() - timedelta(hours=1)

    async def oldest_open(lane: Lane) -> Any:
        reads.append(lane)
        return oldest

    route: dict[str, Any] = {"audio": extractors.ExtractorUnavailable("down"), "video": None}

    async def media_route(fmt: str, media_type: str = "") -> Any:
        answer = route[fmt]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(ingest_jobs, "oldest_open", oldest_open)
    monkeypatch.setattr(extractors, "media_route", media_route)
    asyncio.run(transcribe._read_queue_age())
    ((age, attributes),) = _read(age_gauge)
    assert attributes == {"route": "down"} and 3_600 <= age < 3_700
    assert reads == [Lane.TRANSCRIBE]
    # Within AGE_EVERY_S, a pass reads nothing.
    route["audio"] = object()
    asyncio.run(transcribe._read_queue_age())
    assert len(reads) == 1 and _read(age_gauge)[0][1] == {"route": "down"}
    transcribe._aged_at = None
    asyncio.run(transcribe._read_queue_age())
    assert _read(age_gauge)[0][1] == {"route": "up"}

    async def unanswered(lane: Lane) -> Any:
        raise BackendUnavailableError("down", operation="query")

    monkeypatch.setattr(ingest_jobs, "oldest_open", unanswered)
    monkeypatch.setattr(metrics_gauges, "_stt_queue_age", [])
    transcribe._aged_at = None
    asyncio.run(transcribe._read_queue_age())
    assert _read(age_gauge) == []
