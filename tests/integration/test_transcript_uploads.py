"""Transcript uploads on the real schema: a `.transcript.json` file uploaded over HTTP and
ingested (the job run in this process, as a worker pass runs it) keeps a turn map whose
low-confidence spans cover the words scored below the threshold and no others; a search
hit serves them at offsets in its own content, `context.pack` prints the passage as
stored with the words on a line of their own, and a quote copied from the passage is
found (AC-T6). A synced Zoom recording's hit says it has no confidence. A `.vtt` upload
stores the text and turns the same file gets synced from Zoom (AC-T7). Each speech-to-text
output of tests/fixtures/transcripts/, converted by its recipe in the guide, stores the
text, turns and low-confidence spans its conversion gives; a meeting of two and a half
hours stores a section per five minutes and every turn and span, and its measures print.

A defect these fail on: a span over a word scored above the threshold, a span counted in
the document's text but served on a hit's content, a pack that changes the passage or
prints the words inside it, a VTT read differently from Zoom's, a column the table
refuses for an upload's map, and a long meeting's turns or spans cut short.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
import pytest

from server.knowledge.app import ingest_run
from server.knowledge.domain import transcript_upload
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.transcripts import parse_vtt, recording_turn_map
from server.knowledge.store import discussion_turns, ingestions
from server.settings import settings
from tests.fixtures import transcript_files
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration.test_discussion_turns import _listed, _write_recording

pytestmark = pytest.mark.usefixtures("ch_target_required")

LOW = {"Friday", "eighteen"}
TRANSCRIPT = {
    "title": "Pricing review",
    "started_at": "2026-11-03T14:00:00Z",
    "recording_link": "https://meet.example.com/rec/abc?pwd=secret",
    "participants": [{"name": "Ana Ruiz", "email": "ana@example.com"}],
    "turns": [
        {
            "speaker": "Ana Ruiz",
            "speaker_email": "ana@example.com",
            "start": 754.0,
            "end": 760.0,
            "text": "The quarterly zeppelin pricing ships on Friday at eighteen percent.",
            "words": [
                {"text": w, "start": 754.0 + 0.4 * i, "confidence": 0.3 if w in LOW else 0.9}
                for i, w in enumerate(
                    "The quarterly zeppelin pricing ships on Friday at eighteen percent.".split()
                )
            ],
        },
        {"speaker": "Ben", "start": 760.0, "end": 765.0, "text": "Fine by me.", "confidence": 0.9},
    ],
}

VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
<v Ana Ruiz>We keep the zeppelin cache for one more quarter.</v>

2
00:00:04.000 --> 00:00:06.000
<v Ben>Agreed.</v>
"""


async def _work(org: str, ns: str, ingestion_id: str) -> str | None:
    """Run the job as a worker pass that took it does, in this process."""
    job = await ingestions.get_ingestion(org, ns, ingestion_id)
    assert job is not None, ingestion_id
    return await ingest_run.take_and_run(job)


def _post(c: httpx.Client, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _ingest(c: httpx.Client, org: str, ns: str, data: bytes, filename: str, uri: str) -> None:
    up = c.post(
        "/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        content=data,
    )
    assert up.status_code == 201, up.text
    assert up.json()["format"] == "transcript"
    at = {"org": org, "namespace": ns}
    job = _post(
        c, "knowledge.ingest", {**at, "upload_id": up.json()["upload_id"], "source_uri": uri}
    )
    assert run(lambda: _work(org, ns, job["ingestion_id"])) == "ready"
    status = _post(c, "knowledge.ingest_status", {**at, "ingestion_id": job["ingestion_id"]})
    assert (status["state"], status["format"], status["retrieval"]) == (
        "ready",
        "transcript",
        "ready",
    )


def _stored(org: str, ns: str, uri: str, revision: int) -> TurnMap:
    key = (ns, uri, revision)
    return run(lambda: discussion_turns.turn_maps_many(org, [key]))[key]


def _client(url: str, token: str) -> httpx.Client:
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=120)


def test_an_uploaded_transcript_reports_its_low_confidence_words_beside_the_text(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns, uri = unique_org("transcript-up"), f"tu-{uuid.uuid4().hex[:8]}", "uploads/pricing"
    at = {"org": org, "namespace": ns}
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        _ingest(c, org, ns, json.dumps(TRANSCRIPT).encode(), "pricing.transcript.json", uri)
        doc = _post(c, "knowledge.get", {**at, "source_uri": uri})
        assert doc["title"] == "Pricing review"
        text = doc["content"]

        stored = _stored(org, ns, uri, doc["revision"])
        assert sorted(text[a:b] for a, b, _, _ in stored.low_confidence) == ["Friday", "eighteen"]
        assert stored.confidence_available
        assert stored.recording_link == "https://meet.example.com/rec/abc"
        assert [s for _, _, s, _ in stored.low_confidence] == [0.3, 0.3]

        body = {**at, "query": "zeppelin pricing friday", "top_k": 5}
        [hit] = [h for h in _post(c, "knowledge.search", body)["results"] if h["source_uri"] == uri]
        spans = hit["discussion"]["low_confidence_spans"]
        assert sorted(hit["content"][s["char_start"] : s["char_end"]] for s in spans) == [
            "Friday",
            "eighteen",
        ]
        assert {s["offset_ms"] for s in spans} == {756_400, 757_200}
        assert hit["discussion"]["turns"][0]["asr_confidence"] == pytest.approx(
            (0.3 * 2 + 0.9 * 8) / 10, abs=1e-6
        )

        pack = _post(
            c,
            "context.pack",
            {**at, "agent": "a", "query": "zeppelin pricing friday", "include_knowledge": True},
        )
        rendered = pack["rendered"]
        passage = "Ana Ruiz: The quarterly zeppelin pricing ships on Friday at eighteen percent."
        assert passage in text and passage in rendered
        [unsure] = [line for line in rendered.splitlines() if "Low-confidence words" in line]
        assert unsure.strip() == (
            "Low-confidence words, check the recording: Friday at 12:36 into the recording,"
            " eighteen at 12:37 into the recording"
        )

        check = {"citations": [{"ref": {"key": uri, "version": doc["revision"]}, "quote": passage}]}
        [answer] = _post(c, "knowledge.citations.check", {**at, **check})["citations"]
        assert answer["verdict"] == "found"


def test_a_zoom_hit_says_it_has_no_confidence(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns = unique_org("transcript-zoom"), f"tz-{uuid.uuid4().hex[:8]}"
    f = _listed(uuid.uuid4().hex[:10])
    run(lambda: _write_recording(org, ns, f))
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        body = {"org": org, "namespace": ns, "query": "point of the review", "top_k": 3}
        hits = _post(c, "knowledge.search", body)["results"]
    assert hits
    for h in hits:
        assert h["discussion"]["confidence_available"] is False
        assert h["discussion"]["low_confidence_spans"] == []


def test_a_vtt_upload_reads_as_the_same_file_synced_from_zoom(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns, uri = unique_org("transcript-vtt"), f"tv-{uuid.uuid4().hex[:8]}", "uploads/cache.vtt"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        _ingest(c, org, ns, VTT.encode(), "cache.vtt", uri)
        doc = _post(c, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    text, synced = recording_turn_map(parse_vtt(VTT), recording_start=None, item_time=None)
    assert doc["content"] == text
    stored = _stored(org, ns, uri, doc["revision"])
    assert stored.turns == synced.turns
    assert (stored.time_precision, stored.confidence_available) == ("turn", False)


def _scores_apart(turn_map: TurnMap) -> tuple[list[Any], list[Any], list[float]]:
    """The map's turns and spans without their scores, and the scores, which the table
    keeps as Float32: NaN for a turn with none."""
    turns = [replace(t, asr_confidence=None) for t in turn_map.turns]
    spans = [(a, b, at) for a, b, _, at in turn_map.low_confidence]
    scores = [math.nan if t.asr_confidence is None else t.asr_confidence for t in turn_map.turns]
    return turns, spans, [*scores, *(score for _, _, score, _ in turn_map.low_confidence)]


@pytest.mark.parametrize("name", transcript_files.OUTPUTS)
def test_a_speech_to_text_output_uploads_as_its_conversion_reads(
    control_plane_url: str, mint_test_token: Callable[..., str], name: str
) -> None:
    filename, data = transcript_files.upload(name)
    threshold = settings.knowledge_transcript_low_confidence
    converted, _ = transcript_upload.convert(
        data, name=filename, media_type="", threshold=threshold
    )
    org, ns, uri = unique_org("transcript-stt"), f"ts-{uuid.uuid4().hex[:8]}", f"uploads/{name}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        _ingest(c, org, ns, data, filename, uri)
        doc = _post(c, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    assert doc["content"] == converted.text
    stored = _stored(org, ns, uri, doc["revision"])
    turns, spans, scores = _scores_apart(stored)
    want_turns, want_spans, want_scores = _scores_apart(converted.turn_map)
    assert (turns, spans) == (want_turns, want_spans)
    assert scores == pytest.approx(want_scores, rel=1e-6, nan_ok=True)
    assert stored.confidence_available == converted.turn_map.confidence_available


LONG_SECONDS = 9_000  # two and a half hours
TURN_SECONDS = 8
SPEAKERS = ("Ana Ruiz", "Ben Ode", "Chen Li", "Dara Moss")
VOCABULARY = "the plan ships after we check the budget numbers with each team and agree on dates"


def _long_meeting() -> dict[str, Any]:
    """A turn every eight seconds, the speakers in turn, twenty words each, every 50th word
    scored 0.3 and the others 0.9."""
    vocabulary = VOCABULARY.split()
    turns = []
    for i in range(LONG_SECONDS // TURN_SECONDS):
        start = float(i * TURN_SECONDS)
        said = [f"point{i}", *(vocabulary[(i + j) % len(vocabulary)] for j in range(19))]
        turns.append(
            {
                "speaker": SPEAKERS[i % len(SPEAKERS)],
                "start": start,
                "end": start + TURN_SECONDS - 0.5,
                "text": " ".join(said),
                "words": [
                    {
                        "text": w,
                        "start": start + j * 0.375,
                        "confidence": 0.3 if (i * len(said) + j) % 50 == 0 else 0.9,
                    }
                    for j, w in enumerate(said)
                ],
            }
        )
    return {"title": "Planning day", "turns": turns}


@pytest.mark.slow
def test_a_meeting_of_two_and_a_half_hours_keeps_every_section_turn_and_span(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    meeting = _long_meeting()
    low = [w["text"] for t in meeting["turns"] for w in t["words"] if w["confidence"] < 0.6]
    org, ns, uri = unique_org("transcript-long"), f"tl-{uuid.uuid4().hex[:8]}", "uploads/day"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        began = time.monotonic()
        _ingest(c, org, ns, json.dumps(meeting).encode(), "day.transcript.json", uri)
        ingest_s = time.monotonic() - began
        doc = _post(c, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    text = doc["content"]
    # A section starts at the first turn five minutes or more after its own first turn's
    # start: every 304 seconds here.
    sections = [line for line in text.split("\n") if line.startswith("# ")]
    assert len(sections) == 30
    stored = _stored(org, ns, uri, doc["revision"])
    assert len(stored.turns) == len(meeting["turns"])
    assert [t.speaker for t in stored.turns[:5]] == [*SPEAKERS, SPEAKERS[0]]
    assert stored.turns[-1].offset_end_ms == 8_999_500
    assert [text[a:b] for a, b, _, _ in stored.low_confidence] == low
    [[row_bytes]] = ch_client.query(
        "SELECT byteSize(*) FROM loom.discussion_turns FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org, "ns": ns, "uri": uri},
    ).result_rows
    print(
        f"{LONG_SECONDS / 3600:g} h: {len(text):,} chars, {len(sections)} sections, "
        f"{len(stored.turns):,} turns, {len(low):,} spans, turn map row {row_bytes:,} bytes, "
        f"upload and ingest {ingest_s:.1f} s"
    )
    # The map holds speakers, offsets and scores, never the text: 83 bytes a turn here.
    assert row_bytes < 150 * len(stored.turns)
    # Seconds on the fake embedder; a minute is a pass that grows faster than the meeting.
    assert ingest_s < 60
