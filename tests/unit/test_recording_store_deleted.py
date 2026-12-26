"""A `recording` source that follows the store records what the store deleted for removal:
a full listing by scope lists each person's trash and records the stored copies,
transcript and summary, of each trashed meeting under the source's follow change id, and
a meeting whose transcript the store answers deleted or trashed does the same on either
scope; governance removes them. Absence from a listing is never evidence, and a source
that does not follow lists no trash. Over the in-memory registry and documents of
test_knowledge_source_sync and the meeting stores of tests/fixtures/recording_store.py and
test_knowledge_source_recordings; list and inspect over the stores of
test_knowledge_sources, and governance over tests/unit/source_governance_fake.py. Every
meeting here is invented."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from server.clients import recording
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSync,
)
from server.knowledge.app import document_removals, source_sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import media, recording_scope
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.recording_copies import summary_address
from server.knowledge.domain.removals import Decided
from server.knowledge.domain.sources import SYNC_FIELDS
from server.knowledge.store import source_controls as store_controls
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.fixtures.recording_store import RecordingStore
from tests.unit.source_governance_fake import GovWorld
from tests.unit.test_knowledge_source_recordings import (  # noqa: F401
    _ago,
    _Stores,
    stores,
)
from tests.unit.test_knowledge_source_sync import (  # noqa: F401
    _detail,
    _World,
    world,
)
from tests.unit.test_knowledge_sources import _Governed, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_recording_summaries import (  # noqa: F401
    ADA,
    MARKDOWN,
    MEETING_TRANSCRIPT_SCOPE,
    SUMMARY,
    TRANSCRIPT,
    _scoped,
    _summarised,
    _summary,
    store,
)
from tests.unit.test_source_governance import _pass

FOLLOW = "follow_store:id-team-calls"
M1 = "https://api.zoom.us/v2/meetings/m-1/recordings"


@dataclass
class _Follow:
    """Whether the sources follow the store, and what was recorded and cancelled: a
    change's candidates, and those at addresses."""

    on: bool = True
    recorded: list[tuple[str, list[str], Decided]] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)
    cancelled_at: list[tuple[str, list[str]]] = field(default_factory=list)


@pytest.fixture
def follow(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Follow:  # noqa: F811
    f = _Follow()

    async def read_controls(org: str, ns: str, names: Any, **_: Any) -> dict[str, Any]:
        out = {}
        for src in world.sources:
            if src.name in names:
                controls = controls_domain.defaults(src.kind, src.source_id)
                controls = replace(controls, follow_store=f.on)
                out[src.name] = store_controls.controls_row(src, controls, "", actor="x", version=1)
        return out

    async def copies_at(org: str, ns: str, tag: str, uris: Any, **_: Any) -> dict[str, bool]:
        return {u: False for u in uris if u in world.docs}

    async def record_candidates(org: str, ns: str, uris: Any, **kw: Any) -> int:
        assert kw["cause"] == "store_deleted" and kw["deletes_at"] is None
        f.recorded.append((kw["change_id"], list(uris), kw["decided"]))
        return len(uris)

    async def cancel_candidates(org: str, ns: str, change_id: str) -> int:
        f.cancelled.append(change_id)
        return 0

    async def cancel_candidates_at(org: str, ns: str, uris: Any, **kw: Any) -> int:
        assert kw["cause"] == "store_deleted"
        f.cancelled_at.append((kw["change_id"], sorted(uris)))  # a set: in no order
        return 0

    monkeypatch.setattr(store_controls, "read_controls", read_controls)
    monkeypatch.setattr(source_store, "copies_at", copies_at)
    monkeypatch.setattr(document_removals, "record_candidates", record_candidates)
    monkeypatch.setattr(document_removals, "cancel_candidates", cancel_candidates)
    monkeypatch.setattr(document_removals, "cancel_candidates_at", cancel_candidates_at)
    return f


def _written_and_summarised(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    **config: Any,
) -> None:
    world.sources = [_scoped(**config)]
    started = _ago(30)
    store.add_meeting(ADA, store.meeting("m-1", started))
    store.add_summary(ADA, "m-1", started, MARKDOWN)
    asyncio.run(source_sync.run_sync(full=True))
    assert M1 in world.docs and summary_address(M1) in world.docs


# Fails when a meeting in a person's trash leaves its stored copies, or its summary, with
# nothing to remove them.
def test_a_full_listing_records_a_trashed_meeting_s_transcript_and_summary(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store)
    assert follow.recorded == [] and _detail(world, "team-calls")["store_deleted"] == 0
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    [(change_id, uris, decided)] = follow.recorded
    assert change_id == FOLLOW and uris == sorted([M1, summary_address(M1)])
    assert decided.mechanism == "lookup"
    assert _detail(world, "team-calls")["store_deleted"] == 1  # one meeting
    assert follow.cancelled == []  # still following
    assert store.trash_listings() and {u for u, *_ in store.trash_listings()} == {ADA}


def _listed_and_inspected(
    world: _World,  # noqa: F811
    request: pytest.FixtureRequest,
) -> list[KnowledgeSourceSync]:
    """The source's sync block, as `knowledge.source.list` and `inspect` answer an admin
    once its turns are done: its row and sync state handed to the stores the handlers
    read, with following on."""
    src = world.sources[0]
    stored: _Store = request.getfixturevalue("fake")
    gov: _Governed = request.getfixturevalue("governed")
    stored.rows[(src.org, src.namespace, src.name)] = src
    stored.states[src.name] = world.states[src.name]
    gov.controls_row(src, 0, follow_store=1)
    listed = asyncio.run(
        source_ops.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=src.org, namespace=src.namespace)
        )
    )
    body = KnowledgeSourceInspectInput(org=src.org, namespace=src.namespace, name=src.name)
    return [
        listed.sources[0].sync,
        asyncio.run(source_ops.handle_knowledge_source_inspect(body)).sync,
    ]


# Fails when the count of what a full listing recorded never reaches the sync block list
# and inspect answer, or reads 0 once a turn outside the listing runs.
def test_a_trashed_meeting_is_counted_on_the_listed_source_until_the_next_full_listing(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    request: pytest.FixtureRequest,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    asyncio.run(source_sync.run_sync())  # an incremental turn keeps the listing's count
    assert len(follow.recorded) == 1 and _detail(world, "team-calls")["store_deleted"] == 1
    # The next full listing counts again from 0: the trashed meeting once more, not twice.
    asyncio.run(source_sync.run_sync(full=True))
    assert len(follow.recorded) == 2
    for sync in _listed_and_inspected(world, request):
        assert (sync.store_deleted, sync.store_deleted_held) == (1, None)


# Fails when the follow candidates a turn records for a trashed meeting are not the ones
# governance removes: its transcript and its summary at the next pass.
def test_the_next_governance_pass_removes_a_trashed_meeting_s_transcript_and_summary(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    [(change_id, uris, _)] = follow.recorded
    src = world.sources[0]
    gov = GovWorld().install(monkeypatch)
    gov.sources.append(src)
    gov.held[src.namespace] = HeldSet({}, {})
    gov.retention(src, 0, follow_store=True)
    for uri in uris:
        gov.doc(src, uri, 1)
        gov.store_candidate(src, uri, change_id)
    _pass(gov)
    assert sorted(gov.removed()) == sorted([M1, summary_address(M1)])
    assert set(gov.store_states(change_id).values()) == {"removed"}


def test_a_meeting_missing_from_every_listing_is_no_evidence(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store)
    store.meetings[ADA] = []
    store.summary_rows[ADA] = []
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.recorded == [] and M1 in world.docs


def test_a_meeting_listed_live_and_in_the_trash_is_kept(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store)
    store.trash[ADA] = list(store.meetings[ADA])
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.recorded == []


# Fails when a trashed meeting whose summary the store still lists is written from its
# meeting transcript, then recorded for removal by the same turn, or written again over a
# stored copy the turn records.
@pytest.mark.parametrize("stored", [False, True])
def test_a_trashed_meeting_only_its_summary_lists_is_recorded_and_never_written(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    stored: bool,
) -> None:
    started = _ago(30)
    if stored:
        _written_and_summarised(world, store)
        store.trash[ADA] = store.meetings.pop(ADA)  # the summary stays listed
    else:
        world.sources = [_scoped()]
        store.trash[ADA] = [store.meeting("m-1", started)]
        store.add_summary(ADA, "m-1", started, MARKDOWN)
        store.meeting_transcripts["m-1"] = store.ready("m-1", _ago(29))
    written = len(world.upserts)
    store.requests.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert len(world.upserts) == written and store.downloads() == []
    expected = [(FOLLOW, sorted([M1, summary_address(M1)]))] if stored else []
    assert [(c, u) for c, u, _ in follow.recorded] == expected


# Fails when the trash of a recording with no transcript file takes a copy read from the
# meeting's transcript, which Zoom may keep apart from the recording.
def test_a_trashed_recording_with_no_transcript_file_is_no_evidence(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    world.sources = [_scoped()]
    store.add_meeting(ADA, store.meeting("m-1", _ago(30), transcript=False))
    store.meeting_transcripts["m-1"] = store.ready("m-1", _ago(29))
    asyncio.run(source_sync.run_sync(full=True))
    assert M1 in world.docs
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    assert store.trash_listings() and follow.recorded == [] and M1 in world.docs
    assert _detail(world, "team-calls")["store_deleted"] == 0


# Fails when a person's trash is recorded and counted for a window the turn did not finish,
# so the next turn, listing that window again, counts the same meeting a second time.
def test_a_window_cut_by_the_pass_bound_counts_its_trash_once_it_is_written(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    for uuid, days in (("m-2", 20), ("m-3", 10)):
        store.add_meeting(ADA, store.meeting(uuid, _ago(days)))
    monkeypatch.setattr(settings, "knowledge_source_sync_documents_per_turn", 1)
    asyncio.run(source_sync.run_sync(full=True))
    assert "pass bound reached" in _detail(world, "team-calls")["error"]
    assert follow.recorded == [] and _detail(world, "team-calls")["store_deleted"] == 0
    asyncio.run(source_sync.run_sync())  # the full listing goes on, past the window
    assert [c for c, *_ in follow.recorded] == [FOLLOW]
    assert _detail(world, "team-calls")["store_deleted"] == 1


# Fails when a meeting the trash of one person named twice (by id and by email) lists is
# recorded and counted once for each name.
def test_a_person_named_twice_counts_a_trashed_meeting_once(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store, users=[ADA, "u-ada"])
    store.trash_meeting(ADA, "m-1")
    store.meetings["u-ada"], store.trash["u-ada"] = list(store.meetings[ADA]), store.trash[ADA]
    asyncio.run(source_sync.run_sync(full=True))
    assert {u for u, *_ in store.trash_listings()} == {ADA, "u-ada"}
    assert [(c, u) for c, u, _ in follow.recorded] == [(FOLLOW, sorted([M1, summary_address(M1)]))]
    assert _detail(world, "team-calls")["store_deleted"] == 1


# Fails when a meeting a full listing shows again, as after a person restores it from the
# trash, keeps the follow candidates of its transcript and summary for a later pass to
# remove while Zoom shows it.
def test_a_meeting_restored_from_the_trash_has_its_follow_candidates_cancelled(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store)
    follow.cancelled_at.clear()
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    assert len(follow.recorded) == 1 and follow.cancelled_at == []
    store.meetings[ADA] = store.trash.pop(ADA)
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.cancelled_at == [(FOLLOW, sorted([M1, summary_address(M1)]))]
    assert len(follow.recorded) == 1


# Fails when a recording listed with no transcript file cancels the candidates of a copy
# read from its meeting transcript, which Zoom may have deleted while the recording stays.
def test_a_meeting_listed_with_no_transcript_file_keeps_its_follow_candidates(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    world.sources = [_scoped()]
    store.add_meeting(ADA, store.meeting("m-1", _ago(30), transcript=False))
    store.meeting_transcripts["m-1"] = store.ready("m-1", _ago(29))
    asyncio.run(source_sync.run_sync(full=True))
    assert M1 in world.docs and follow.cancelled_at == []


# Fails when a transcriber's copy is judged by a transcript file its meeting never had: a
# full listing that shows the meeting live with the video the copy was read from keeps
# the follow candidates a sweep recorded, and one that finds that video in the trash
# records nothing, so the copy outlives the store's deletion.
def test_a_machine_copy_follows_the_media_it_was_read_from(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    world.sources = [_scoped()]
    started = _ago(30)
    store.add_meeting(ADA, store.meeting("m-1", started, transcript=False))
    store.meeting_transcripts["m-1"] = store.ready("m-1", _ago(29))
    asyncio.run(source_sync.run_sync(full=True))
    # The copy a transcription job wrote, which no store transcript has replaced.
    world.docs[M1]["metadata"]["source_revision"] = media.machine_revision(started)
    store.meeting_transcripts["m-1"] = {"can_download": False}
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.cancelled_at == [(FOLLOW, sorted([M1, summary_address(M1)]))]
    assert follow.recorded == []
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    assert [(c, u) for c, u, _ in follow.recorded] == [(FOLLOW, [M1])]
    assert _detail(world, "team-calls")["store_deleted"] == 1


def test_a_source_that_does_not_follow_lists_no_trash(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    follow.on = False
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    asyncio.run(source_sync.run_sync(full=True))
    assert store.trash_listings() == [] and follow.recorded == []
    assert _detail(world, "team-calls")["store_deleted"] == 0


def test_an_incremental_turn_lists_no_trash(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    store.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert store.listings() and store.trash_listings() == [] and follow.recorded == []


def test_a_refused_trash_listing_records_nothing_and_keeps_the_turn(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    real = recording.user_recordings

    async def refused(*args: Any, trash: bool = False, **kw: Any) -> Any:
        if trash:
            raise recording.VendorError("down", status=502)
        return await real(*args, **kw)

    monkeypatch.setattr(recording, "user_recordings", refused)
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.recorded == [] and M1 in world.docs
    assert _detail(world, "team-calls")["status"] == "ok"


# Fails when a rate limit on a person's trash listing writes their window, saves the
# position past them or records what their trash holds.
def test_a_rate_limited_trash_listing_ends_the_turn_before_the_person_s_window(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    store.add_meeting(ADA, store.meeting("m-2", _ago(20)))
    real = recording.user_recordings

    async def limited(*args: Any, trash: bool = False, **kw: Any) -> Any:
        if trash:
            raise recording.RateLimited("rate limited", status=429)
        return await real(*args, **kw)

    monkeypatch.setattr(recording, "user_recordings", limited)
    asyncio.run(source_sync.run_sync(full=True))
    detail = _detail(world, "team-calls")
    assert detail["status"] == "rate_limited" and follow.recorded == []
    assert "https://api.zoom.us/v2/meetings/m-2/recordings" not in world.docs
    cursor = recording_scope.decoded(detail["window_cursor"])
    assert cursor is not None and (cursor.phase, cursor.window, cursor.user_key) == ("full", 0, "")


# Fails when following turned off during a full listing still records what the store
# deleted, or the listing goes on reading the trash: with a trashed meeting the re-read
# before recording stops it, and without one the re-read at the window's save does.
@pytest.mark.parametrize("trashed", [True, False])
def test_following_turned_off_during_a_listing_records_nothing_and_reads_no_more_trash(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
    trashed: bool,
) -> None:
    _written_and_summarised(world, store, backfill_days=60)  # two windows, m-1 in the first
    if trashed:
        store.trash_meeting(ADA, "m-1")
    store.requests.clear()
    real = recording.user_recordings

    async def turned_off(*args: Any, trash: bool = False, **kw: Any) -> Any:
        follow.on = follow.on and not trash  # off once the first trash listing is read
        return await real(*args, trash=trash, **kw)

    monkeypatch.setattr(recording, "user_recordings", turned_off)
    asyncio.run(source_sync.run_sync(full=True))
    assert follow.recorded == [] and follow.cancelled == []
    assert len(store.trash_listings()) == 1  # the second window's trash is not read
    assert _detail(world, "team-calls")["store_deleted"] == 0


# Fails when follow candidates recorded while following goes off stay open for governance
# to remove, those of a write that failed after it landed among them.
@pytest.mark.parametrize("fails", [False, True])
def test_candidates_recorded_as_following_goes_off_are_cancelled(
    world: _World,  # noqa: F811
    store: RecordingStore,  # noqa: F811
    follow: _Follow,
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    _written_and_summarised(world, store)
    store.trash_meeting(ADA, "m-1")
    record = document_removals.record_candidates  # the fixture's

    async def turned_off(*args: Any, **kw: Any) -> int:
        follow.on = False
        written = await record(*args, **kw)
        if fails:
            raise TimeoutError("the insert landed, and its answer timed out")
        return written

    monkeypatch.setattr(document_removals, "record_candidates", turned_off)
    asyncio.run(source_sync.run_sync(full=True))
    assert [c for c, *_ in follow.recorded] == [FOLLOW]
    assert follow.cancelled == [FOLLOW]


# Fails when a stored meeting whose meeting transcript the store answers deleted keeps its
# copies on a source that follows the store, or one that does not records anything.
@pytest.mark.parametrize("following", [True, False])
def test_a_meeting_transcript_the_store_deleted_records_its_copies(
    world: _World,  # noqa: F811
    stores: _Stores,  # noqa: F811
    follow: _Follow,
    following: bool,
) -> None:
    src = _summarised(stores)
    stores.scopes["zoom.us"] += f" {MEETING_TRANSCRIPT_SCOPE}"
    world.sources = [src]
    stores.instances = [{"uuid": "rec1", "start_time": _ago(5)}]
    stores.meeting_transcripts = {
        "rec1": {
            "can_download": True,
            "download_url": "https://files.zoom.us/rec/download/mt-rec1",
            "transcript_created_time": _ago(4),
        }
    }
    stores.summaries = {"rec1": _summary()}
    asyncio.run(source_sync.run_sync())
    assert TRANSCRIPT in world.docs and SUMMARY in world.docs
    follow.on = following
    stores.meeting_transcripts["rec1"] = {
        "can_download": False,
        "download_restriction_reason": "DELETED_OR_TRASHED",
    }
    asyncio.run(source_sync.run_sync(full=True))
    follow_id = f"follow_store:{src.source_id}"
    expected = [(follow_id, sorted([TRANSCRIPT, SUMMARY]))] if following else []
    assert [(c, u) for c, u, _ in follow.recorded] == expected
    assert _detail(world, "calls")["store_deleted"] == (1 if following else 0)


def test_the_store_deleted_count_is_a_sync_field() -> None:
    assert SYNC_FIELDS["store_deleted"] is int
