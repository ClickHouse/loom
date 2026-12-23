"""A `recording` source with `summaries` on: the store's summary of each meeting is copied
beside its transcript as a derived, machine-authored document, is never mined, and retires
with its transcript; a meeting the summary listing names with no cloud recording is read
from its meeting transcript first. Over the in-memory registry and documents of
test_knowledge_source_sync and the meeting stores of test_knowledge_source_recordings and
tests/fixtures/recording_store.py. Every summary here is invented."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.clients import recording
from server.core.datetimes import parse_iso_aware
from server.core.secrets_at_rest import seal
from server.knowledge.app import recording_summaries, source_sync
from server.knowledge.app.recording_summaries import summary_address, transcript_address
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.fixtures.recording_store import SCOPES, RecordingStore
from tests.unit.test_knowledge_source_recordings import (  # noqa: F401
    MEETING,
    ZOOM_KEY,
    ZOOM_SCOPES,
    _ago,
    _source,
    _Stores,
    _zoom_recording,
    stores,
)
from tests.unit.test_knowledge_source_sync import (  # noqa: F401
    NS,
    ORG,
    _detail,
    _World,
    world,
)

SUMMARY_SCOPE = "meeting:read:summary:admin"
MEETING_TRANSCRIPT_SCOPE = "cloud_recording:read:meeting_transcript:admin"
TRANSCRIPT = "https://api.zoom.us/v2/meetings/rec1/recordings"
SUMMARY = "https://api.zoom.us/v2/meetings/rec1/meeting_summary"
MARKDOWN = (
    "## Decisions\n\nThe index rebuild goes before the migration.\n\n"
    "## Next steps\n\nThe team drafts the rollout plan."
)
CHANGED = "2026-11-03T15:30:00Z"


def _summarised(stores: _Stores, **config: Any) -> KnowledgeSource:  # noqa: F811
    stores.scopes["zoom.us"] = f"{ZOOM_SCOPES} {SUMMARY_SCOPE}"
    src = _source("zoom", [MEETING], ZOOM_KEY)
    src.config.update({"summaries": True, **config})
    return src


def _summary(markdown: str = MARKDOWN, changed: str = CHANGED) -> dict[str, Any]:
    return {"summary_content": markdown, "summary_last_modified_time": changed}


def _asked(stores: _Stores, last: str) -> list[str]:  # noqa: F811
    return [r.url.path for r in stores.requests if r.url.path.endswith(f"/{last}")]


def _one_meeting(stores: _Stores, started: str) -> None:  # noqa: F811
    stores.instances = [{"uuid": "rec1", "start_time": started}]
    stores.recordings = {"rec1": {**_zoom_recording(), "topic": "Index review"}}
    stores.summaries = {"rec1": _summary()}


# the addresses


@pytest.mark.parametrize(
    ("transcript", "summary"),
    [
        (TRANSCRIPT, SUMMARY),
        (f"{TRANSCRIPT}#acme-mirror", f"{SUMMARY}#acme-mirror"),
        (
            "https://api.zoom.us/v2/meetings/%252Fab%252F%252Fc%253D%253D/recordings",
            "https://api.zoom.us/v2/meetings/%252Fab%252F%252Fc%253D%253D/meeting_summary",
        ),
    ],
)
def test_a_summary_s_address_and_its_transcript_s_map_to_each_other(
    transcript: str, summary: str
) -> None:
    assert summary_address(transcript) == summary
    assert transcript_address(summary) == transcript
    assert summary_address(summary) is None and transcript_address(transcript) is None
    assert summary_address("https://api.zoom.us/v2/meetings/rec1") is None


def test_a_long_summary_is_cut_at_a_paragraph_and_its_revision_is_to_the_second() -> None:
    first = "a" * (recording_summaries.SUMMARY_CHARS - 10)
    assert recording_summaries.clean(f"  {first}\n\n{'b' * 50} ") == first
    assert len(recording_summaries.clean("c" * (recording_summaries.SUMMARY_CHARS + 5))) == (
        recording_summaries.SUMMARY_CHARS
    )
    at = parse_iso_aware("2026-11-03T15:30:00.250Z")
    assert at is not None
    assert recording_summaries.summary_revision(at) == "2026-11-03T15:30:00+00:00"


# the copy


def test_a_summary_is_written_beside_its_transcript_as_a_derived_machine_copy(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    world.sources = [_summarised(stores)]
    started = _ago(5)
    _one_meeting(stores, started)
    asyncio.run(source_sync.run_sync())
    assert [i.source_uri for i, _ in world.upserts] == [TRANSCRIPT, SUMMARY]
    inp = world.upserts[1][0]
    assert inp.content == MARKDOWN
    assert inp.source_class == "derived"
    assert [(d.source_uri, d.revision) for d in inp.derived_from] == [(TRANSCRIPT, 1)]
    assert world.docs[SUMMARY]["author_kind"] == "bot"
    assert world.docs[TRANSCRIPT]["author_kind"] == ""
    assert inp.metadata["ingested_format"] == "meeting_summary"
    assert inp.metadata["source_transcript_uri"] == TRANSCRIPT
    assert inp.metadata["source_meeting_id"] == MEETING
    assert inp.metadata["source_revision"] == "2026-11-03T15:30:00+00:00"
    assert inp.title == f"Summary: Index review · {started[:10]} {started[11:16]} UTC"
    assert "source:calls" in inp.tags
    detail = _detail(world, "calls")
    assert (detail["summaries_written"], detail["summary_gone"], detail["summary_withheld"]) == (
        1,
        0,
        0,
    )
    # An unchanged meeting asks for its summary again on no later turn, full or not.
    stores.requests.clear()
    world.upserts.clear()
    asyncio.run(source_sync.run_sync())
    asyncio.run(source_sync.run_sync(full=True))
    assert world.upserts == [] and _asked(stores, "meeting_summary") == []


def test_the_summary_is_never_mined_and_the_transcript_is(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    world.sources = [_summarised(stores)]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    assert [uri for uri, *_ in world.mined] == [TRANSCRIPT]


def test_without_summaries_no_summary_is_asked_for(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    src = _summarised(stores)
    src.config.pop("summaries")
    world.sources = [src]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    asyncio.run(source_sync.run_sync(full=True))
    assert list(world.docs) == [TRANSCRIPT]
    assert _asked(stores, "meeting_summary") == []


def test_a_summary_the_store_does_not_have_is_counted_gone_and_a_stored_one_stays(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    world.sources = [_summarised(stores)]
    started = _ago(5)
    _one_meeting(stores, started)
    stores.summaries = {}
    asyncio.run(source_sync.run_sync())
    assert list(world.docs) == [TRANSCRIPT]
    assert _detail(world, "calls")["summary_gone"] == 1
    # Written once the store has it, on the next full turn, titled by the stored map's
    # topic as a summary written with its transcript is.
    stores.summaries = {"rec1": _summary()}
    asyncio.run(source_sync.run_sync(full=True))
    assert sorted(world.docs) == [SUMMARY, TRANSCRIPT]
    assert (
        world.upserts[-1][0].title == f"Summary: Index review · {started[:10]} {started[11:16]} UTC"
    )
    # A changed transcript asks again; the store's 404 keeps the stored summary.
    stores.summaries = {}
    stores.recordings["rec1"]["recording_files"][1]["recording_end"] = _ago(1)
    world.docs[TRANSCRIPT]["metadata"]["source_revision"] = "an older revision"
    asyncio.run(source_sync.run_sync(full=True))
    assert _detail(world, "calls")["summary_gone"] == 1
    assert world.docs[SUMMARY]["content"] == MARKDOWN


def test_a_rate_limited_summary_read_fails_the_turn_and_keeps_the_transcript(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.sources = [_summarised(stores)]
    _one_meeting(stores, _ago(5))

    async def limited(token: str, uuid: str) -> None:
        raise recording.RateLimited("meeting summary", status=429)

    monkeypatch.setattr(recording, "summary", limited)
    asyncio.run(source_sync.run_sync())
    assert list(world.docs) == [TRANSCRIPT]
    assert _detail(world, "calls")["status"] == "rate_limited"


def test_a_summary_whose_transcript_a_person_deleted_retires_at_the_next_turn(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    world.sources = [_summarised(stores)]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    assert sorted(world.docs) == [SUMMARY, TRANSCRIPT]
    del world.docs[TRANSCRIPT]  # a person's knowledge.delete
    stores.instances = []
    result = asyncio.run(source_sync.run_sync())
    assert list(world.docs) == []
    assert result.removed == 1


def test_a_source_with_summaries_off_retires_an_orphan_on_a_full_turn_alone(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _summarised(stores)
    world.sources = [src]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    sweeps: list[str] = []
    orphans = source_sync.store.summary_orphans

    async def counted(org: str, ns: str, tag: str, *, limit: int) -> list[str]:
        sweeps.append(tag)
        return await orphans(org, ns, tag, limit=limit)

    monkeypatch.setattr(source_sync.store, "summary_orphans", counted)
    src.config.pop("summaries")
    del world.docs[TRANSCRIPT]  # a person's knowledge.delete
    stores.instances = []
    asyncio.run(source_sync.run_sync())
    assert sweeps == [] and list(world.docs) == [SUMMARY]
    asyncio.run(source_sync.run_sync(full=True))
    assert sweeps == ["source:calls"] and list(world.docs) == []


def test_a_new_summary_waits_for_room_under_the_source_s_bound(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 1)
    world.sources = [_summarised(stores)]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    assert list(world.docs) == [TRANSCRIPT] and _asked(stores, "meeting_summary") == []
    assert _detail(world, "calls")["error"].startswith("too_many_documents: 1 new files past 1")
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    asyncio.run(source_sync.run_sync(full=True))
    assert sorted(world.docs) == [SUMMARY, TRANSCRIPT]


def test_a_full_turn_that_reads_a_meeting_transcript_again_asks_for_its_summary_once(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    src = _summarised(stores)
    stores.scopes["zoom.us"] += f" {MEETING_TRANSCRIPT_SCOPE}"
    world.sources = [src]
    started = _ago(5)
    stores.instances = [{"uuid": "rec1", "start_time": started}]
    stores.meeting_transcripts = {
        "rec1": {
            "can_download": True,
            "download_url": "https://files.zoom.us/rec/download/mt-rec1",
            "transcript_created_time": _ago(4),
        }
    }
    asyncio.run(source_sync.run_sync())
    assert world.docs[TRANSCRIPT]["metadata"]["source_revision"] == f"{started}#meeting"
    assert _detail(world, "calls")["summary_gone"] == 1
    stores.requests.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert _asked(stores, "meeting_summary") == ["/v2/meetings/rec1/meeting_summary"]
    assert _detail(world, "calls")["summary_gone"] == 1


def test_a_token_without_the_summary_scope_asks_for_no_summary(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
) -> None:
    src = _summarised(stores)
    stores.scopes["zoom.us"] = ZOOM_SCOPES
    world.sources = [src]
    _one_meeting(stores, _ago(5))
    asyncio.run(source_sync.run_sync())
    asyncio.run(source_sync.run_sync(full=True))
    assert list(world.docs) == [TRANSCRIPT] and _asked(stores, "meeting_summary") == []
    assert {"feature": "summaries", "scope": SUMMARY_SCOPE} in _detail(world, "calls")[
        "missing_scopes"
    ]


# a summary listing of a meeting with no cloud recording


ADA = "ada@example.com"


@pytest.fixture
def store(world: _World, monkeypatch: pytest.MonkeyPatch) -> RecordingStore:  # noqa: F811
    s = RecordingStore()
    s.scopes = (
        f"{s.scopes} {MEETING_TRANSCRIPT_SCOPE} {SUMMARY_SCOPE} meeting:read:list_summaries:admin"
    )
    s.add_user("u-ada", ADA)
    client = httpx.AsyncClient(transport=httpx.MockTransport(s.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    return s


def _scoped(**config: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="team-calls",
        kind="recording",
        source_id="id-team-calls",
        config={"provider": "zoom", "scope": "users", "users": [ADA], "summaries": True} | config,
        credential_enc=seal("knowledge_sources.credential", ZOOM_KEY),
    )


def test_a_summary_listed_meeting_with_no_recording_writes_its_transcript_then_its_summary(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped()]
    started = _ago(30)
    store.add_summary(ADA, "mt1", started, MARKDOWN, topic="Index review")
    store.meeting_transcripts["mt1"] = store.ready("mt1", _ago(29))
    asyncio.run(source_sync.run_sync())
    transcript = "https://api.zoom.us/v2/meetings/mt1/recordings"
    summary = "https://api.zoom.us/v2/meetings/mt1/meeting_summary"
    assert [i.source_uri for i, _ in world.upserts] == [transcript, summary]
    assert world.docs[transcript]["metadata"]["source_revision"] == f"{started}#meeting"
    assert world.docs[summary]["metadata"]["source_transcript_uri"] == transcript
    assert store.asked("transcript") == ["mt1"] and store.asked("meeting_summary") == ["mt1"]
    assert store.summary_listings() == [ADA]
    # A quiet turn lists the summary at its revision and asks for nothing more.
    store.requests.clear()
    world.upserts.clear()
    asyncio.run(source_sync.run_sync())
    assert world.upserts == []
    assert store.asked("transcript") == [] and store.asked("meeting_summary") == []
    # A changed summary is read again.
    edited = _ago(1)
    store.summaries["mt1"] |= {
        "summary_content": "## Decisions\n\nThe rollout waits.",
        "summary_last_modified_time": edited,
    }
    store.summary_rows[ADA][0]["summary_last_modified_time"] = edited
    asyncio.run(source_sync.run_sync())
    assert [i.source_uri for i, _ in world.upserts] == [summary]
    assert world.docs[summary]["content"] == "## Decisions\n\nThe rollout waits."
    assert store.asked("transcript") == []


def test_a_users_scope_without_summaries_lists_none(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped(summaries=False)]
    store.add_meeting(ADA, store.meeting("m-1", _ago(30)))
    store.add_summary(ADA, "m-1", _ago(30), MARKDOWN)
    asyncio.run(source_sync.run_sync())
    assert store.summary_listings() == [] and store.asked("meeting_summary") == []
    assert list(world.docs) == ["https://api.zoom.us/v2/meetings/m-1/recordings"]


def test_a_scope_without_the_summaries_listing_scope_writes_transcripts_and_no_summary(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    store.scopes = f"{SCOPES} {MEETING_TRANSCRIPT_SCOPE} {SUMMARY_SCOPE}"
    world.sources = [_scoped()]
    store.add_meeting(ADA, store.meeting("m-1", _ago(30)))
    store.add_summary(ADA, "m-1", _ago(30), MARKDOWN)
    store.add_summary(ADA, "mt1", _ago(31), MARKDOWN)
    store.meeting_transcripts["mt1"] = store.ready("mt1", _ago(30))
    asyncio.run(source_sync.run_sync())
    assert list(world.docs) == ["https://api.zoom.us/v2/meetings/m-1/recordings"]
    assert store.summary_listings() == [] and store.asked("meeting_summary") == []
    assert _detail(world, "team-calls")["missing_scopes"] == [
        {"feature": "summaries", "scope": "meeting:read:list_summaries:admin"}
    ]


def test_a_refused_summaries_listing_keeps_the_person_s_recordings(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.sources = [_scoped()]
    store.add_meeting(ADA, store.meeting("m-1", _ago(30)))

    async def unknown(*_: Any, **__: Any) -> None:
        raise recording.UserGone()

    monkeypatch.setattr(recording, "user_summaries", unknown)
    asyncio.run(source_sync.run_sync())
    assert list(world.docs) == ["https://api.zoom.us/v2/meetings/m-1/recordings"]
    detail = _detail(world, "team-calls")
    assert detail["users_not_found"] == 0
    assert detail["error"] == "listing: incomplete result"


def test_a_meeting_only_summaries_name_is_listed_when_meeting_transcripts_are_read(
    world: _World,  # noqa: F811
    store: RecordingStore,
) -> None:
    world.sources = [_scoped(transcripts="cloud")]
    store.add_summary(ADA, "mt1", _ago(30), MARKDOWN)
    store.meeting_transcripts["mt1"] = store.ready("mt1", _ago(29))
    asyncio.run(source_sync.run_sync())
    assert world.docs == {} and store.asked("transcript") == []
    assert store.summary_listings() == [ADA]
    assert _detail(world, "team-calls")["documents_seen"] == 0


def test_the_summary_counts_are_sync_fields() -> None:
    from server.knowledge.domain.sources import SYNC_FIELDS

    for key in (*recording_summaries.COUNTS, "no_transcript"):
        assert SYNC_FIELDS[key] is int
    assert json.dumps(recording_summaries.COUNTS)
