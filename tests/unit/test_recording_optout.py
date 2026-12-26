"""A namespace's attribution opt-out list on a `recording` source's meeting transcripts
without a cloud recording, on meetings found by user and on summaries: a listed person's
turns read `Participant` with their words kept, their name and email nowhere in the
stored copy or its map, the list read once a turn, an unread list blocking the turn, and
a meeting that names them copied with no summary. Over the in-memory registry and
documents of test_knowledge_source_sync and the meeting stores of
test_knowledge_source_recordings and tests/fixtures/recording_store.py. Every person
here is invented."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.clients import recording
from server.core.secrets_at_rest import seal
from server.knowledge.app import attribution_optout, source_sync
from server.knowledge.domain.attribution_optout import OptOut, entry_of
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.transcripts import OPTED_OUT_LABEL
from tests.fixtures.recording_store import RecordingStore
from tests.unit.test_knowledge_source_recordings import (  # noqa: F401
    MEETING,
    PARTICIPANTS_SCOPE,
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

WHEN = datetime(2026, 11, 1, tzinfo=UTC)
SUMMARY_SCOPE = "meeting:read:summary:admin"
MEETING_TRANSCRIPT_SCOPE = "cloud_recording:read:meeting_transcript:admin"
# Ana Lima is on the list; Ben Ode is not.
COVERED_NAME, COVERED_EMAIL = "Ana Lima", "ana.lima@example.com"
PEOPLE = [
    {"id": "u1", "name": COVERED_NAME, "user_email": COVERED_EMAIL},
    {"id": "u2", "name": "Ben Ode", "user_email": "ben.ode@example.com"},
]


class _Lists:
    """The namespace's list with Ana on it (`listed`), or a read that fails; each read
    counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, unreadable: bool = False) -> None:
        self.reads = 0
        self.unreadable = unreadable
        self.listed = OptOut(
            ORG, (entry_of(ORG, f"{COVERED_NAME} <{COVERED_EMAIL}>", actor="", at=WHEN),)
        )

        async def read(org: str, ns: str) -> OptOut:
            self.reads += 1
            if self.unreadable:
                raise attribution_optout.OptOutUnreadable("RuntimeError")
            return self.listed

        monkeypatch.setattr(attribution_optout, "read", read)


def _listed_source(stores: _Stores, **config: Any) -> KnowledgeSource:  # noqa: F811
    stores.scopes["zoom.us"] = (
        f"{ZOOM_SCOPES} {PARTICIPANTS_SCOPE} {MEETING_TRANSCRIPT_SCOPE} {SUMMARY_SCOPE}"
    )
    src = _source("zoom", [MEETING], ZOOM_KEY)
    src.config.update(config)
    return src


def _meeting_transcript(stores: _Stores, uuid: str, started: str) -> None:  # noqa: F811
    stores.instances.append({"uuid": uuid, "start_time": started})
    stores.meeting_transcripts[uuid] = {
        "can_download": True,
        "download_url": f"https://files.zoom.us/rec/download/mt-{uuid}",
        "transcript_created_time": started,
    }
    stores.participants[uuid] = [PEOPLE]
    stores.summaries[uuid] = {"summary_content": "## Decisions\n\nKeep the hash join."}


def _no_trace_of_the_covered_person(doc: dict[str, Any], turn_map: Any) -> None:
    stored = f"{doc['content']} {doc['metadata']} {turn_map}"
    assert COVERED_NAME not in stored and COVERED_EMAIL not in stored
    assert "ana.lima" not in stored.lower()


def test_a_meeting_transcript_reads_a_listed_person_as_participant_with_their_words_kept(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)
    world.sources = [_listed_source(stores)]
    _meeting_transcript(stores, "rec1", _ago(5))
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/rec1/recordings"
    doc, tm = world.docs[uri], world.turn_maps[uri]
    assert doc["metadata"]["source_revision"].endswith("#meeting")
    _no_trace_of_the_covered_person(doc, tm)
    covered = [t for t in tm.turns if t.speaker == OPTED_OUT_LABEL]
    assert covered and all(t.speaker_ref == -1 for t in covered)
    # Their words stay; the other speaker keeps their name.
    assert "We keep the hash join." in doc["content"]
    assert "Ben Ode" in doc["content"]
    assert [p.name for p in tm.participants] == ["Ben Ode"]
    assert lists.reads == 1


def test_the_list_is_read_once_a_turn_and_a_meeting_naming_a_listed_person_has_no_summary(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)
    world.sources = [_listed_source(stores, summaries=True)]
    for n in range(3):
        _meeting_transcript(stores, f"rec{n}", _ago(5 + n))
    # One meeting's people are not on the list: its summary is copied.
    stores.participants["rec2"] = [PEOPLE[1:]]
    stores.files = {
        "https://files.zoom.us/rec/download/mt-rec2": (
            "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nBen Ode: The planner pass moves later.\n"
        )
    }
    asyncio.run(source_sync.run_sync())
    transcripts = [u for u in world.docs if u.endswith("/recordings")]
    assert len(transcripts) == 3
    assert [u for u in world.docs if u.endswith("/meeting_summary")] == [
        "https://api.zoom.us/v2/meetings/rec2/meeting_summary"
    ]
    asked = [r.url.path for r in stores.requests if r.url.path.endswith("/meeting_summary")]
    assert asked == ["/v2/meetings/rec2/meeting_summary"]
    detail = _detail(world, "calls")
    assert (detail["summaries_written"], detail["summary_withheld"]) == (1, 2)
    assert lists.reads == 1


def test_a_speaker_named_as_the_relabel_s_label_keeps_the_summary_of_a_new_transcript(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transcript the turn just read names its speakers as the store does: one named
    `Participant` there is no earlier relabel, so the meeting's summary is copied."""
    _Lists(monkeypatch)
    world.sources = [_listed_source(stores, summaries=True)]
    _meeting_transcript(stores, "rec1", _ago(5))
    stores.participants["rec1"] = [PEOPLE[1:]]
    stores.files = {
        "https://files.zoom.us/rec/download/mt-rec1": (
            f"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n{OPTED_OUT_LABEL}: Keep the hash join.\n"
        )
    }
    asyncio.run(source_sync.run_sync())
    assert "https://api.zoom.us/v2/meetings/rec1/meeting_summary" in world.docs
    detail = _detail(world, "calls")
    assert (detail["summaries_written"], detail["summary_withheld"]) == (1, 0)


def test_an_unread_list_blocks_the_turn_with_nothing_written(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Lists(monkeypatch, unreadable=True)
    world.sources = [_listed_source(stores, summaries=True)]
    _meeting_transcript(stores, "rec1", _ago(5))
    asyncio.run(source_sync.run_sync())
    assert world.docs == {} and world.upserts == []
    detail = _detail(world, "calls")
    assert "optout_unreadable" in str(detail)
    assert world.states["calls"]["state_value"] == ""
    assert not any(r.url.path.endswith("/meeting_summary") for r in stores.requests)


# a meeting found by user


ADA = "ada@example.com"
VTT_ONE = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nAna Lima: We keep the hash join.\n"
VTT_TWO = "WEBVTT\n\n00:00:05.000 --> 00:00:08.000\nBen Ode: Back again after the stop.\n"


@pytest.fixture
def store(world: _World, monkeypatch: pytest.MonkeyPatch) -> RecordingStore:  # noqa: F811
    s = RecordingStore()
    s.scopes = f"{s.scopes} {PARTICIPANTS_SCOPE} {SUMMARY_SCOPE} meeting:read:list_summaries:admin"
    s.add_user("u-ada", ADA)
    s.participants = list(PEOPLE)
    client = httpx.AsyncClient(transport=httpx.MockTransport(s.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    return s


def _team_calls() -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="team-calls",
        kind="recording",
        source_id="id-team-calls",
        config={"provider": "zoom", "scope": "users", "users": [ADA], "summaries": True},
        credential_enc=seal("knowledge_sources.credential", ZOOM_KEY),
    )


def test_a_two_file_meeting_found_by_user_reads_a_listed_person_as_participant(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)
    world.sources = [_team_calls()]
    started = _ago(30)
    meeting = store.meeting("m-1", started)
    first = meeting["recording_files"][0]
    second = {**first, "id": "t-m-1-b", "download_url": "https://files.zoom.us/rec/download/m-1b"}
    second["recording_start"] = started
    meeting["recording_files"].append(second)
    store.add_meeting(ADA, meeting)
    store.add_summary(ADA, "m-1", started, "## Decisions\n\nKeep the hash join.")
    store.texts = {"m-1": VTT_ONE, "m-1b": VTT_TWO}
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/m-1/recordings"
    doc, tm = world.docs[uri], world.turn_maps[uri]
    assert tm.recording_files == 2
    _no_trace_of_the_covered_person(doc, tm)
    assert [t.speaker for t in tm.turns] == [OPTED_OUT_LABEL, "Ben Ode"]
    assert tm.turns[0].speaker_ref == -1
    assert "We keep the hash join." in doc["content"]
    # Its summary is withheld, with no request for it.
    assert list(world.docs) == [uri]
    assert store.asked("meeting_summary") == []
    assert _detail(world, "team-calls")["summary_withheld"] == 1
    assert lists.reads == 1


# a listed person who was in the meeting and never spoke


def test_a_listed_person_who_never_spoke_keeps_a_listed_summary_withheld_on_later_turns(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relabel leaves no trace of a listed participant who never spoke in the stored
    map, so a later turn that judges the summary again judges the meeting by the
    participants the store gives now: once after the full listing completed, and when a
    listing names the summary at a new change time. A listing that names it as before
    judges nothing."""
    _Lists(monkeypatch)
    world.sources = [_team_calls()]
    started = _ago(30)
    store.add_meeting(ADA, store.meeting("m-1", started))
    store.add_summary(ADA, "m-1", started, "## Decisions\n\nKeep the hash join.")
    store.texts = {"m-1": VTT_TWO}  # Ben alone speaks; Ana was there
    asyncio.run(source_sync.run_sync())
    uri = "https://api.zoom.us/v2/meetings/m-1/recordings"
    tm = world.turn_maps[uri]
    assert [t.speaker for t in tm.turns] == ["Ben Ode"]
    assert [p.name for p in tm.participants] == ["Ben Ode"]
    assert _detail(world, "team-calls")["summary_withheld"] == 1
    for withheld in (1, 0):
        asyncio.run(source_sync.run_sync())
        assert _detail(world, "team-calls")["summary_withheld"] == withheld
    for hours, full in ((2, False), (1, True)):
        store.summary_rows[ADA][0]["summary_last_modified_time"] = _ago(hours)
        asyncio.run(source_sync.run_sync(full=full))
        assert _detail(world, "team-calls")["summary_withheld"] == 1
    assert list(world.docs) == [uri]
    assert store.asked("meeting_summary") == []


def test_a_full_listing_judges_again_a_summary_withheld_outside_a_full_listing(
    world: _World,  # noqa: F811
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A meeting judged on an incremental turn is judged once more by the next full
    listing: once the listed person who never spoke leaves the list, the next full walk
    copies the summary an incremental turn withheld."""
    lists = _Lists(monkeypatch)
    world.sources = [_team_calls()]
    started = _ago(30)
    store.add_meeting(ADA, store.meeting("m-1", started))
    store.add_summary(ADA, "m-1", started, "## Decisions\n\nKeep the hash join.")
    store.texts = {"m-1": VTT_TWO}  # Ben alone speaks; Ana was there
    for _ in range(2):  # the full walk, then an incremental listing
        asyncio.run(source_sync.run_sync())
        assert _detail(world, "team-calls")["summary_withheld"] == 1
    lists.listed = OptOut(ORG, ())
    asyncio.run(source_sync.run_sync(full=True))
    assert "https://api.zoom.us/v2/meetings/m-1/meeting_summary" in world.docs
    assert _detail(world, "team-calls")["summaries_written"] == 1


def test_a_listed_person_who_never_spoke_keeps_the_summary_withheld_on_a_full_turn(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Lists(monkeypatch)
    world.sources = [_listed_source(stores, summaries=True)]
    stores.instances = [{"uuid": "rec1", "start_time": _ago(5)}]
    stores.recordings = {"rec1": _zoom_recording()}
    stores.participants["rec1"] = [PEOPLE]
    stores.vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nBen Ode: The planner pass moves later.\n"
    stores.summaries["rec1"] = {"summary_content": "## Decisions\n\nKeep the hash join."}
    asyncio.run(source_sync.run_sync())
    asyncio.run(source_sync.run_sync(full=True))
    assert list(world.docs) == ["https://api.zoom.us/v2/meetings/rec1/recordings"]
    assert _detail(world, "calls")["summary_withheld"] == 1
    assert not any(r.url.path.endswith("/meeting_summary") for r in stores.requests)
