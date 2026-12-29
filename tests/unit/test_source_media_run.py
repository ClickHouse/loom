"""A source media job through the transcribe and ingest queues (ingest_run): the media
streamed from the source, never from an upload, each way that read stops as the job's
state, the stored transcript handed to the source's write, and each answer of that write,
and each refusal of the governance it runs under, as the job's state. The source's own
reads and writes are stubbed (`media_sources.opened`, `write_job`, an adapter's write);
their adapters have their own tests."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import timedelta
from typing import Any, cast

import pytest

from server.clients import gdrive
from server.clients._vendor import CredentialRefused, TooLarge, Unreachable
from server.core import instances
from server.knowledge.app import connected_accounts, extractors, ingest_run, media_sources
from server.knowledge.app import media as app_media
from server.knowledge.domain import media
from server.knowledge.domain.media import MediaSourceRef
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.ingestions import Lane
from server.settings import settings
from tests.unit.test_ingest_transcript import Maps, maps  # noqa: F401
from tests.unit.test_knowledge_ingest import World, _now, _run, world  # noqa: F401
from tests.unit.test_media_ingest import AUDIO, Transcriber, _job, _transcribe, stt  # noqa: F401

SOURCE_ID = "src-1"
ADDRESS = "https://files.example.com/file/abc"
# The original `opened` and `write_job`, which the `source` fixture stubs.
OPENED = media_sources.opened
WRITE_JOB = media_sources.write_job


class Stream:
    """A source item's media as the store streams it (`_vendor.CappedStream`): its
    Content-Length (None: the store sent none) and its body, which may fail midway."""

    def __init__(self, size: int | None, fail: Exception | None = None) -> None:
        self.size, self.fail = size, fail

    async def chunks(self) -> AsyncIterator[bytes]:
        yield AUDIO[:64]
        if self.fail is not None:
            raise self.fail
        yield AUDIO[64:]


class Source:
    """What the stubbed source answers: the media it streams (or the error its read
    raises) and what its write does."""

    def __init__(self) -> None:
        self.opened: list[MediaSourceRef] = []
        self.written: list[bytes] = []
        self.stream: Callable[[], Stream] = lambda: Stream(len(AUDIO))
        self.write: Callable[[], Any] = lambda: "written"


@pytest.fixture
def source(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Source:
    s = Source()
    gated = instances.fleet_state_cached

    async def fleet_state_cached(migration: int) -> bool | None:
        return True if migration == media.SOURCE_MEDIA_MIGRATION else await gated(migration)

    @contextlib.asynccontextmanager
    async def opened(job: dict[str, Any], ref: MediaSourceRef) -> AsyncIterator[Any]:
        s.opened.append(ref)
        yield s.stream()

    async def write_job(job: dict[str, Any], stored: Callable[[], Awaitable[bytes]]) -> str:
        s.written.append(await stored())
        return s.write()

    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)
    monkeypatch.setattr(media_sources, "opened", opened)
    monkeypatch.setattr(media_sources, "write_job", write_job)
    return s


def _source() -> KnowledgeSource:
    return KnowledgeSource(
        org="o",
        namespace="ns",
        name="calls",
        kind="gdrive",
        source_id=SOURCE_ID,
        config={"folder_ids": ["f1"], "include": ["audio"]},
        items=[{"type": "folder", "id": "f1"}],
        credential_enc="",
        kind_options={},
    )


def _queued(size: int | None = len(AUDIO)) -> str:
    src = _source()
    ref = MediaSourceRef(
        kind="gdrive",
        source_id=SOURCE_ID,
        item_id="abc",
        file_id="",
        revision="r1",
        size_bytes=size,
        address=ADDRESS,
    )
    job_id = asyncio.run(media_sources.submit(src, ref, fmt="audio", media_type="audio/mpeg"))
    assert job_id is not None
    return job_id


def _transcribed(w: World, s: Source, stt: Transcriber) -> str:  # noqa: F811
    job_id = _queued()
    assert _transcribe(w, job_id) == "pending"
    ((_, body),) = stt.calls
    assert body == AUDIO and len(s.opened) == 1
    handed = _job(w, job_id)
    assert handed["transcript_sha256"] and handed["upload_id"] == media_sources._NIL_UUID
    return job_id


def test_a_source_job_streams_the_source_and_writes_its_transcript_there(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    job_id = _transcribed(world, source, stt)
    assert _run(world, job_id) == "ready"
    stored = world.originals[_job(world, job_id)["transcript_sha256"]]
    assert source.written == [stored]
    # The source's copy is the document: the queue publishes none of its own.
    assert world.documents == []
    job = _job(world, job_id)
    assert (job["state"], job["stage"], job["error_code"]) == ("ready", "", "")


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (media_sources.SourceBusy(), "source_busy"),
        (media_sources.Deferred(30.0), "rate_limited"),
    ],
)
def test_a_source_that_cannot_take_the_copy_now_waits_without_spending_an_attempt(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    raised: Exception,
    code: str,
) -> None:
    job_id = _transcribed(world, source, stt)
    before = int(_job(world, job_id)["attempts"])

    def refuse() -> str:
        raise raised

    source.write = refuse
    assert _run(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["error_code"], int(job["attempts"])) == (code, before)
    assert job["next_attempt_at"] > _now() + timedelta(seconds=20)
    assert job["transcript_sha256"], "the transcript is kept for the next try"
    source.write = lambda: "written"
    assert _run(world, job_id) == "ready"


def test_a_source_that_stays_busy_is_asked_ever_less_often(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    """A source held for days (its org at its limit, a gate that cannot decide) is asked
    after a minute, then twice as long each time, then hourly: never every minute."""
    job_id = _transcribed(world, source, stt)

    def busy() -> str:
        raise media_sources.SourceBusy()

    source.write = busy
    waits = []
    for _ in range(8):
        # A worker's run, the row's due time as its last wait saved it.
        assert asyncio.run(ingest_run.take_and_run(_job(world, job_id))) == "pending"
        job = _job(world, job_id)
        waits.append(round((job["next_attempt_at"] - job["updated_at"]).total_seconds() / 60))
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]
    source.write = lambda: "written"
    assert _run(world, job_id) == "ready"


@pytest.mark.parametrize(
    ("answer", "state", "code"),
    [
        ("refused", "failed", "write_refused"),
        ("superseded", "ready", "superseded"),
        (media_sources.SourceMediaGone(), "failed", "source_gone"),
        (CredentialRefused("http_401", status=401), "failed", "credential_invalid"),
    ],
)
def test_each_answer_of_the_sources_write_is_the_jobs_end(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    answer: Any,
    state: str,
    code: str,
) -> None:
    job_id = _transcribed(world, source, stt)

    def write() -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    source.write = write
    _run(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == (state, code)
    assert job["error_message"] == media.CODE_TEXT[code]


def test_a_store_that_does_not_answer_the_write_is_tried_again(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    job_id = _transcribed(world, source, stt)

    def unreachable() -> str:
        raise Unreachable("metadata: ConnectError")

    source.write = unreachable
    assert _run(world, job_id) == "pending"
    assert _job(world, job_id)["error_code"] == "retrying"


def test_an_item_gone_at_the_store_before_its_media_is_read_cancels_the_job(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.asynccontextmanager
    async def gone(job: dict[str, Any], ref: MediaSourceRef) -> AsyncIterator[Any]:
        raise media_sources.SourceMediaGone()
        yield  # pragma: no cover

    monkeypatch.setattr(media_sources, "opened", gone)
    job_id = _queued()
    _transcribe(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == ("cancelled", "source_changed")
    assert stt.calls == []


# ---- how a read of the source's media stops ---------------------------------------------


def test_a_body_past_the_byte_bound_fails_the_job_too_large_with_that_bound(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    """The store sent no length and its body ran past knowledge_stt_max_media_bytes: the
    cut, raised in the body the extraction reads, ends the job with the bound a raised
    setting is compared with, never a retry."""
    source.stream = lambda: Stream(None, TooLarge("download: over the bound"))
    job_id = _queued()
    _transcribe(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == ("failed", "too_large")
    bound = media.MediaJob.of(job["media"]).bound
    assert bound == settings.knowledge_stt_max_media_bytes
    assert "knowledge_stt_max_media_bytes" in job["error_message"]


def test_a_credential_the_store_refuses_fails_the_job(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    def refused() -> Stream:
        raise CredentialRefused("http_401", status=401)

    source.stream = refused
    job_id = _queued()
    _transcribe(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == ("failed", "credential_invalid")
    assert job["error_message"] == media.CREDENTIAL_INVALID_TEXT
    assert stt.calls == []


def test_a_checkout_that_does_not_answer_before_the_media_is_read_waits(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    """A connected account's checkout past its deadline may answer next time: the job
    waits with its attempt refunded, never a failure that asks for a reconnect."""

    def busy() -> Stream:
        raise media_sources.SourceBusy()

    source.stream = busy
    job_id = _queued()
    before = int(_job(world, job_id)["attempts"])
    assert _transcribe(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["error_code"], int(job["attempts"])) == ("source_busy", before)
    assert stt.calls == []


# Fails when a checkout that stays unanswered sends its job back every minute, as the
# transcribe queue's flat wait did, while the write queue's doubles.
def test_a_checkout_that_stays_unanswered_is_asked_ever_less_often(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    def busy() -> Stream:
        raise media_sources.SourceBusy()

    source.stream = busy
    job_id = _queued()
    waits = []
    for _ in range(8):
        # A worker's run, the row's due time as its last wait saved it.
        job = _job(world, job_id)
        assert asyncio.run(ingest_run.take_and_run(job, lane=Lane.TRANSCRIBE)) == "pending"
        job = _job(world, job_id)
        waits.append(round((job["next_attempt_at"] - job["updated_at"]).total_seconds() / 60))
    assert waits == [1, 2, 4, 8, 16, 32, 60, 60]
    assert stt.calls == []


# Fails when readiness that turns not green after the checkout, met at the file's metadata
# read or at the stream's open, fails the job `internal`, which leaves it to a full listing
# a day later, or when the wait spends an attempt.
@pytest.mark.parametrize("at", ["file_meta", "stream"])
def test_readiness_that_turns_not_green_after_the_checkout_makes_the_media_read_wait(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
    at: str,
) -> None:
    """A connected checkout reads its source's standing, and so mirror readiness, again
    before each request (`CheckedAccess.authorization`): readiness that turned not green
    after `_drive_token` passed is the wait the checkout's own read is. The job waits
    `source_busy` with its attempt refunded, and runs on once readiness is green."""
    serving = {"now": False}

    def standing(request: str) -> None:
        if request == at and not serving["now"]:
            raise connected_accounts.NotServing()

    async def registered(job: dict[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
        return _source()

    async def token(src: KnowledgeSource) -> str:
        return "token"

    async def file_meta(token: str, file_id: str, *, fields: str) -> dict[str, Any]:
        standing("file_meta")
        return {"id": file_id, "modifiedTime": "r1"}

    @contextlib.asynccontextmanager
    async def stream(token: str, file_id: str, *, max_bytes: int) -> AsyncIterator[Stream]:
        standing("stream")
        yield source.stream()

    monkeypatch.setattr(media_sources, "opened", OPENED)
    monkeypatch.setattr(media_sources, "_registered", registered)
    monkeypatch.setattr(media_sources, "_drive_token", token)
    monkeypatch.setattr(gdrive, "file_meta", file_meta)
    monkeypatch.setattr(gdrive, "stream", stream)

    job_id = _queued()
    before = int(_job(world, job_id)["attempts"])
    assert _transcribe(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["state"], job["error_code"], int(job["attempts"])) == (
        "pending",
        "source_busy",
        before,
    )
    assert stt.calls == []

    serving["now"] = True
    assert _transcribe(world, job_id) == "pending"  # handed on to the write
    assert len(stt.calls) == 1


# Fails when the readiness wait met by the check once a stream's body ends is taken as a
# failed read, which is retried and spends an attempt and the download.
def test_a_stream_that_meets_readiness_not_green_waits_without_spending_an_attempt(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    """A connected stream checks its checkout again once its body ends
    (`_vendor.CappedStream.chunks`), which the extraction raises as the source's failed read
    (`SourceReadFailed`): a readiness wait in it waits `source_busy`, its attempt
    refunded."""
    source.stream = lambda: Stream(len(AUDIO), connected_accounts.NotServing())
    job_id = _queued()
    before = int(_job(world, job_id)["attempts"])
    assert _transcribe(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["error_code"], int(job["attempts"])) == ("source_busy", before)

    source.stream = lambda: Stream(len(AUDIO))
    assert _transcribe(world, job_id) == "pending"  # handed on to the write
    assert _job(world, job_id)["transcript_sha256"]


# Fails when a source whose environment tier holds it still has its media read, its
# transcriber called or its copy written, or when its job fails or spends an attempt.
def test_a_job_of_a_source_its_tier_holds_waits_at_each_step_until_the_tiers_agree(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real `opened` and `write_job` read the source again: a held one sends the job
    back to wait `source_busy`, its attempt refunded, before its media is opened and
    before its transcript is written, which is kept. Once the tiers agree it runs on."""
    monkeypatch.setattr(settings, "environment_tier", "production")
    tier = {"now": "staging"}
    entered: list[str] = []

    async def registered(job: dict[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
        return dataclasses.replace(_source(), tier=tier["now"])

    class Adapter:
        @contextlib.asynccontextmanager
        async def open(
            self, src: KnowledgeSource, ref: MediaSourceRef, *, job: Any
        ) -> AsyncIterator[Stream]:
            source.opened.append(ref)
            yield source.stream()

        async def write(
            self, src: KnowledgeSource, ref: MediaSourceRef, transcript: Any, *_: Any, **__: Any
        ) -> str:
            await transcript()
            return "written"

    @contextlib.asynccontextmanager
    async def write_turn(src: KnowledgeSource, job: Any) -> AsyncIterator[None]:
        entered.append(src.name)
        yield

    monkeypatch.setattr(media_sources, "opened", OPENED)
    monkeypatch.setattr(media_sources, "write_job", WRITE_JOB)
    monkeypatch.setattr(media_sources, "_registered", registered)
    monkeypatch.setattr(media_sources, "_write_turn", write_turn)
    monkeypatch.setattr(media_sources, "MEDIA_SOURCES", {"gdrive": Adapter()})

    job_id = _queued()
    before = int(_job(world, job_id)["attempts"])
    assert _transcribe(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["state"], job["error_code"], int(job["attempts"])) == (
        "pending",
        "source_busy",
        before,
    )
    assert source.opened == [] and stt.calls == []

    tier["now"] = "production"
    assert _transcribe(world, job_id) == "pending"  # handed on to the write
    assert len(source.opened) == len(stt.calls) == 1

    tier["now"] = "staging"
    before = int(_job(world, job_id)["attempts"])
    assert _run(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["error_code"], int(job["attempts"])) == ("source_busy", before)
    assert entered == [] and job["transcript_sha256"], "the transcript is kept"

    tier["now"] = "production"
    assert _run(world, job_id) == "ready"
    assert entered == ["calls"]


# Fails when a run that finds its route down turns a stopped source's `source_busy` wait
# into the route's: the queue's age leaves only the first out, so it would count the job
# from its queue time, and a short transcriber outage would page `LoomTranscriberQueueOld`.
# Fails too when a removed source's job waits on the route instead of ending.
@pytest.mark.parametrize("stop", ["tier", "paused"])
def test_a_stopped_sources_job_keeps_its_wait_while_its_route_is_down(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Any,
    stop: str,
) -> None:
    """With its route unreadable, a run reads the job's source again before it waits: one
    its tier holds or that is paused waits `source_busy`, its attempt refunded, a released
    one waits on its route, and a removed one cancels the job `source_changed`. No run
    opens its media or calls the transcriber."""
    from server.knowledge.app import source_sync

    monkeypatch.setattr(settings, "environment_tier", "production")
    state = {"now": "stopped"}

    async def registered(job: dict[str, Any], ref: MediaSourceRef) -> KnowledgeSource:
        if state["now"] == "gone":
            raise source_sync.SourceGone()
        if state["now"] == "released":
            return dataclasses.replace(_source(), tier="production")
        if stop == "tier":
            return dataclasses.replace(_source(), tier="staging")
        return dataclasses.replace(_source(), tier="production", paused=True)

    monkeypatch.setattr(media_sources, "_registered", registered)
    settings_override(document_extractors_json='{"audio": "http://down"}')
    extractors._declared.clear()
    job_id = _queued()

    def waits() -> str:
        """The code of the wait a run left the job in, in force: the age leaves it out."""
        assert _transcribe(world, job_id) == "pending"
        job = _job(world, job_id)
        assert job["attempts"] == 0 and job["next_attempt_at"] > _now()
        return str(job["error_code"])

    assert waits() == "source_busy"
    state["now"] = "released"
    assert waits() == "extractor_unavailable"
    state["now"] = "gone"
    _transcribe(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == ("cancelled", "source_changed")
    assert source.opened == [] and stt.calls == []


# Fails when a held source job stores its failure's own text, which
# knowledge.ingest_status serves to every viewer of the job's namespace.
@pytest.mark.parametrize("down", ["transcriber", "ledger"])
def test_a_held_source_job_stores_a_fixed_text(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    down: str,
) -> None:
    if down == "ledger":
        stt.ledger_fails = len(app_media.LEDGER_TRIES)
        text = ingest_run._SOURCE_HELD_TEXT
    else:
        asyncio.run(extractors.capabilities("http://stt"))  # the route, read while it answered
        cast(Any, extractors.transport).apps.pop("stt")
        text = ingest_run._HELD_ROUTE_TEXT  # inspect reads it as the extractor's
    job_id = _queued()
    assert _transcribe(world, job_id) == "pending"
    job = _job(world, job_id)
    assert (job["error_code"], job["error_message"]) == ("dependency_hold", text)


def test_media_of_no_known_length_is_not_sent(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
) -> None:
    """No call takes a stream of unknown length: with neither the store's length nor the
    listing's, the job fails too_large before anything is sent; with the listing's alone,
    that is the length sent."""
    source.stream = lambda: Stream(None)
    job_id = _queued(size=None)
    _transcribe(world, job_id)
    job = _job(world, job_id)
    assert (job["state"], job["error_code"]) == ("failed", "too_large")
    assert stt.calls == []
    job_id = _queued()
    assert _transcribe(world, job_id) == "pending"
    ((_, body),) = stt.calls
    assert body == AUDIO


# ---- the write's governance, as the job's state ------------------------------------------


@pytest.fixture
def governed_write(source: Source, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The real `write_job` under the source's turn (`media_sources._write_turn`), its
    source read and lease stubbed and its adapter's write running `_write_item`, whose
    `write_item` raises `raised`."""
    from server.knowledge.app import discussion_writes, source_sync

    state: dict[str, Any] = {"raised": None}

    async def source_of(job: Any, ref: MediaSourceRef) -> KnowledgeSource:
        return KnowledgeSource(
            org=str(job["org"]),
            namespace=str(job["namespace"]),
            name="calls",
            kind="gdrive",
            source_id=SOURCE_ID,
            config={},
            items=[],
            credential_enc="",
            kind_options={},
        )

    @contextlib.asynccontextmanager
    async def ungoverned(src: KnowledgeSource) -> AsyncIterator[None]:
        yield None

    @contextlib.asynccontextmanager
    async def lease(src: KnowledgeSource, worker: str) -> AsyncIterator[Any]:
        yield object()

    async def current(src: KnowledgeSource) -> KnowledgeSource:
        return src

    async def write_item(*_: Any, **__: Any) -> bool:
        raise state["raised"]

    class Adapter:
        async def write(self, src: KnowledgeSource, ref: MediaSourceRef, *_: Any, **__: Any) -> str:
            item = cast(Any, None)
            return await media_sources._write_item(src, {"id": ref.item_id}, item, None)

    monkeypatch.setattr(media_sources, "write_job", WRITE_JOB)
    monkeypatch.setattr(media_sources, "_source_of", source_of)
    monkeypatch.setattr(media_sources, "MEDIA_SOURCES", {"gdrive": Adapter()})
    monkeypatch.setattr(source_sync, "governed_write", ungoverned)
    monkeypatch.setattr(source_sync, "source_turn", lease)
    monkeypatch.setattr(source_sync, "require_current", current)
    monkeypatch.setattr(discussion_writes, "write_item", write_item)
    return state


def _refusals() -> list[tuple[Exception, str]]:
    from server.core.errors import (
        HoldsUnreadableError,
        QuotaExceededError,
        SecretRefusedError,
        ValidationError,
    )
    from server.knowledge.app import attribution_optout, source_gate, suppression
    from server.knowledge.domain.legal_holds import HoldsUnreadable
    from server.knowledge.domain.source_controls import BLOCK_REASONS, ControlsUnreadable
    from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
    from server.knowledge.domain.source_rules import RulesUnreadable

    waits = [
        source_gate.Blocked((BLOCK_REASONS[0],), (BLOCK_REASONS[0],)),
        attribution_optout.OptOutUnreadable(),
        suppression.SuppressionUnreadable("ns"),
        ExclusionsUnreadable("unread"),
        RulesUnreadable("unread"),
        ControlsUnreadable("unread"),
        HoldsUnreadable(),
        HoldsUnreadableError("unread"),
        QuotaExceededError("documents", 10, 10, 1, "2026-01-01T00:00:00Z"),
    ]
    ends = [ValidationError("too many chunks"), SecretRefusedError(kinds=["api_key"])]
    return [(e, "source_busy") for e in waits] + [(e, "write_refused") for e in ends]


@pytest.mark.parametrize(("raised", "code"), _refusals(), ids=lambda v: type(v).__name__)
def test_each_refusal_of_the_governed_write_is_the_jobs_wait_or_end(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    governed_write: dict[str, Any],
    raised: Exception,
    code: str,
) -> None:
    """A source that cannot take the copy yet keeps the job and its paid transcript
    waiting, its attempt refunded; a copy the store refuses whatever the run ends it on a
    code no later listing submits again. Neither retries the job as a failure."""
    job_id = _transcribed(world, source, stt)
    before = int(_job(world, job_id)["attempts"])
    governed_write["raised"] = raised
    _run(world, job_id)
    job = _job(world, job_id)
    assert job["error_code"] == code
    if code == "source_busy":
        assert (job["state"], int(job["attempts"])) == ("pending", before)
        assert job["transcript_sha256"]
    else:
        assert job["state"] == "failed" and code in media.TERMINAL_CODES


def test_a_copy_a_required_suite_holds_ends_the_job_and_reaches_the_sources_status(
    world: World,  # noqa: F811
    stt: Transcriber,  # noqa: F811
    source: Source,
    governed_write: dict[str, Any],
) -> None:
    """A required suite holds the copy's text until an administrator records results for
    it, so the hold is no wait the job polls through: the job ends `checks_required`,
    keeping the suite's entry, and the source's next listing that names the item records
    it held, where the source's status serves its address and the hash results are
    recorded under. Once the suite releases it, the listing queues the item again."""
    from server.core.errors import ChecksRequiredError
    from server.knowledge.app import source_sync
    from server.knowledge.domain.document_gate import HeldDocument
    from server.knowledge.domain.sources import checks_held_shown

    job_id = _transcribed(world, source, stt)
    held = HeldDocument(ADDRESS, "calls", 3, "missing", 0, 1, 0, "a" * 64)
    governed_write["raised"] = ChecksRequiredError([held])
    assert _run(world, job_id) == "failed"
    job = _job(world, job_id)
    assert (job["error_code"], job["error_message"]) == (
        "checks_required",
        media.CODE_TEXT["checks_required"],
    )
    record = media.MediaJob.of(job["media"])
    assert record.held == held and record.source is not None

    route = asyncio.run(extractors.media_route("audio", "audio/mpeg"))
    assert route is not None

    def listed(turn: source_sync.TurnResult) -> str:
        """The item at its job's revision, in a listing that read the ended job."""
        turn.media_jobs = {job["source_uri"]: job}
        f = {"id": "abc", "modifiedTime": "r1"}
        assert record.source is not None
        return asyncio.run(
            media_sources.queue_item(
                _source(),
                record.source,
                fmt="audio",
                media_type="audio/mpeg",
                route=route,
                f=f,
                turn=turn,
            )
        )

    turn = source_sync.TurnResult()
    turn.waits_read = True
    assert listed(turn) == "held"
    detail: dict[str, Any] = {}
    source_sync._record_turn(detail, turn, "2026-01-01T00:00:00Z", transcribing=True)
    shown = checks_held_shown(detail)
    assert shown["checks_held_total"] == 1
    [entry] = shown["checks_held"]
    assert (entry["source_uri"], entry["suite"], entry["content_sha256"]) == (
        ADDRESS,
        "calls",
        "a" * 64,
    )
    assert detail["unconverted_reasons"] == {source_sync.CHECKS_HELD_REASON: 1}

    released = source_sync.TurnResult()
    released.checks_held, released.checks_released = dict(turn.checks_held), {"abc"}
    assert listed(released) == "queued"
