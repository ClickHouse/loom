"""The archive import leg's preview (`server/knowledge/app/archive_leg.py`) over exports
`build_export` writes, upload parts and job rows held in memory, and a sync turn's view
(`ArchiveTurnFake`): the workspace check before any day file, channels admitted by the
turn and counted from the member list when skipped, threads planned whole at their root's
day, the floor's day left to live sync, held addresses, the judge's reasons, the source's
room, a checkpoint a later turn resumes from, the end hash and expiry, and every way a
job pauses, fails, ends or is left alone."""

from __future__ import annotations

import asyncio
import gc
import io
import json
import logging
import tracemalloc
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.auth import machines
from server.core import leases
from server.core.errors import OverloadedError
from server.knowledge.app import archive_leg, screening
from server.knowledge.app.archive_parts import ArchiveMember, ArchiveReader, MemberTooLarge
from server.knowledge.domain.archive_jobs import (
    ARCHIVE_IMPORT_MIGRATION,
    ARCHIVE_PREVIEW_TTL,
    JOB_STALL,
    LEG_FAILURES_MAX,
    DecisionRow,
    JobRow,
    new_job_id,
)
from server.knowledge.domain.slack import day_address, thread_address, ts_of
from server.knowledge.domain.slack_archive import ArchiveCounts, Judged, preview_digest
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.observability import audit
from tests.unit.archive_jobs_fake import FakeJobs
from tests.unit.archive_turn_fake import ArchiveTurnFake
from tests.unit.slack_archive_fake import CONVERSATION_FOLDERS, FakeUploads, build_export, split
from tests.unit.slack_fake import TEAM, FakeSlack

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
ORG, NS, NAME = "acme", "eng", "eng-chat"
DESIGN, RANDOM, QUIET = "C0123ABCD", "C0123ABCF", "C0123ABCG"
ANA, BEN = "U0000ANA1", "U0000BEN1"
DAY1, DAY2, DAY3 = date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3)
OTHER_JOB = "ai_" + "b" * 24
OTHER_SID = "99999999-2222-4333-8444-555555555555"


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def _msg(at: datetime, text: str = "hello", user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": ts_of(at), "user": user, "text": text, **kw}


ROOT_TS = ts_of(_at(DAY1, 10))
THREAD = thread_address(TEAM, DESIGN, ROOT_TS)
DESIGN_DAY1, DESIGN_DAY3 = day_address(TEAM, DESIGN, DAY1), day_address(TEAM, DESIGN, DAY3)
RANDOM_DAY2 = day_address(TEAM, RANDOM, DAY2)
D1, D3, R2 = f"design/{DAY1}.json", f"design/{DAY3}.json", f"random/{DAY2}.json"


def _fake() -> FakeSlack:
    """`design`: a day-1 message, a thread rooted on day 1 with replies on days 1 and 3,
    and a day-3 message; `random`: one day-2 message; `quiet`: nothing."""
    fake = FakeSlack()
    fake.channel(DESIGN, "design")
    fake.channel(RANDOM, "random")
    fake.channel(QUIET, "quiet")
    fake.users[ANA] = {"id": ANA, "real_name": "Ana Lima", "profile": {"display_name": "ana"}}
    root = _msg(_at(DAY1, 10), "the plan", thread_ts=ROOT_TS, reply_count=2)
    fake.messages[DESIGN] = [_msg(_at(DAY1, 9), "kickoff"), root, _msg(_at(DAY3, 9), "wrap")]
    fake.threads[(DESIGN, ROOT_TS)] = [
        root,
        _msg(_at(DAY1, 11), "same day", BEN, thread_ts=ROOT_TS),
        _msg(_at(DAY3, 8), "later", BEN, thread_ts=ROOT_TS),
    ]
    fake.messages[RANDOM] = [_msg(_at(DAY2, 9), user=BEN)]
    return fake


@dataclass
class _Clock:
    """The leg's monotonic clock, moved `step` seconds at each read."""

    t: float = 0.0
    step: float = 0.0

    def __call__(self) -> float:
        now = self.t
        self.t += self.step
        return now


@dataclass
class World:
    jobs: FakeJobs
    uploads: FakeUploads
    turn: ArchiveTurnFake
    clock: _Clock
    screen: bool = True
    read: list[str] = field(default_factory=list)  # each member read, in order
    too_large: set[str] = field(default_factory=set)  # members read as past the bound
    audits: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def job(self, data: bytes | None = None, **over: Any) -> JobRow:
        """A previewing job of `data` (the `_fake()` export by default) in two parts."""
        export = build_export(_fake()) if data is None else data
        shas = self.uploads.put_parts(ORG, NS, split(export, len(export) // 2 + 1))
        at = NOW - timedelta(hours=1)
        fields: dict[str, Any] = {
            "org": ORG,
            "namespace": NS,
            "source_name": NAME,
            "source_id": SID,
            "job_id": new_job_id(),
            "state": "previewing",
            "created_at": at,
            "changed_at": at,
            "part_sha256": tuple(shas),
            "upload_ids": tuple(f"up{i}" for i in range(len(shas))),
            "archive_bytes": len(export),
        }
        return self.jobs.seed(JobRow(**{**fields, **over}))

    def row(self, job: JobRow) -> JobRow:
        return self.jobs.of(job.job_id).job

    def counts(self, job: JobRow) -> ArchiveCounts:
        return ArchiveCounts.from_json(self.row(job).counts)


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    src = KnowledgeSource(org=ORG, namespace=NS, name=NAME, kind="slack", source_id=SID)
    world = World(
        FakeJobs(now=NOW).install(monkeypatch),
        FakeUploads().install(monkeypatch),
        ArchiveTurnFake(src),
        _Clock(),
    )
    real = ArchiveReader.read_json

    async def read_json(self: ArchiveReader, m: ArchiveMember, parse: Any) -> Any:
        world.read.append(m.name)
        if m.name in world.too_large:
            raise MemberTooLarge(m.name, m.size, "bytes")
        return await real(self, m, parse)

    async def screen_open() -> bool:
        return world.screen

    async def emit(event: str, **kw: Any) -> None:
        world.audits.append((event, kw))

    monkeypatch.setattr(ArchiveReader, "read_json", read_json)
    monkeypatch.setattr(screening, "screen_open", screen_open)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(archive_leg, "_now", lambda: NOW)
    monkeypatch.setattr(archive_leg, "_monotonic", world.clock)
    yield world


def _zip(members: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, body in members.items():
            zf.writestr(name, json.dumps(body))
    return buf.getvalue()


def _users(*teams: str) -> list[dict[str, Any]]:
    return [
        {"id": f"U000000{i}", "name": f"u{i}", "team_id": team, "profile": {"team": team}}
        for i, team in enumerate(teams)
    ]


def _channels() -> list[dict[str, Any]]:
    return [{"id": DESIGN, "name": "design", "created": 0, "is_archived": False}]


async def _leg(w: World) -> None:
    await archive_leg.run_leg(w.turn)


async def _until_previewed(w: World, job: JobRow, legs: int = 40) -> int:
    """Legs run until the job ends; how many it took."""
    for n in range(1, legs + 1):
        await _leg(w)
        if w.row(job).state != "previewing":
            return n
    raise AssertionError("the preview never ended")


def _planned(counts: ArchiveCounts) -> int:
    return counts.messages - sum(counts.skipped.values())


def _ch(counts: ArchiveCounts, cid: str) -> tuple[str, str, int, int, int, str]:
    """A channel's figures: name, reason, messages, documents, days unread, live status."""
    c = counts.by_channel[cid]
    return (c.name, c.reason, c.messages, c.documents, c.days, c.live_status)


# ---- a whole preview --------------------------------------------------------------------


async def test_a_preview_plans_each_thread_whole_and_each_day_once_then_ends_previewed(
    w: World,
) -> None:
    job = w.job()
    await _leg(w)

    row = w.row(job)
    counts = w.counts(job)
    assert (row.state, row.error, row.paused_reason, row.team_id) == ("previewed", "", "", TEAM)
    assert (counts.channels_found, counts.channels_importable) == (3, 3)
    assert (counts.messages, counts.documents, counts.threads) == (6, 4, 1)
    assert (counts.days_total, counts.days_read) == (3, 3)
    assert counts.skipped == {} and counts.not_read == {"conversation_not_read": 3}
    assert _ch(counts, DESIGN) == ("design", "", 5, 3, 0, "")
    assert _ch(counts, QUIET) == ("quiet", "", 0, 0, 0, "")
    assert (counts.oldest_at, counts.newest_at) == (
        "2026-03-01T09:00:00.000Z",
        "2026-03-03T09:00:00.000Z",
    )
    # The thread is planned whole at its root's day, its day-3 reply gathered through the
    # index; each day's messages outside it as the channel-day.
    planned = {item.uri: [m["text"] for m in item.messages] for item in w.turn.judged}
    assert planned == {
        THREAD: ["the plan", "same day", "later"],
        DESIGN_DAY1: ["kickoff"],
        DESIGN_DAY3: ["wrap"],
        RANDOM_DAY2: ["hello"],
    }
    # Each list and day file once; no conversation's.
    assert w.read == ["users.json", "channels.json", D1, D3, R2]
    assert set(w.turn.seeded) == {ANA, BEN}
    assert (w.turn.asked, w.turn.continues, w.turn.ended) == (0, False, 1)


async def test_the_end_carries_the_hash_a_confirm_sends_and_the_preview_s_expiry(w: World) -> None:
    job = w.job(channels=(DESIGN, RANDOM), since=_at(DAY1, 0))
    await _leg(w)

    row = w.row(job)
    counts = w.counts(job)
    assert row.preview == row.counts and row.checkpoint == "{}"
    assert row.preview_sha256 == preview_digest(job, counts, NOW)
    assert (row.changed_at, row.expires_at) == (NOW, NOW + ARCHIVE_PREVIEW_TTL)
    assert row.started_at == NOW and row.ended_at is None
    # The hash moves with the counts the person saw.
    counts.messages += 1
    assert preview_digest(job, counts, NOW) != row.preview_sha256


# ---- channels the turn does not admit ---------------------------------------------------


@pytest.mark.parametrize("status", ["not_held", "pending_notice"])
async def test_a_channel_the_source_does_not_read_live_is_counted_unread(
    w: World, status: str
) -> None:
    job = w.job()
    w.turn.skips[DESIGN] = "not_read_live"
    if status != "not_held":
        w.turn.live[DESIGN] = status
    await _leg(w)

    counts = w.counts(job)
    assert _ch(counts, DESIGN) == ("design", "not_read_live", 0, 0, 2, status)
    assert counts.not_read == {"not_read_live": 2, "conversation_not_read": 3}
    assert (counts.channels_importable, counts.messages, counts.days_read) == (2, 1, 3)
    assert D1 not in w.read and D3 not in w.read


@pytest.mark.parametrize(
    "reason",
    [
        "state_unreadable",
        "channel_private",
        "channel_external",
        "channel_not_found",
        "archived",
        "not_in_channel",
    ],
)
async def test_a_channel_the_turn_stopped_or_could_not_settle_gives_its_reason(
    w: World, reason: Any
) -> None:
    job = w.job()
    w.turn.skips[RANDOM] = reason
    await _leg(w)

    counts = w.counts(job)
    assert _ch(counts, RANDOM) == ("random", reason, 0, 0, 1, "")
    assert counts.not_read[reason] == 1 and R2 not in w.read
    assert w.row(job).state == "previewed"


async def test_conversations_are_day_files_never_read(w: World) -> None:
    job = w.job()
    await _leg(w)

    assert w.counts(job).not_read == {"conversation_not_read": len(CONVERSATION_FOLDERS)}
    assert not [n for n in w.read if n.split("/")[0] in CONVERSATION_FOLDERS]
    # An export with no conversations counts none.
    other = w.job(build_export(_fake(), dms=False))
    await _leg(w)
    assert w.counts(other).not_read == {}


async def test_the_request_s_channels_leave_the_others_unread(w: World) -> None:
    job = w.job(channels=(RANDOM,))
    await _leg(w)

    counts = w.counts(job)
    assert counts.by_channel[DESIGN].reason == "outside_request"
    assert counts.by_channel[QUIET].reason == "outside_request"
    assert counts.not_read == {"outside_request": 2, "conversation_not_read": 3}
    assert (counts.messages, counts.documents) == (1, 1)
    assert w.read == ["users.json", "channels.json", R2]


@pytest.mark.parametrize(
    ("since", "until", "skipped", "planned"),
    [
        # Before `since` and at or after `until`, per message; the thread's root is inside,
        # so its day-3 reply comes too.
        (_at(DAY1, 9, 30), _at(DAY3, 9), 2, {THREAD, RANDOM_DAY2}),
        # A root before `since` takes its replies out with it.
        (_at(DAY1, 10, 30), None, 4, {DESIGN_DAY3, RANDOM_DAY2}),
    ],
    ids=["messages", "root"],
)
async def test_the_request_s_window_counts_what_it_leaves_out_per_message(
    w: World, since: datetime, until: datetime | None, skipped: int, planned: set[str]
) -> None:
    job = w.job(since=since, until=until)
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"outside_request": skipped}
    assert {i.uri for i in w.turn.judged} == planned
    assert counts.messages == 6 and _planned(counts) == 6 - skipped
    assert counts.not_read == {"conversation_not_read": 3}


async def test_the_turn_s_answer_wins_over_the_request_naming_the_channel(w: World) -> None:
    job = w.job(channels=(DESIGN,))
    w.turn.skips[DESIGN] = "archived"
    await _leg(w)

    assert w.counts(job).by_channel[DESIGN].reason == "archived"


# ---- what each planned document meets ---------------------------------------------------


async def test_the_floor_s_utc_day_is_live_sync_s(w: World) -> None:
    job = w.job()
    # The thread's root is before the floor: whole, its later reply too. The day-3
    # channel-day is on the floor's day: live sync's.
    w.turn.floors[DESIGN] = _at(DAY3, 8, 30)
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"live_window": 1}
    assert DESIGN_DAY3 not in {i.uri for i in w.turn.judged}
    assert counts.messages == 6 and _planned(counts) == 5


async def test_a_root_at_the_floor_and_a_message_earlier_on_its_day_are_live_sync_s(
    w: World,
) -> None:
    job = w.job()
    w.turn.floors[DESIGN] = _at(DAY1, 9, 30)  # after "kickoff", before the root
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"live_window": 5}
    assert counts.by_channel[DESIGN].documents == 0
    assert {i.uri for i in w.turn.judged} == {RANDOM_DAY2}


async def test_a_message_of_a_later_utc_day_than_its_file_counts_under_its_own_verdict(
    w: World,
) -> None:
    # Day files cut at another midnight than UTC's: day 1's file holds a message of the
    # floor's UTC day, which is live sync's, not outside the request.
    day1 = [_msg(_at(DAY1, 9), "kickoff"), _msg(_at(DAY2, 10), "late")]
    job = w.job(_zip({"channels.json": _channels(), "users.json": _users(TEAM), D1: day1}))
    w.turn.floors[DESIGN] = _at(DAY2, 8)
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"live_window": 1} and counts.documents == 1
    assert [m["text"] for i in w.turn.judged for m in i.messages] == ["kickoff"]


DAY4 = DAY3 + timedelta(days=1)
D2 = f"design/{DAY2}.json"


def _cut_export() -> bytes:
    """`design`'s day files cut at another midnight than UTC's: day 1's file holds the
    first hours of UTC day 2, whose own file holds the rest, and day 3's the first hours of
    day 4, which has no file."""
    files = {
        D1: [_msg(_at(DAY1, 9), "a"), _msg(_at(DAY2, 1), "b")],
        D2: [_msg(_at(DAY2, 9), "c")],
        D3: [_msg(_at(DAY3, 9), "d"), _msg(_at(DAY4, 2), "e")],
    }
    return _zip({"channels.json": _channels(), "users.json": _users(TEAM), **files})


async def test_a_channel_day_cut_across_day_files_is_one_document_at_its_utc_day(
    w: World,
) -> None:
    job = w.job(_cut_export())
    await _leg(w)

    # Each UTC day is one channel-day at the address live sync writes, its messages
    # gathered from every file holding them, each file read once.
    planned = {i.uri: [m["text"] for m in i.messages] for i in w.turn.judged}
    assert planned == {
        DESIGN_DAY1: ["a"],
        day_address(TEAM, DESIGN, DAY2): ["b", "c"],
        DESIGN_DAY3: ["d"],
        day_address(TEAM, DESIGN, DAY4): ["e"],
    }
    assert [i.day for i in w.turn.judged] == [DAY1, DAY2, DAY3, DAY4]  # each its UTC day
    counts = w.counts(job)
    assert (counts.messages, counts.documents, counts.days_read) == (5, 4, 3)
    assert w.read == ["users.json", "channels.json", D1, D2, D3]


async def test_a_floor_day_file_cut_east_of_utc_leaves_the_day_before_to_the_import(
    w: World,
) -> None:
    # The floor's day file holds the last hours of the UTC day before it: those are the
    # import's, in that day's channel-day; the floor's UTC day is live sync's.
    files = {
        D1: [_msg(_at(DAY1, 9), "a")],
        D2: [_msg(_at(DAY1, 22), "late"), _msg(_at(DAY2, 9), "live")],
    }
    job = w.job(_zip({"channels.json": _channels(), "users.json": _users(TEAM), **files}))
    w.turn.floors[DESIGN] = _at(DAY2, 8)
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"live_window": 1} and counts.documents == 1
    assert {i.uri: [m["text"] for m in i.messages] for i in w.turn.judged} == {
        DESIGN_DAY1: ["a", "late"]
    }


async def test_a_cut_export_stopped_at_every_day_file_ends_as_one_unstopped_run(
    w: World,
) -> None:
    whole = w.job(_cut_export())
    await _leg(w)
    unstopped = {i.uri: i.messages for i in w.turn.judged}
    job = w.job(_cut_export())
    w.turn.judged.clear()
    w.turn.stop_after = 1
    await _leg(w)

    # The index row keeps the files that hold another UTC day, so the item pass of a
    # later turn plans each channel-day once.
    key = (ORG, NS, NAME, job.job_id)
    assert w.jobs.indexes[key]["days"] == {str(DAY1): [str(DAY2)]}
    await _until_previewed(w, job)
    assert {i.uri: i.messages for i in w.turn.judged} == unstopped
    assert w.counts(job).to_json() == w.counts(whole).to_json()


async def test_a_reply_whose_root_the_export_lacks_is_counted_alone(w: World) -> None:
    fake = _fake()
    gone = ts_of(_at(DAY1, 23))
    fake.threads[(RANDOM, gone)] = [_msg(_at(DAY2, 10), "orphan", BEN, thread_ts=gone)]
    job = w.job(build_export(fake))
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"root_not_in_archive": 1}
    assert _ch(counts, RANDOM) == ("random", "", 2, 1, 0, "")
    assert [m["text"] for i in w.turn.judged if i.uri == RANDOM_DAY2 for m in i.messages] == [
        "hello"
    ]


async def test_a_stored_copy_holds_its_address(w: World) -> None:
    job = w.job()
    w.turn.copies = {THREAD: "", DESIGN_DAY1: OTHER_JOB, DESIGN_DAY3: job.job_id}
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"exists_live": 3, "already_imported": 1}
    assert counts.documents_held_live == 1
    # The job's own copy is planned again, as a resumed write rewrites it.
    assert {i.uri for i in w.turn.judged} == {DESIGN_DAY3, RANDOM_DAY2}
    assert counts.messages == 6 and _planned(counts) == 2


async def test_each_address_is_planned_as_the_source_stores_its_copy(w: World) -> None:
    # A member-access source's copies carry its suffix: the leg holds and judges each item
    # at the stored form, so its live copy wins there and nowhere else.
    job = w.job()
    w.turn.suffix = "#acme"
    w.turn.copies = {THREAD + "#acme": "", DESIGN_DAY1: ""}
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"exists_live": 3}
    assert {i.uri for i in w.turn.judged} == {
        DESIGN_DAY1 + "#acme",
        DESIGN_DAY3 + "#acme",
        RANDOM_DAY2 + "#acme",
    }


async def test_the_judge_s_reasons_count_every_message_once(w: World) -> None:
    job = w.job()
    w.turn.verdicts = {
        THREAD: Judged("retention", dropped={"retention": 1}),
        DESIGN_DAY1: Judged("secret_refused"),
        RANDOM_DAY2: Judged("opted_out", dropped={"opted_out": 1}),
    }
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"retention": 3, "secret_refused": 1, "opted_out": 1}
    assert (counts.messages, counts.documents) == (6, 1)
    assert _ch(counts, DESIGN) == ("design", "", 5, 1, 0, "")


async def test_a_judge_that_keeps_part_of_an_item_counts_the_rest_dropped(w: World) -> None:
    job = w.job()
    kept = tuple(m for m in _thread_messages() if m["text"] != "the plan")
    w.turn.verdicts = {THREAD: Judged(None, kept=kept, dropped={"retention": 1})}
    await _leg(w)

    counts = w.counts(job)
    assert counts.skipped == {"retention": 1}
    assert counts.messages == 6 and _planned(counts) == 5 and counts.documents == 4


def _thread_messages() -> tuple[dict[str, Any], ...]:
    return (
        {"ts": ROOT_TS, "text": "the plan"},
        {"ts": ts_of(_at(DAY1, 11)), "text": "same day"},
        {"ts": ts_of(_at(DAY3, 8)), "text": "later"},
    )


async def test_a_full_source_counts_the_rest_source_full(w: World) -> None:
    job = w.job()
    w.turn.room_left = 2
    await _leg(w)

    counts = w.counts(job)
    assert counts.documents == 2 and counts.skipped == {"source_full": 2}
    assert counts.messages == 6 and _planned(counts) == 4


async def test_a_full_org_counts_the_rest_org_full(w: World) -> None:
    job = w.job()
    w.turn.room_left, w.turn.org_room_left = 5, 2
    await _leg(w)

    counts = w.counts(job)
    assert counts.documents == 2 and counts.skipped == {"org_full": 2}
    assert counts.messages == 6 and _planned(counts) == 4


async def test_a_day_file_past_the_member_bound_is_counted_unread(w: World) -> None:
    job = w.job()
    w.too_large = {D3}
    await _leg(w)

    counts = w.counts(job)
    assert counts.not_read == {"member_too_large": 1, "conversation_not_read": 3}
    assert counts.by_channel[DESIGN].days == 1
    # The thread's day-3 reply sits in the file never read.
    thread = next(i for i in w.turn.judged if i.uri == THREAD)
    assert [m["text"] for m in thread.messages] == ["the plan", "same day"]
    assert (counts.messages, counts.documents) == (4, 3)


async def test_a_day_file_too_large_to_keep_is_read_once_for_every_thread_of_a_day(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two threads of day 1 reply on day 3, whose file the parsed files cannot keep:
    # planning day 1 reads it once for both.
    monkeypatch.setattr(archive_leg, "REPLY_CACHE_BYTES", 0)
    fake = _fake()
    second = ts_of(_at(DAY1, 12))
    root = _msg(_at(DAY1, 12), "the other plan", thread_ts=second, reply_count=1)
    fake.messages[DESIGN].append(root)
    fake.threads[(DESIGN, second)] = [root, _msg(_at(DAY3, 10), "also", BEN, thread_ts=second)]
    w.job(build_export(fake))
    await _leg(w)

    # Day 3's file for the index, once for day 1's threads, and for its own day.
    assert w.read.count(D3) == 3
    planned = {item.uri: [m["text"] for m in item.messages] for item in w.turn.judged}
    assert planned[THREAD] == ["the plan", "same day", "later"]
    assert planned[thread_address(TEAM, DESIGN, second)] == ["the other plan", "also"]


# ---- the parsed day files kept ----------------------------------------------------------


def test_the_parsed_files_drop_the_least_recently_used_and_keep_none_charged_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive_leg, "REPLY_CACHE_BYTES", 100)
    files = {name: archive_leg._DayFile([], {}, {}) for name in "abcde"}
    parsed = archive_leg._Parsed()
    parsed.put("a", files["a"], 40)
    parsed.put("b", files["b"], 40)
    assert parsed.get("a") is files["a"]  # b is now the least recently used
    # c takes the room b and its charge leave, so a stays.
    parsed.put("c", files["c"], 40)
    assert list(parsed._held) == ["a", "c"]
    parsed.put("d", files["d"], 20)
    assert list(parsed._held) == ["a", "c", "d"]
    # A file charged past the bound is not kept and drops none.
    parsed.put("e", files["e"], 101)
    assert list(parsed._held) == ["a", "c", "d"]
    assert parsed.get("b") is None and parsed.get("e") is None
    # One file can drop every file kept, and one charged the whole bound is kept.
    parsed.put("f", files["a"], 90)
    assert list(parsed._held) == ["f"]
    parsed.put("g", files["b"], 100)
    assert list(parsed._held) == ["g"]


def _day_file(messages: list[str]) -> bytes:
    return ("[" + ",".join(messages) + "]").encode()


_TS = '"ts":"1772366400.000100"'
_KEPT_SHAPES = {
    "empty_day": b"[]",
    # parse_day rebuilds each `{}` as a new empty dict, far more than its three bytes
    "empty_reactions": _day_file(
        [f'{{"type":"message",{_TS},"reactions":[{"{}," * 20_000}{{}}]}}']
    ),
    "bare_messages": _day_file([f'{{"ts":"1772366400.{i:06d}"}}' for i in range(10_000)]),
    # each message outside a thread on its own UTC day: one `flat` list a message
    "one_day_each": _day_file(
        [f'{{"ts":"{1772366400 + 86400 * i}.000100"}}' for i in range(2_000)]
    ),
    # each reply to a thread of its own: one `replies` list a message
    "one_thread_each": _day_file(
        [f'{{"ts":"1772366400.{i:06d}","thread_ts":"1772300000.{i:06d}"}}' for i in range(5_000)]
    ),
    "object_text": _day_file(
        [f'{{{_TS},"text":{{' + ",".join(f'"k{i}":{{}}' for i in range(10_000)) + "}}"]
    ),
    "wide_text": _day_file(
        [f'{{"type":"message",{_TS},"text":"' + "a" * 200 + '\\ud83d\\ude00"}'] * 2_000
    ),
    "reply_user_ids": _day_file(
        [f'{{{_TS},"reply_users":[' + ",".join(f'"U{i:08d}"' for i in range(10_000)) + "]}"]
    ),
    "nested_lists": _day_file([f'{{{_TS},"reply_users":' + "[" * 50 + "0" + "]" * 50 + "}"] * 400),
}


class _DayFiles:
    """A reader of day files held as bytes, by member name."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def member(self, name: str) -> str:
        return name

    async def read_json(self, member: str, parse: Any) -> Any:
        return parse(self.files[member])


@dataclass
class _DayWalk:
    """What `_Walk._day` reads of its walk."""

    reader: _DayFiles
    parsed: archive_leg._Parsed = field(default_factory=archive_leg._Parsed)
    members: int = 0


async def _kept(walk: _DayWalk, names: list[str]) -> int:
    """The memory the walk's parsed files hold once `names` are read, in order."""
    gc.collect()
    tracemalloc.start()
    try:
        for name in names:
            await archive_leg._Walk._day(walk, name)  # type: ignore[arg-type]
        gc.collect()
        held, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return held


@pytest.mark.parametrize("raw", list(_KEPT_SHAPES.values()), ids=list(_KEPT_SHAPES))
async def test_a_kept_day_file_holds_no_more_memory_than_its_charge(raw: bytes) -> None:
    name = "general/2026-03-01.json"
    walk = _DayWalk(_DayFiles({name: raw}))
    held = await _kept(walk, [name])
    assert list(walk.parsed._held) == [name]
    assert held <= walk.parsed._held[name][1]


async def test_a_window_of_small_day_files_holds_no_more_memory_than_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Files of a few bytes each, empty or one message, many more than the bound keeps.
    monkeypatch.setattr(archive_leg, "REPLY_CACHE_BYTES", 2**20)
    files = {
        f"c{i:05d}/2026-03-01.json": b'[{"ts":"1772366400.%06d"}]' % i if i % 2 else b"[]"
        for i in range(4_000)
    }
    walk = _DayWalk(_DayFiles(files))
    held = await _kept(walk, list(files))
    assert 0 < len(walk.parsed._held) < len(files)
    assert held <= archive_leg.REPLY_CACHE_BYTES


# ---- stops, checkpoints and resumes -----------------------------------------------------


async def test_a_preview_stopped_at_every_day_file_ends_as_one_unstopped_run(w: World) -> None:
    whole = w.job()
    await _leg(w)
    job = w.job()
    w.turn.stop_after = 1
    legs = await _until_previewed(w, job)

    assert legs > 3 and w.turn.continues and w.turn.asked == legs - 1
    stopped, unstopped = w.counts(job), w.counts(whole)
    assert stopped.to_json() == unstopped.to_json()


async def test_an_index_stop_keeps_every_thread_seen_and_the_progress(w: World) -> None:
    job = w.job()
    w.turn.stop_after = 1
    await _leg(w)

    row = w.row(job)
    assert row.state == "previewing" and w.turn.asked == 1 and w.turn.continues
    assert json.loads(row.checkpoint) == {
        "channel": DESIGN,
        "member": D1,
        "phase": "index",
        "failures": 0,
    }
    assert (w.counts(job).days_total, w.counts(job).days_read) == (3, 1)
    # The same-day thread is kept at a stop: a later day's reply still finds its root.
    key = (ORG, NS, NAME, job.job_id)
    assert w.jobs.indexes[key] == {
        "channel": DESIGN,
        "member": D1,
        "index": {ROOT_TS: [str(DAY1), [str(DAY1)]]},
        "days": {},
    }
    # The next leg reads day 3 alone for the index, and keeps going from there.
    w.read.clear()
    await _leg(w)
    assert w.read == ["users.json", "channels.json", D3]
    assert w.jobs.indexes[key]["member"] == D3
    # Its item pass begins with the channel's cross-day index on the row.
    await _leg(w)
    assert w.jobs.indexes[key] == {
        "channel": DESIGN,
        "member": "",
        "index": {ROOT_TS: [str(DAY1), [str(DAY1), str(DAY3)]]},
        "days": {},
    }
    assert json.loads(w.row(job).checkpoint)["phase"] == "items"


async def test_counts_and_position_are_saved_at_most_every_checkpoint_interval(
    w: World,
) -> None:
    job = w.job()
    await _leg(w)
    # A clock that never moves saves nothing before the end.
    assert [k for k, j in w.jobs.inserts if j == job.job_id] == ["job"]

    again = w.job()
    w.clock.step = archive_leg.CHECKPOINT_S
    await _leg(w)
    saved = [r for r in w.jobs.rows if r.job_id == again.job_id]
    progress = [ArchiveCounts.from_json(r.counts).days_read for r in saved]
    assert progress == sorted(progress) and progress[-1] == 3
    assert len(saved) > 2 and saved[-1].state == "previewed"


async def test_a_resumed_channel_the_turn_no_longer_admits_starts_the_preview_over(
    w: World,
) -> None:
    job = w.job()
    w.turn.stop_after = 1
    await _leg(w)
    w.turn.stop_after = None
    w.turn.skips[DESIGN] = "not_read_live"
    await _leg(w)

    counts = w.counts(job)
    assert w.row(job).state == "previewed"
    assert counts.by_channel[DESIGN].reason == "not_read_live"
    assert (counts.channels_importable, counts.messages, counts.documents) == (2, 1, 1)


async def test_a_resumed_channel_the_turn_could_not_settle_pauses_the_job_unadvanced(
    w: World,
) -> None:
    whole = w.job()
    await _leg(w)
    job = w.job()
    w.turn.stop_after = 1
    await _leg(w)
    stopped = w.row(job)
    w.turn.stop_after, w.turn.asked, w.turn.continues = None, 0, False
    w.turn.skips[DESIGN] = "state_unreadable"
    w.read.clear()
    blobs = len(w.uploads.reads)
    await _leg(w)
    await _leg(w)

    # One error on the channel the walk stands in costs no progress: the job waits there,
    # asks for one turn, writes the pause once, and opens no export to find it out.
    row = w.row(job)
    assert (row.state, row.paused_reason) == ("previewing", "state_unreadable")
    assert (row.counts, row.checkpoint) == (stopped.counts, stopped.checkpoint)
    assert (w.turn.asked, w.turn.continues) == (1, True)
    assert [k for k, j in w.jobs.inserts if j == job.job_id].count("job") == 2
    assert w.read == [] and len(w.uploads.reads) == blobs
    del w.turn.skips[DESIGN]
    await _leg(w)
    assert (w.row(job).state, w.row(job).paused_reason) == ("previewed", "")
    assert w.counts(job).to_json() == w.counts(whole).to_json()


async def test_an_item_pass_without_its_index_row_starts_the_preview_over(w: World) -> None:
    whole = w.job()
    await _leg(w)
    job = w.job()
    w.turn.stop_after = 1
    for _ in range(3):
        await _leg(w)
    assert json.loads(w.row(job).checkpoint)["phase"] == "items"
    del w.jobs.indexes[(ORG, NS, NAME, job.job_id)]
    w.turn.stop_after = None
    await _leg(w)

    assert w.counts(job).to_json() == w.counts(whole).to_json()


# ---- the workspace and the export -------------------------------------------------------


async def test_another_workspace_s_export_is_refused_before_any_day_file(w: World) -> None:
    job = w.job(build_export(_fake(), team="T0OTHER01"))
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error, row.team_id) == (
        "refused",
        "archive_wrong_workspace",
        "T0OTHER01",
    )
    assert row.ended_at == NOW
    assert w.read == ["users.json"] and not w.turn.judged and not w.turn.seeded


async def test_an_export_split_evenly_between_two_workspaces_is_refused(w: World) -> None:
    data = _zip({"channels.json": _channels(), "users.json": _users(TEAM, "T0OTHER01")})
    job = w.job(data)
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error, row.team_id) == ("refused", "archive_wrong_workspace", "")


@pytest.mark.parametrize(
    ("members", "reason"),
    [
        ({"users.json": _users(TEAM)}, "no_channels_json"),
        ({"channels.json": _channels()}, "no_users_json"),
        ({"channels.json": {"id": DESIGN}, "users.json": _users(TEAM)}, "channels_not_a_list"),
        (
            {"channels.json": _channels(), "users.json": _users(TEAM), D1: {"ts": "1"}},
            "day_not_a_list",
        ),
    ],
)
async def test_an_export_this_does_not_read_is_refused_with_its_reason(
    w: World, members: dict[str, Any], reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    job = w.job(_zip(members))
    with caplog.at_level(logging.WARNING, logger=archive_leg.__name__):
        await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == ("refused", "archive_unreadable")
    assert w.counts(job).extra["error_reason"] == reason
    assert _warnings(caplog) == [f"job {job.job_id} refused: archive_unreadable {reason}"]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The leg's warnings, from the job id on."""
    return [
        r.getMessage().split(": ", 1)[1]
        for r in caplog.records
        if r.name == archive_leg.__name__ and r.levelno == logging.WARNING
    ]


async def test_a_list_past_the_member_bound_refuses_the_export(w: World) -> None:
    job = w.job()
    w.too_large = {"users.json"}
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == ("refused", "archive_unreadable")
    assert w.counts(job).extra["error_reason"] == "list_too_large"


async def test_stored_parts_that_are_gone_fail_the_job(
    w: World, caplog: pytest.LogCaptureFixture
) -> None:
    job = w.job()
    del w.uploads.originals[(ORG, NS, job.part_sha256[1])]
    with caplog.at_level(logging.WARNING, logger=archive_leg.__name__):
        await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == ("failed", "archive_parts_missing")
    assert w.counts(job).extra["error_reason"] == "part_not_found"
    assert _warnings(caplog) == [f"job {job.job_id} failed: archive_parts_missing part_not_found"]


# ---- pauses, failures and cancels -------------------------------------------------------


async def test_a_fleet_without_the_screen_pauses_the_job_once_and_reads_nothing(
    w: World,
) -> None:
    job = w.job()
    w.screen = False
    await _leg(w)
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.paused_reason) == ("previewing", "screen_unavailable")
    assert [k for k, j in w.jobs.inserts if j == job.job_id] == ["job"]
    assert w.read == []
    w.screen = True
    await _leg(w)
    assert (w.row(job).state, w.row(job).paused_reason) == ("previewed", "")


async def test_a_judge_that_cannot_resolve_names_pauses_the_job(w: World) -> None:
    job = w.job()
    w.turn.pause = "participants_unreadable"
    await _leg(w)
    await _leg(w)

    # The pause is written once, and only its first turn asks for another.
    row = w.row(job)
    assert (row.state, row.paused_reason) == ("previewing", "participants_unreadable")
    assert [k for k, j in w.jobs.inserts if j == job.job_id] == ["job"]
    assert (w.turn.asked, w.turn.continues) == (1, True)


async def test_a_job_fails_after_five_failing_turns_in_a_row(w: World) -> None:
    job = w.job()

    async def broken(channel_id: str, item: Any) -> Judged:
        raise RuntimeError("the judge broke")

    w.turn.judge = broken  # type: ignore[method-assign]
    for n in range(1, LEG_FAILURES_MAX):
        await _leg(w)
        row = w.row(job)
        assert row.state == "previewing" and json.loads(row.checkpoint)["failures"] == n
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == ("failed", "leg_failed")


async def test_a_turn_that_advances_a_member_clears_the_failures(w: World) -> None:
    job = w.job(checkpoint=json.dumps({"failures": 3}))
    w.turn.stop_after = 1
    await _leg(w)

    assert json.loads(w.row(job).checkpoint)["failures"] == 0


async def test_a_cancel_read_at_a_member_boundary_ends_the_job_with_its_counts(
    w: World,
) -> None:
    job = w.job()
    w.clock.step = archive_leg.CANCEL_CHECK_S
    judge = w.turn.judge

    async def cancel_then_judge(channel_id: str, item: Any) -> Judged:
        w.jobs.decisions.setdefault((ORG, NS, NAME, job.job_id), {})["cancel"] = _decision(
            job, "cancel", at=NOW
        )
        return await judge(channel_id, item)

    w.turn.judge = cancel_then_judge  # type: ignore[method-assign]
    await _leg(w)

    row = w.row(job)
    counts = w.counts(job)
    assert (row.state, row.ended_at) == ("cancelled", NOW)
    assert 0 < counts.documents < 4 and counts.days_read < counts.days_total


async def test_the_turn_s_own_errors_end_the_leg_with_nothing_written(w: World) -> None:
    job = w.job()
    w.turn.lost = leases.LeaseLost("lost")
    with pytest.raises(leases.LeaseLost):
        await _leg(w)

    assert w.row(job) == job and w.turn.ended == 1


async def test_a_job_table_that_cannot_be_read_leaves_the_turn_alone(w: World) -> None:
    w.job()
    w.jobs.unreadable = True
    await _leg(w)

    assert w.read == [] and w.turn.legs == 0 and not w.turn.continues


# ---- which job a leg takes, and which it settles ----------------------------------------


def _decision(job: JobRow, kind: str, *, at: datetime, reason: str = "") -> DecisionRow:
    return DecisionRow(
        org=job.org,
        namespace=job.namespace,
        source_name=job.source_name,
        source_id=job.source_id,
        job_id=job.job_id,
        row_kind=kind,
        decided_by="human:ana@acme.example.com",
        created_at=at,
        reason=reason,
    )


async def test_a_cancelled_preview_is_settled_without_a_leg(w: World) -> None:
    job = w.job()
    w.jobs.decisions[(ORG, NS, NAME, job.job_id)] = {
        "cancel": _decision(job, "cancel", at=NOW - timedelta(minutes=5))
    }
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.ended_at) == ("cancelled", NOW)
    assert w.turn.legs == 0 and w.read == []


STALE = NOW - JOB_STALL - timedelta(hours=1)


@pytest.mark.parametrize(
    ("state", "decision", "checkpoint", "settled"),
    [
        ("previewing", "", {}, ("failed", "job_stalled")),
        ("running", "", {}, ("failed", "job_stalled")),
        ("running", "cancel", {}, ("cancelled", "")),
        ("done", "undo", {}, ("done", "")),
        ("undoing", "", {"undo_from": "failed"}, ("failed", "")),
        # No ended state recorded to go back to: left as it is.
        ("undoing", "", {}, ("undoing", "")),
    ],
    ids=["preview", "run", "cancel", "undo_queued", "undoing", "undoing_unrecorded"],
)
async def test_a_stalled_job_is_settled_by_how_it_stalled(
    w: World,
    state: str,
    decision: str,
    checkpoint: dict[str, Any],
    settled: tuple[str, str],
) -> None:
    job = w.job(state=state, changed_at=STALE, checkpoint=json.dumps(checkpoint))
    if decision:
        w.jobs.decisions[(ORG, NS, NAME, job.job_id)] = {
            decision: _decision(job, decision, at=STALE)
        }
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == settled
    assert w.turn.legs == 0 and w.read == []


async def test_a_stalled_undo_gets_its_ended_state_back_and_takes_the_undo_up(w: World) -> None:
    job = w.job(state="done", changed_at=STALE, counts='{"documents":3}')
    w.jobs.decisions[(ORG, NS, NAME, job.job_id)] = {"undo": _decision(job, "undo", at=STALE)}
    await _leg(w)

    row = w.row(job)
    assert row.state == "done" and w.counts(job).documents == 3
    assert json.loads(row.checkpoint) == {"undo_of": STALE.isoformat()}
    ((event, kw),) = w.audits
    assert event == "knowledge.source.archive_import.ended" and kw["actor"] == SYNC_WORKER_ACTOR
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": job.job_id,
        "state": "done",
        "undo": "stalled",
    }


async def test_a_job_in_a_state_this_build_does_not_know_holds_its_source(w: World) -> None:
    unknown = w.job(state="verifying", created_at=NOW - timedelta(hours=3))
    later = w.job()
    await _leg(w)

    assert w.row(unknown) == unknown and w.row(later) == later
    assert w.jobs.rows == [] and w.turn.legs == 0 and not w.turn.continues


async def test_the_oldest_previewing_job_goes_first(w: World) -> None:
    newer = w.job()
    older = w.job(created_at=NOW - timedelta(hours=2))
    await _leg(w)

    assert (w.row(older).state, w.row(newer).state) == ("previewed", "previewing")


async def test_a_job_of_an_earlier_source_of_the_name_is_left_alone(w: World) -> None:
    job = w.job(source_id=OTHER_SID)
    await _leg(w)

    assert w.row(job) == job and w.turn.legs == 0


# ---- the leg slot, the pass's leg time and the fleet ------------------------------------


async def test_a_leg_finding_the_slot_held_asks_for_a_turn_and_reads_nothing(w: World) -> None:
    job = w.job()
    async with archive_leg._LEG_SLOT:
        await _leg(w)

    assert w.row(job) == job and w.read == []
    assert (w.turn.asked, w.turn.continues, w.turn.legs) == (1, True, 0)


async def test_two_turns_never_run_two_legs_at_once(w: World) -> None:
    first = w.job()
    other_src = replace(w.turn.src, name="ops-chat", source_id=OTHER_SID)
    second = w.job(source_name="ops-chat", source_id=OTHER_SID)
    other = ArchiveTurnFake(other_src)
    await asyncio.gather(_leg(w), archive_leg.run_leg(other))

    # The turn that found the slot held read nothing and asked for a turn.
    assert (w.row(first).state, w.row(second).state) == ("previewed", "previewing")
    assert (w.turn.asked, other.asked, other.continues, other.legs) == (0, 1, True, 0)
    assert not archive_leg._LEG_SLOT.locked()


async def test_a_pass_with_no_leg_time_left_asks_for_a_turn_and_reads_nothing(w: World) -> None:
    job = w.job()
    w.turn.leg_s = 0
    await _leg(w)

    assert w.row(job) == job and w.read == []
    assert (w.turn.asked, w.turn.continues, w.turn.ended) == (1, True, 0)


@pytest.mark.parametrize("stop", ["at_a_day_file", "no_leg_time"])
async def test_a_refused_request_for_the_next_turn_fails_no_turn_of_the_job(
    w: World, stop: str, caplog: pytest.LogCaptureFixture
) -> None:
    # The turn still leaves its work to the next one, and the job keeps the position its
    # stop saved, no failure counted on it: the sync pass takes it up.
    job = w.job()
    w.turn.refused = OverloadedError("the namespace's sources are busy; retry")
    if stop == "no_leg_time":
        w.turn.leg_s = 0
    else:
        w.turn.stop_after = 1
    with caplog.at_level(logging.WARNING, logger=archive_leg.__name__):
        await _leg(w)

    row = w.row(job)
    assert (w.turn.asked, w.turn.continues) == (1, True)
    assert _warnings(caplog) == ["next turn not asked: OverloadedError"]
    if stop == "no_leg_time":
        assert row == job and w.read == []
    else:
        assert (row.state, json.loads(row.checkpoint)) == (
            "previewing",
            {"channel": DESIGN, "member": D1, "phase": "index", "failures": 0},
        )


async def test_a_source_with_no_job_to_preview_asks_for_nothing(w: World) -> None:
    w.job(state="done")
    await _leg(w)

    assert (w.turn.asked, w.turn.continues, w.turn.legs) == (0, False, 0)


@pytest.mark.parametrize("ready", [True, False])
async def test_the_leg_opens_once_every_process_runs_the_job_table(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return ready

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at_cached)
    assert await archive_leg.leg_open() is ready
    assert asked == [ARCHIVE_IMPORT_MIGRATION]
