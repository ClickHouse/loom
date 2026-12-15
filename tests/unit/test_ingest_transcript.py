"""A transcript upload's ingest job: the server converts the file (no extractor is asked),
publishes its text chunked as a Zoom recording's, and writes its turn map after the
document row and before the row's effects; a map that did not land is written by the
job's next step, which waits and retries a transient failure and never leaves the job
unfinished. Over the in-memory stores of `test_knowledge_ingest`."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import (
    KnowledgeFormatsInput,
    KnowledgeIngestCancelInput,
    KnowledgeIngestStatusInput,
)
from server.knowledge.app import document_effects, extractors, ingest, ingest_jobs, ingest_run
from server.knowledge.domain import transcript_upload
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.extract.artifact import Artifact
from server.knowledge.domain.extract.validate import parse_artifact
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_repo
from tests.unit.test_knowledge_ingest import (  # noqa: F401
    World,
    _ingest,
    _run,
    _upload,
    world,
)

URI = "uploads/pricing-review"
TRANSCRIPT = {
    "title": "Pricing review",
    "started_at": "2026-11-03T14:00:00Z",
    "turns": [
        {
            "speaker": "Ana Ruiz",
            "start": 754.0,
            "end": 760.0,
            "text": "We ship on Friday.",
            "words": [
                {"text": "We", "start": 754.0, "confidence": 0.9},
                {"text": "ship", "start": 754.4, "confidence": 0.9},
                {"text": "on", "start": 754.8, "confidence": 0.9},
                {"text": "Friday.", "start": 755.1, "confidence": 0.3},
            ],
        },
        {"speaker": "Ben", "start": 760.0, "end": 765.0, "text": "Fine by me.", "confidence": 0.9},
    ],
}
DATA = json.dumps(TRANSCRIPT).encode()
TEXT = "# 12:34–12:45: We ship on Friday.\n\nAna Ruiz: We ship on Friday.\n\nBen: Fine by me."


class Maps:
    """loom.discussion_turns as the job writes it: each map at its row's key, the writes
    that fail first, and where in the run each write came."""

    def __init__(self, w: World) -> None:
        self.w = w
        self.written: dict[tuple[str, int], TurnMap] = {}
        self.fail = 0  # writes that fail before one lands
        self.attempts = 0
        self.reads_sequential: list[bool] = []

    async def write_turn_maps(self, items: list[tuple[Any, TurnMap]], **_: Any) -> None:
        self.attempts += 1
        if self.fail:
            self.fail -= 1
            raise BackendUnavailableError("insert refused", operation="insert")
        for doc, tm in items:
            self.written[(doc.source_uri, doc.revision)] = tm
        self.w.log.append("turn_map")

    async def has_turn_map(self, org: str, ns: str, uri: str, revision: int, **_: Any) -> bool:
        self.reads_sequential.append(sequential_reads_active())
        return (uri, revision) in self.written


@pytest.fixture
def maps(world: World, monkeypatch: pytest.MonkeyPatch) -> Maps:  # noqa: F811
    m = Maps(world)
    monkeypatch.setattr(discussion_turns, "write_turn_maps", m.write_turn_maps)
    monkeypatch.setattr(discussion_turns, "has_turn_map", m.has_turn_map)

    async def after_publish(ctx: Any) -> Any:
        world.log.append("after_publish")
        return None

    async def no_extractor(*a: Any, **k: Any) -> Any:
        raise AssertionError("a transcript upload is never sent to an extractor")

    monkeypatch.setattr(document_effects, "after_publish", after_publish)
    monkeypatch.setattr(ingest_run, "extract", no_extractor)
    return m


def _job(
    w: World, data: bytes = DATA, filename: str = "pricing.transcript.json", **over: Any
) -> str:
    upload = _upload(
        w, data, filename=filename, content_type="application/json", format="transcript"
    )
    return _ingest(w, upload, source_uri=URI, **over)


def _artifact(w: World, job_id: str) -> Artifact:
    job = w.job(job_id)
    assert job is not None
    return parse_artifact(w.originals[job["artifact_sha256"]], fmt="transcript", max_bytes=1 << 20)


def _order(w: World) -> list[str]:
    return [e for e in w.log if e in ("document", "turn_map", "after_publish")]


def test_the_server_converts_the_file_and_publishes_it_as_a_meeting_transcript(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    job_id = _job(world)
    assert json.loads(world.job(job_id)["options"])["format"] == "transcript"  # type: ignore[index]
    assert _run(world, job_id) == "ready"
    (doc,) = world.documents
    assert doc["content"] == TEXT == ingest_run.render_text(_artifact(world, job_id)).content
    # The file's own title, since the ingest named none; the meeting's start as its date.
    assert doc["title"] == "Pricing review"
    metadata = json.loads(doc["metadata"])
    assert metadata["ingested_format"] == "transcript"
    assert metadata["source_modified_at"].startswith("2026-11-03T14:00:00")
    # Chunked as a Zoom recording's text: each chunk records where it starts.
    for c in world.chunks:
        start = json.loads(c["chunk_metadata"])["char_start"]
        assert TEXT[start:].startswith(c["content"])
    assert json.loads(world.chunks[0]["chunk_metadata"])["char_start"] == TEXT.index("Ana Ruiz:")
    job = world.job(job_id)
    assert job is not None
    assert (job["format"], job["title"], json.loads(job["coverage"])["unit"]) == (
        "transcript",
        "Pricing review",
        "turns",
    )
    tm = maps.written[(URI, doc["revision"])]
    assert [TEXT[a:b] for a, b, _, _ in tm.low_confidence] == ["Friday."]
    assert [t.speaker for t in tm.turns] == ["Ana Ruiz", "Ben"]


def test_the_threshold_set_when_the_job_runs_marks_the_words(
    world: World,  # noqa: F811
    maps: Maps,
    settings_override: Any,
) -> None:
    job_id = _job(world)
    settings_override(knowledge_transcript_low_confidence=0.95)
    assert _run(world, job_id) == "ready"
    tm = maps.written[(URI, world.documents[0]["revision"])]
    # Each of Ana's words and Ben's turn, all scored below 0.95; one span per run of words.
    assert [TEXT[a:b] for a, b, _, _ in tm.low_confidence] == [
        "We ship on Friday.",
        "Fine by me.",
    ]


def test_a_title_given_with_the_ingest_wins_over_the_files(world: World, maps: Maps) -> None:  # noqa: F811
    assert _run(world, _job(world, title="Q4 pricing")) == "ready"
    assert world.documents[0]["title"] == "Q4 pricing"


def test_the_map_is_written_after_the_row_and_before_its_effects(world: World, maps: Maps) -> None:  # noqa: F811
    assert _run(world, _job(world)) == "ready"
    assert _order(world) == ["document", "turn_map", "after_publish"]
    assert maps.attempts == 1


def test_a_row_owed_to_clickhouse_gets_its_map_and_no_effects_yet(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def pending(row: dict[str, Any], **_: Any) -> None:
        world.documents.append(dict(row))
        world.log.append("document")
        raise PublicationPending

    monkeypatch.setattr(documents_repo, "insert_one", pending)
    assert _run(world, _job(world)) == "ready"
    assert _order(world) == ["document", "turn_map"]


def test_a_row_whose_older_chunks_stay_gets_its_map_and_effects_then_finishes(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    world.fail_retire_older = BackendUnavailableError("retire refused", operation="mutation")
    assert _run(world, _job(world)) == "ready"
    assert _order(world) == ["document", "turn_map", "after_publish"]
    # The finishing step finds the map in and writes none again.
    assert maps.attempts == 1 and maps.reads_sequential == [True]


def test_a_failed_map_write_never_skips_the_effects_and_is_written_by_the_next_step(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    maps.fail = 1
    job_id = _job(world)
    assert _run(world, job_id) == "ready"
    assert _order(world) == ["document", "after_publish", "turn_map"]
    (doc,) = world.documents
    assert maps.written[(URI, doc["revision"])].time_precision == "turn"
    # The check and the head read under one sequential block.
    assert maps.reads_sequential == [True]


def test_transient_map_failures_wait_and_spend_one_attempt_each(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = datetime(2026, 11, 3, 15, 0)
    monkeypatch.setattr(ingest_run, "_now", lambda: clock)
    # The publish's own write, then three of the finishing step's.
    maps.fail = 4
    job_id = _job(world)
    seen = []
    for _ in range(3):
        assert _run(world, job_id) == "pending"
        job = world.job(job_id)
        assert job is not None
        seen.append((job["attempts"], job["next_attempt_at"] - clock, job["error_code"]))
        # Published and served while it waits: no chunk retired.
        assert job["revision"] == world.documents[0]["revision"] and not world.retired
    assert seen == [
        (1, timedelta(seconds=5), "turn_map_retrying"),
        (2, timedelta(seconds=10), "turn_map_retrying"),
        (3, timedelta(seconds=20), "turn_map_retrying"),
    ]
    assert _run(world, job_id) == "ready"
    assert world.job(job_id)["error_code"] == ""  # type: ignore[index]
    assert len(world.documents) == 1 and maps.written


def test_a_published_job_waiting_for_its_map_reads_as_served_and_cannot_be_cancelled(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    maps.fail = 2
    job_id = _job(world)
    assert _run(world, job_id) == "pending"
    ask = KnowledgeIngestStatusInput(org="o", namespace="ns", ingestion_id=job_id)
    status = asyncio.run(ingest.handle_knowledge_ingest_status(ask))
    assert (status.state, status.error_code, status.retrieval, status.revision) == (
        "pending",
        "turn_map_retrying",
        "ready",
        1,
    )
    cancel = KnowledgeIngestCancelInput(org="o", namespace="ns", ingestion_id=job_id)
    out = asyncio.run(ingest.handle_knowledge_ingest_cancel(cancel))
    assert (out.state, out.cancelled) == ("pending", False)
    assert world.cancels == []
    assert _run(world, job_id) == "ready"


def test_a_cancel_that_meets_the_job_published_and_waiting_cancels_nothing(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    maps.fail = 2
    job_id = _job(world)
    assert _run(world, job_id) == "pending"
    waiting = world.job(job_id)
    assert waiting is not None
    # Still running at the cancel's first read; published and waiting at its second.
    reads = iter([{**waiting, "state": "processing", "error_code": ""}, waiting])

    async def get(org: str, ns: str, ingestion_id: str) -> dict[str, Any]:
        return next(reads)

    monkeypatch.setattr(ingest_jobs, "get", get)
    cancel = KnowledgeIngestCancelInput(org="o", namespace="ns", ingestion_id=job_id)
    out = asyncio.run(ingest.handle_knowledge_ingest_cancel(cancel))
    assert (out.found, out.state, out.cancelled) == (True, "pending", False)
    # The cancel recorded meanwhile does not take the publish back.
    assert world.cancels and _run(world, job_id) == "ready"


def test_a_waiting_job_whose_document_row_a_later_write_folded_away_publishes_nothing(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    maps.fail = 2
    job_id = _job(world)
    assert _run(world, job_id) == "pending"
    (published,) = world.documents
    # A text write of the source (its row names no job) landed while the job waited, and
    # a merge folded the job's row into it: no document row names the job now.
    later = {**published, "version": published["version"] + 1, "ingestion_id": ""}
    later |= {"revision": published["revision"] + 1, "content": "Edited by hand."}
    world.documents[:] = [later]

    async def rerun(*a: Any, **k: Any) -> str:
        raise AssertionError("a published job is never run again")

    monkeypatch.setattr(ingest_run, "run", rerun)
    assert _run(world, job_id) == "ready"
    job = world.job(job_id)
    assert job is not None
    assert (job["revision"], job["error_code"]) == (published["revision"], "")
    assert world.documents == [later] and world.retired == [] and maps.written == {}


def test_past_its_attempts_the_job_ends_ready_without_its_map(
    world: World,  # noqa: F811
    maps: Maps,
    settings_override: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings_override(knowledge_ingest_max_attempts=2)
    maps.fail = 100
    job_id = _job(world)
    assert _run(world, job_id) == "pending"
    with caplog.at_level(logging.WARNING, logger=ingest_run.log.name):
        assert _run(world, job_id) == "ready"
    assert maps.written == {}
    assert "turn_map_retries_exhausted" in caplog.text
    assert world.documents[0]["content"] == TEXT


def test_a_conversion_that_fails_on_the_retry_ends_the_job_without_a_map(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    maps.fail = 1

    async def broken(job: dict[str, Any]) -> Any:
        raise ValueError("cannot convert")

    monkeypatch.setattr(ingest_run, "_convert_original", broken)
    job_id = _job(world)
    with caplog.at_level(logging.WARNING, logger=ingest_run.log.name):
        assert _run(world, job_id) == "ready"
    assert maps.written == {}
    assert caplog.text.count("published without its turn map: turn_map_failed: ValueError") == 1


def test_a_conversion_that_no_longer_gives_the_stored_text_maps_only_its_sections(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    maps.fail = 1
    real = ingest_run._convert_original

    async def other_text(job: dict[str, Any]) -> Any:
        c, title = await real(job)
        return transcript_upload.Converted(c.text + " more", c.turn_map, c.turns, c.blank), title

    monkeypatch.setattr(ingest_run, "_convert_original", other_text)
    assert _run(world, _job(world)) == "ready"
    (tm,) = maps.written.values()
    assert (tm.time_precision, tm.turns, tm.low_confidence) == ("section", (), ())


def test_a_map_already_in_or_a_moved_head_writes_nothing(world: World, maps: Maps) -> None:  # noqa: F811
    job_id = _job(world)
    assert _run(world, job_id) == "ready"
    job = world.job(job_id)
    assert job is not None
    assert asyncio.run(ingest_run._map_published(job, 1, counted=True)) is None
    assert asyncio.run(ingest_run._map_published(job, 7, counted=True)) is None
    assert maps.attempts == 1


def test_a_vtt_job_queued_without_a_format_converts_by_its_name(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    vtt = b"WEBVTT\n\n1\n00:00:05.000 --> 00:00:09.000\nAna: We ship on Friday.\n\n2\n00:00:09.000 --> 00:00:10.000\n<v Ben></v>\n"
    job_id = _job(world, vtt, filename="standup.vtt")
    # As an older build queues it: no format in its options.
    world.job(job_id)["options"] = json.dumps({"format": ""})  # type: ignore[index]
    maps.fail = 1
    assert _run(world, job_id) == "ready"
    job = world.job(job_id)
    assert job is not None and job["format"] == "transcript"
    assert list(job["warnings"]) == ["1 blank turn dropped"]
    (tm,) = maps.written.values()
    assert [t.speaker for t in tm.turns] == ["Ana"]
    assert not tm.confidence_available
    assert world.documents[0]["title"] == "standup.vtt"


def test_a_job_of_another_format_has_no_map_step(
    world: World,  # noqa: F811
    maps: Maps,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*a: Any, **k: Any) -> Any:
        raise AssertionError("no map step for a document that is no transcript")

    monkeypatch.setattr(ingest_run, "_map_published", never)
    monkeypatch.setattr(ingest_run, "extract", extractors.extract)
    world.fail_retire_older = BackendUnavailableError("retire refused", operation="mutation")
    assert _run(world, _ingest(world, _upload(world))) == "ready"
    assert maps.attempts == 0


def test_blank_turns_are_a_warning_and_the_coverage_stays_complete(
    world: World,  # noqa: F811
    maps: Maps,
) -> None:
    turns = [*TRANSCRIPT["turns"], {"speaker": "Ben", "start": 765, "end": 766, "text": " "}]  # type: ignore[misc]
    turns += [
        {"speaker": "Ana Ruiz", "start": 766, "end": 767, "text": "Bye."},
        {"start": 767, "end": 768, "text": ""},
    ]
    job_id = _job(world, json.dumps({**TRANSCRIPT, "turns": turns}).encode())
    assert _run(world, job_id) == "ready"
    job = world.job(job_id)
    assert job is not None
    coverage = json.loads(job["coverage"])
    assert (coverage["total"], coverage["extracted"], coverage.get("complete", True)) == (
        3,
        3,
        True,
    )
    assert list(job["warnings"]) == ["2 blank turns dropped"]


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (
            json.dumps({"turns": [{"start": 0, "end": 7_200_000, "text": "x"}]}).encode(),
            "transcript_invalid",
        ),
        (b"not json", "transcript_invalid"),
        (json.dumps({"turns": [{"start": 0, "end": 1, "text": " "}]}).encode(), "no_text"),
    ],
)
def test_a_file_that_breaks_the_format_fails_naming_the_field(
    world: World,  # noqa: F811
    maps: Maps,
    data: bytes,
    code: str,
) -> None:
    job_id = _job(world, data)
    assert _run(world, job_id) == "failed"
    job = world.job(job_id)
    assert job is not None and job["error_code"] == code
    if data.startswith(b"{") and code == "transcript_invalid":
        assert job["error_message"].startswith("turns[0].end: ")
    assert world.documents == [] and maps.written == {}


def test_the_formats_list_a_transcript_as_read_by_the_server(world: World) -> None:  # noqa: F811
    out = asyncio.run(
        ingest.handle_knowledge_formats(KnowledgeFormatsInput(org="o", namespace="ns"))
    )
    (transcript,) = [f for f in out.formats if f.format == "transcript"]
    assert (transcript.extensions, transcript.media_types, transcript.available) == (
        ["transcript.json", "vtt"],
        ["text/vtt"],
        True,
    )
    assert [f.format for f in out.formats] == sorted(f.format for f in out.formats)


def test_an_ingest_names_a_transcript_by_the_uploads_name(world: World) -> None:  # noqa: F811
    for name, expected in (
        ("call.vtt", "transcript"),
        ("call.transcript.json", "transcript"),
        ("a.sql", ""),
    ):
        job_id = _ingest(world, _upload(world, filename=name), source_uri=f"u/{name}")
        assert json.loads(world.job(job_id)["options"])["format"] == expected  # type: ignore[index]
    # A declared format is the caller's.
    job_id = _ingest(
        world, _upload(world, filename="c.vtt"), source_uri="u/c", options={"format": "text"}
    )
    assert json.loads(world.job(job_id)["options"])["format"] == "text"  # type: ignore[index]
