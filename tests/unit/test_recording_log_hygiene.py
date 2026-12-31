"""What a recording source read by scope tells logs, traces and metrics holds ids and
counts: no topic, transcript line, person's name or email, and no page token, through a
full turn that reads its meetings' participants, a page token the store refuses, a rate
limit and a probe. A span of a request whose path names a person, or whose query carries
a page token (a listing's or a participants page's), records its URL with both left
out."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytest

from server.clients import recording
from server.core import instances
from server.knowledge.app import extractors, ingest_jobs, source_probes, source_sync
from server.observability import metrics, otel, pg_pipeline
from tests.fixtures.recording_store import SCOPES, VTT, RecordingStore
from tests.unit.test_knowledge_source_sync import _World, world  # noqa: F401
from tests.unit.test_recording_discovery import (  # noqa: F401
    NAME,
    ORDER,
    USERS,
    ZOOM_KEY,
    _days_ago,
    _detail,
    _scoped,
    store,
)
from tests.unit.upstream_budget_fake import FakeBudgets

TOPICS = ["Quarterly roadmap review", "Hiring panel debrief", "Vendor contract talks"]
PARTICIPANTS = [
    {"id": "p-1", "name": "Mira Stone", "user_email": "mira@example.com"},
    {"id": "p-2", "name": "Theo Marsh", "user_email": "theo@example.com"},
]
USER_SPAN = "https://api.zoom.us/v2/users/{user}"
RECORDINGS_SPAN = f"{USER_SPAN}/recordings"
PARTICIPANTS_SPAN = "https://api.zoom.us/v2/past_meetings/{uuid}/participants"


def _secrets(meetings: RecordingStore) -> list[str]:
    """Every text of the store's that nothing a turn tells may hold, case-folded, as
    written and as a URL path or query encodes it."""
    lines = [line.split(": ", 1)[-1] for line in VTT.splitlines() if ": " in line]
    names = [line.split(": ", 1)[0] for line in VTT.splitlines() if ": " in line]
    people = [p[k] for p in meetings.participants for k in ("name", "user_email")]
    texts = (*TOPICS, *lines, *names, *people, *USERS, *meetings.tokens)
    return sorted({form.casefold() for t in texts if t for form in (t, quote(t, safe=""))})


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(
        f"{r.getMessage()} {json.dumps(r.args, default=str)} {r.exc_text or ''}"
        for r in caplog.records
    ).casefold()


@pytest.fixture
def quiet_http_client() -> Iterator[None]:
    """The HTTP client's request lines name every URL; the server quiets them as
    `configure_logging` does. Not `caplog.set_level`, which would raise its handler's level
    too and hide every record under WARNING."""
    log = logging.getLogger("httpx")
    before = log.level
    log.setLevel(logging.WARNING)
    yield
    log.setLevel(before)


@pytest.fixture
def telemetry(store: RecordingStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:  # noqa: F811
    """Every span and metric a turn and a probe make, in memory: a private tracer and
    meter provider (the global ones are write-once per process) for every tracer, for the
    store's client, instrumented with the request hook the server instruments its clients
    with, and for the domain instruments, whose module globals are restored after."""
    from opentelemetry import trace
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    spans, readings = InMemorySpanExporter(), InMemoryMetricReader()
    tracers = TracerProvider()
    tracers.add_span_processor(SimpleSpanProcessor(spans))
    meters = MeterProvider(metric_readers=[readings])
    monkeypatch.setattr(trace, "get_tracer", lambda name, *_, **__: tracers.get_tracer(name))
    HTTPXClientInstrumentor.instrument_client(
        recording.get_client(),
        tracer_provider=tracers,
        meter_provider=meters,
        request_hook=otel._async_span_url,
    )
    saved = [(m, dict(vars(m))) for m in (metrics, pg_pipeline)]
    metrics._initialized = False
    metrics.init_domain_metrics(meters.get_meter("loom.handlers"))
    try:
        yield spans, readings
    finally:
        for module, before in saved:
            vars(module).update(before)


@pytest.mark.usefixtures("quiet_http_client")
def test_nothing_a_scoped_turn_tells_holds_meeting_text_a_person_or_a_page_token(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    upstream_budgets: FakeBudgets,
    telemetry: Any,
    draw_scope: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    store.page_size = 1
    # Every meeting's participants are read, a page each.
    store.scopes = f"{SCOPES} {recording.PARTICIPANTS_SCOPE_NAMED}"
    store.participants = PARTICIPANTS
    world.sources = [_scoped()]
    for n, email in enumerate(USERS):
        store.add_meeting(email, store.meeting(f"m-{n}-a", _days_ago(3), topic=TOPICS[n]))
        store.add_meeting(email, store.meeting(f"m-{n}-b", _days_ago(4), topic=TOPICS[n]))
    # A refused page token in the first window, then a rate limit in the second.
    store.expire[ORDER[1]] = 1
    second_window = (datetime.now(UTC).date() - timedelta(days=59)).isoformat()
    store.rate_limited.add((ORDER[2], second_window))
    asyncio.run(source_sync.run_sync())
    detail = _detail(world, NAME)
    assert (detail["status"], detail["page_token_expired"]) == ("rate_limited", 1)
    store.rate_limited.clear()
    upstream_budgets.now += store.retry_after_s + 1
    asyncio.run(source_sync.run_sync())
    assert _detail(world, NAME)["status"] == "ok"
    found = asyncio.run(source_probes.probe("recording", _scoped().config, ZOOM_KEY, items=[]))
    assert found.users == len(USERS)
    assert len(world.upserts) == 6 and store.tokens
    secrets = _secrets(store)
    logged = _logged(caplog)
    # The turn's own debug lines were read, one for each user of each window listed.
    assert sum("recording discovery" in r.getMessage() for r in caplog.records) >= 9
    assert [s for s in secrets if s in logged] == []
    spans, readings = telemetry
    finished = spans.get_finished_spans()
    urls = {s.attributes.get("http.url") or s.attributes.get("url.full") for s in finished}
    # The store's requests were traced: the listings, the participants pages, a next page
    # among them, and the probe's user lookups.
    assert {USER_SPAN, RECORDINGS_SPAN, PARTICIPANTS_SPAN} <= urls
    assert any(
        r.url.path.endswith("/participants") and r.url.params.get("next_page_token")
        for r in store.requests
    )
    traced = "\n".join(s.to_json() for s in finished).casefold()
    assert [s for s in secrets if s in traced] == []
    measured = readings.get_metrics_data()
    assert measured is not None
    assert [s for s in secrets if s in measured.to_json().casefold()] == []
    held = json.dumps(world.states).casefold()
    assert [s for s in (*USERS, *store.tokens) if s.casefold() in held] == []


SUMMARY = "## Decisions\n\nThe pricing change ships after the audit.\n\nOwner: Mira Stone"


@pytest.mark.usefixtures("quiet_http_client")
def test_nothing_a_turn_tells_holds_a_summary_or_a_meeting_transcript_line(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    telemetry: Any,
    draw_scope: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A meeting with no cloud recording read from its meeting transcript and copied with
    its summary, and a summary of a recorded meeting, tell no text of either."""
    caplog.set_level(logging.DEBUG)
    store.scopes = (
        f"{SCOPES} {recording.MEETING_TRANSCRIPT_SCOPES[0]} {recording.SUMMARY_SCOPES[0]} "
        f"{recording.SUMMARY_LIST_SCOPES[0]}"
    )
    world.sources = [_scoped(summaries=True)]
    user = ORDER[0]
    store.add_meeting(user, store.meeting("m-a", _days_ago(3), topic=TOPICS[0]))
    store.add_summary(user, "m-a", _days_ago(3), SUMMARY, topic=TOPICS[0])
    store.add_summary(user, "m-b", _days_ago(4), SUMMARY, topic=TOPICS[1])
    store.meeting_transcripts["m-b"] = store.ready("m-b", _days_ago(4), topic=TOPICS[1])
    asyncio.run(source_sync.run_sync())
    assert _detail(world, NAME)["summaries_written"] == 2
    assert len(world.upserts) == 4
    secrets = _secrets(store) + [line.casefold() for line in SUMMARY.splitlines() if len(line) > 8]
    assert [s for s in secrets if s in _logged(caplog)] == []
    spans, _ = telemetry
    finished = spans.get_finished_spans()
    urls = {s.attributes.get("http.url") or s.attributes.get("url.full") for s in finished}
    assert f"{USER_SPAN}/meeting_summaries" in urls
    traced = "\n".join(s.to_json() for s in finished).casefold()
    assert [s for s in secrets if s in traced] == []
    held = json.dumps(world.states).casefold()
    assert [s for s in secrets if s in held] == []


@pytest.mark.usefixtures("quiet_http_client")
def test_nothing_a_transcribing_turn_tells_or_queues_holds_meeting_text(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    telemetry: Any,
    draw_scope: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settled meeting with its video alone, handed to transcription: the turn fetches no
    media, and neither what it tells nor the job it queues holds the topic, a person or a
    download address."""
    caplog.set_level(logging.DEBUG)
    submitted: list[dict[str, Any]] = []

    async def latest(
        org: str, namespace: str, source_id: str, *, after: str = "", limit: int
    ) -> tuple[dict[str, Any], bool]:
        return {}, True

    async def open_items(org: str, namespace: str, source_id: str) -> int:
        return len({row["source_uri"] for row in submitted})

    async def submit(row: dict[str, Any]) -> None:
        submitted.append(row)

    async def fleet_at(migration: int) -> bool:
        return True

    async def media_route(fmt: str, media_type: str = "") -> object:
        return object()

    monkeypatch.setattr(ingest_jobs, "latest_media_jobs", latest)
    monkeypatch.setattr(ingest_jobs, "open_media_items", open_items)
    monkeypatch.setattr(ingest_jobs, "submit", submit)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)
    monkeypatch.setattr(extractors, "media_route", media_route)
    world.sources = [_scoped(transcribe=True, transcripts="cloud")]
    store.add_meeting(
        ORDER[0], store.meeting("m-a", _days_ago(3), topic=TOPICS[0], transcript=False)
    )
    asyncio.run(source_sync.run_sync())
    assert _detail(world, NAME)["pending_transcription"] == 1
    [row] = submitted
    secrets = _secrets(store)
    assert [s for s in secrets if s in _logged(caplog)] == []
    queued = json.dumps(row, default=str).casefold()
    assert [s for s in secrets if s in queued] == []
    assert "files.zoom.us" not in queued and (row["filename"], row["title"]) == ("", "")
    spans, _ = telemetry
    traced = "\n".join(s.to_json() for s in spans.get_finished_spans()).casefold()
    assert [s for s in secrets if s in traced] == [] and "/rec/download" not in traced
    held = json.dumps(world.states).casefold()
    assert [s for s in secrets if s in held] == []


def test_the_server_traces_its_http_clients_with_the_span_url_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    hooks: dict[str, Any] = {}
    monkeypatch.setattr(HTTPXClientInstrumentor, "instrument", lambda _, **kw: hooks.update(kw))
    otel._instrument_http(None, "otlp", "")
    assert hooks == {"request_hook": otel._span_url, "async_request_hook": otel._async_span_url}
