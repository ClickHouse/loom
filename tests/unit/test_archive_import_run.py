"""The archive import leg's run of a confirmed job (`server/knowledge/app/archive_leg.py`)
over the exports, parts and job rows the preview tests use, and a sync turn's view whose
writes land in memory (`ArchiveTurnFake.write`): each day file's channel-day before its
threads, counts equal to the preview's, a stop or a killed process resumed with no write
made twice and no message measured twice, another job's copies left as they are, refused
writes counted, the leg's own allowance, a cancel at a member boundary or one that raced
the start, and every end audited and measured."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.knowledge.app import archive_import, archive_leg, screening
from server.knowledge.domain.archive_jobs import (
    LEG_FAILURES_MAX,
    JobRow,
    effective_state,
    holds_parts,
    is_active,
)
from server.knowledge.domain.slack_archive import (
    ArchiveCounts,
    ArchiveItem,
    ArchiveUser,
    Judged,
    WriteOutcome,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.observability import metrics
from tests.unit.test_archive_import_preview import (
    D1,
    D3,
    DESIGN_DAY1,
    DESIGN_DAY3,
    NAME,
    NOW,
    NS,
    ORG,
    R2,
    RANDOM,
    RANDOM_DAY2,
    THREAD,
    World,
    _decision,
    _leg,
)
from tests.unit.test_archive_import_preview import w as w  # the fixture


@dataclass
class _Measured:
    imports: list[dict[str, Any]] = field(default_factory=list)
    jobs: list[dict[str, Any]] = field(default_factory=list)

    def messages(self, outcome: str, reason: str = "") -> int:
        return sum(
            c["messages"] for c in self.imports if (c["outcome"], c["reason"]) == (outcome, reason)
        )


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> _Measured:
    m = _Measured()
    monkeypatch.setattr(metrics, "record_archive_import", lambda **kw: m.imports.append(kw))
    monkeypatch.setattr(metrics, "record_archive_job", lambda **kw: m.jobs.append(kw))
    return m


async def _confirmed(w: World, **over: Any) -> JobRow:
    """A job of the `_fake()` export previewed by a leg, then confirmed."""
    job = w.job(**over)
    await _leg(w)
    row = w.row(job)
    assert row.state == "previewed"
    w.jobs.decisions.setdefault((ORG, NS, NAME, row.job_id), {})["confirm"] = _decision(
        row, "confirm", at=NOW
    )
    w.turn.judged.clear()
    w.read.clear()
    w.audits.clear()
    return row


async def _until_ended(w: World, job: JobRow, legs: int = 40, left: int | None = None) -> int:
    for n in range(1, legs + 1):
        w.turn.left = left
        await _leg(w)
        if w.row(job).state not in ("running", "previewed"):
            return n
    raise AssertionError("the import never ended")


def _run_counts(w: World, job: JobRow) -> tuple[ArchiveCounts, Any]:
    """The run's counts, and its `changed_channels` taken out of them."""
    counts = w.counts(job)
    return counts, counts.extra.pop("changed_channels", None)


def _ended(w: World) -> list[dict[str, Any]]:
    return [kw["subject"] for e, kw in w.audits if e == "knowledge.source.archive_import.ended"]


# ---- a whole import ---------------------------------------------------------------------


async def test_an_import_writes_each_day_s_channel_day_before_its_threads_and_ends_done(
    w: World, measured: _Measured
) -> None:
    job = await _confirmed(w)
    assert effective_state(w.jobs.of(job.job_id), NOW) == "queued"
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.error, row.ended_at, row.started_at) == ("done", "", NOW, NOW)
    assert row.checkpoint == "{}"
    jid = job.job_id
    assert w.turn.writes == [
        (DESIGN_DAY1, jid),
        (THREAD, jid),
        (DESIGN_DAY3, jid),
        (RANDOM_DAY2, jid),
    ]
    # The run's figures are the preview's: nothing moved between them.
    counts, changed = _run_counts(w, job)
    assert changed == [] and counts.to_json() == row.preview
    assert archive_import.view(w.jobs.of(jid), NOW).changed_channels == []
    # The start reset the preview's counts, so the end's figures are the run's own.
    started = next(r for r in w.jobs.rows if r.job_id == jid and r.state == "running")
    assert (started.counts, started.checkpoint, started.started_at) == ("{}", "{}", NOW)
    ((ended, kw),) = [(e, kw) for e, kw in w.audits]
    assert ended == "knowledge.source.archive_import.ended" and kw["actor"] == SYNC_WORKER_ACTOR
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": jid,
        "state": "done",
        "error": "",
        "documents": 4,
        "messages": 6,
        "skipped": {},
    }
    assert measured.jobs == [{"state": "done", "seconds": 0.0}]
    assert measured.messages("written") == 6
    assert sum(c.get("documents", 0) for c in measured.imports) == 4


async def test_a_previewed_job_nobody_confirmed_is_not_imported(w: World) -> None:
    job = w.job()
    await _leg(w)
    await _leg(w)

    assert w.row(job).state == "previewed" and w.turn.writes == []


async def test_an_ended_import_holds_no_slot_and_no_parts(w: World) -> None:
    job = await _confirmed(w)
    await _leg(w)

    state = effective_state(w.jobs.of(job.job_id), NOW)
    assert state == "done" and not is_active(state) and not holds_parts(state)


async def test_an_import_saves_after_each_day_file_it_wrote_from(w: World) -> None:
    job = await _confirmed(w)
    await _leg(w)  # a clock that never moves: no save is due by time

    saved = [
        json.loads(r.checkpoint).get("member")
        for r in w.jobs.rows
        if r.job_id == job.job_id and r.state == "running" and r.checkpoint != "{}"
    ]
    assert saved == [D1, D3, R2]


# ---- stops and resumes ------------------------------------------------------------------


async def test_an_import_stopped_at_every_member_writes_each_document_once(w: World) -> None:
    job = await _confirmed(w)
    w.turn.stop_after = 1
    legs = await _until_ended(w, job)

    assert legs > 3 and w.row(job).state == "done"
    assert sorted(w.turn.writes) == sorted(set(w.turn.writes)) and len(w.turn.writes) == 4
    counts, changed = _run_counts(w, job)
    assert changed == [] and counts.to_json() == w.row(job).preview


@pytest.mark.parametrize("step", [0.0, archive_leg.CHECKPOINT_S])
async def test_a_process_killed_mid_import_resumes_without_writing_twice(
    w: World, measured: _Measured, step: float
) -> None:
    job = await _confirmed(w)
    w.clock.step = step  # a moving clock saves at each member, a still one only after writes
    w.turn.fail_after = 2  # the day-3 channel-day's write never returns
    await _leg(w)

    row = w.row(job)
    assert row.state == "running" and json.loads(row.checkpoint)["failures"] == 1
    assert [uri for uri, _ in w.turn.writes] == [DESIGN_DAY1, THREAD]

    w.turn.fail_after = None
    await _leg(w)

    assert w.row(job).state == "done"
    assert [uri for uri, _ in w.turn.writes] == [DESIGN_DAY1, THREAD, DESIGN_DAY3, RANDOM_DAY2]
    counts, changed = _run_counts(w, job)
    assert changed == [] and counts.to_json() == w.row(job).preview
    assert measured.messages("written") == 6


async def test_a_day_file_walked_again_after_a_kill_is_measured_once(
    w: World, measured: _Measured
) -> None:
    job = await _confirmed(w)
    w.turn.verdicts[DESIGN_DAY3] = Judged("excluded")  # day 3 writes nothing: no save
    w.turn.fail_after = 2  # random's day-2 write never returns
    await _leg(w)
    assert measured.messages("skipped", "excluded") == 0  # walked, never saved

    w.turn.fail_after = None
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert w.row(job).state == "done" and counts.skipped == {"excluded": 1}
    assert measured.messages("skipped", "excluded") == 1
    assert measured.messages("written") == counts.messages - 1 == 5
    assert sum(c.get("documents", 0) for c in measured.imports) == counts.documents == 3


async def test_the_leg_s_allowance_stops_it_and_the_next_turn_goes_on(w: World) -> None:
    job = await _confirmed(w)
    w.turn.left = 2
    await _leg(w)

    row = w.row(job)
    assert row.state == "running" and w.turn.asked == 1 and w.turn.continues
    assert [uri for uri, _ in w.turn.writes] == [DESIGN_DAY1, THREAD]
    assert json.loads(row.checkpoint)["member"] == D1

    await _until_ended(w, job, left=2)
    assert w.row(job).state == "done" and len(w.turn.writes) == 4


# ---- what a write meets -----------------------------------------------------------------


async def test_a_second_import_of_the_same_export_writes_nothing(w: World) -> None:
    first = await _confirmed(w)
    await _leg(w)
    second = await _confirmed(w)
    await _leg(w)

    assert {job for _, job in w.turn.writes} == {first.job_id}
    counts, _ = _run_counts(w, second)
    assert (w.row(second).state, counts.documents) == ("done", 0)
    assert counts.skipped == {"already_imported": 6}


async def test_refused_writes_are_counted_and_the_import_still_ends_done(
    w: World, measured: _Measured
) -> None:
    job = await _confirmed(w)
    w.turn.refuse = {THREAD: "secret_refused", RANDOM_DAY2: "write_refused"}
    await _leg(w)

    counts, changed = _run_counts(w, job)
    assert w.row(job).state == "done" and changed == []
    assert counts.skipped == {"secret_refused": 3, "write_refused": 1}
    assert (counts.messages, counts.documents) == (6, 2)
    assert {uri for uri, _ in w.turn.writes} == {DESIGN_DAY1, DESIGN_DAY3}
    assert measured.messages("skipped", "secret_refused") == 3
    assert measured.messages("skipped", "write_refused") == 1
    assert measured.messages("written") == 2
    (subject,) = _ended(w)
    assert subject["skipped"] == {"secret_refused": 3, "write_refused": 1}


async def test_a_live_copy_written_since_the_turn_started_holds_its_address(w: World) -> None:
    job = await _confirmed(w)
    w.turn.refuse = {DESIGN_DAY3: "exists_live"}
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert counts.skipped == {"exists_live": 1} and counts.documents_held_live == 1
    assert DESIGN_DAY3 not in {uri for uri, _ in w.turn.writes}


async def test_an_import_takes_the_source_s_room_as_it_writes(w: World) -> None:
    job = await _confirmed(w)
    w.turn.room_left = 3
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert counts.documents == 3 and w.turn.room_left == 0
    assert counts.skipped == {"source_full": 1}
    assert RANDOM_DAY2 not in {uri for uri, _ in w.turn.writes}


async def test_a_copy_the_import_wrote_before_a_kill_takes_no_room_again(w: World) -> None:
    job = await _confirmed(w)
    # The kill came after the write that filled the source, before its day file's save:
    # the copy carries this job, and the room counted from the stored copies is spent.
    w.turn.copies[DESIGN_DAY1] = job.job_id
    w.turn.room_left = 0
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert counts.documents == 1 and w.turn.writes == []
    assert set(counts.skipped) == {"source_full"}


async def test_an_import_takes_the_org_s_room_as_it_writes(w: World) -> None:
    job = await _confirmed(w)
    w.turn.room_left, w.turn.org_room_left = 5, 3
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert counts.documents == 3 and w.turn.org_room_left == 0
    assert counts.skipped == {"org_full": 1}
    assert RANDOM_DAY2 not in {uri for uri, _ in w.turn.writes}


async def test_a_write_past_the_org_s_limit_is_counted_org_full(w: World) -> None:
    job = await _confirmed(w)
    w.turn.refuse = {DESIGN_DAY3: "org_full"}
    await _leg(w)

    counts, _ = _run_counts(w, job)
    assert counts.skipped == {"org_full": 1}
    assert DESIGN_DAY3 not in {uri for uri, _ in w.turn.writes}


async def test_a_channel_whose_answer_moved_since_the_preview_is_named(w: World) -> None:
    job = await _confirmed(w)
    w.turn.skips[RANDOM] = "archived"
    await _leg(w)

    counts, changed = _run_counts(w, job)
    assert w.row(job).state == "done" and changed == [RANDOM]
    assert counts.by_channel[RANDOM].reason == "archived"
    assert archive_import.view(w.jobs.of(job.job_id), NOW).changed_channels == [RANDOM]
    assert RANDOM_DAY2 not in {uri for uri, _ in w.turn.writes}


async def test_a_cancel_mid_import_ends_it_with_what_it_wrote(
    w: World, measured: _Measured
) -> None:
    job = await _confirmed(w)
    w.clock.step = archive_leg.CANCEL_CHECK_S
    write = w.turn.write

    async def cancel_then_write(
        channel_id: str, item: ArchiveItem, judged: Judged, *, job_id: str
    ) -> WriteOutcome:
        w.jobs.decisions[(ORG, NS, NAME, job.job_id)]["cancel"] = _decision(job, "cancel", at=NOW)
        return await write(channel_id, item, judged, job_id=job_id)

    w.turn.write = cancel_then_write  # type: ignore[method-assign]
    await _leg(w)

    row = w.row(job)
    counts, _ = _run_counts(w, job)
    assert (row.state, row.ended_at) == ("cancelled", NOW)
    assert 0 < counts.documents < 4 and len(w.turn.writes) == counts.documents
    (subject,) = _ended(w)
    assert (subject["state"], subject["documents"]) == ("cancelled", counts.documents)
    assert measured.jobs == [{"state": "cancelled", "seconds": 0.0}]
    assert counts.days_read < counts.days_total


async def test_a_cancel_that_read_the_job_queued_ends_it_before_any_write(
    w: World, measured: _Measured, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = await _confirmed(w)

    async def cancel_then_open() -> bool:
        # Between the leg's read of the job and its start, a cancel reads the job queued
        # and answers it cancelled.
        w.jobs.decisions[(ORG, NS, NAME, job.job_id)]["cancel"] = _decision(job, "cancel", at=NOW)
        return True

    monkeypatch.setattr(screening, "screen_open", cancel_then_open)
    await _leg(w)

    row = w.row(job)
    assert (row.state, row.ended_at) == ("cancelled", NOW)
    assert w.turn.writes == [] and w.read == []  # the export was never opened
    (subject,) = _ended(w)
    assert (subject["state"], subject["documents"]) == ("cancelled", 0)
    assert measured.jobs == [{"state": "cancelled", "seconds": 0.0}]


async def test_a_cancel_written_after_the_start_s_read_is_read_at_the_first_day_file(
    w: World,
) -> None:
    job = await _confirmed(w)
    seed = w.turn.seed_users

    def cancel_then_seed(users: Mapping[str, ArchiveUser]) -> None:
        w.jobs.decisions[(ORG, NS, NAME, job.job_id)]["cancel"] = _decision(job, "cancel", at=NOW)
        seed(users)

    w.turn.seed_users = cancel_then_seed  # type: ignore[method-assign]
    await _leg(w)  # a clock that never moves: no cancel read is due by time

    assert w.row(job).state == "cancelled"
    assert w.turn.writes == [] and w.read == ["users.json", "channels.json", D1]


async def test_a_failing_import_ends_failed_audited_and_measured(
    w: World, measured: _Measured
) -> None:
    job = await _confirmed(w)
    w.turn.fail_after = 0
    for _ in range(LEG_FAILURES_MAX):
        await _leg(w)

    row = w.row(job)
    assert (row.state, row.error) == ("failed", "leg_failed")
    # The failed turns are the run's: a later undo of the job counts its own from none.
    assert "failures" not in json.loads(row.checkpoint)
    (subject,) = _ended(w)
    assert (subject["state"], subject["error"]) == ("failed", "leg_failed")
    assert measured.jobs == [{"state": "failed", "seconds": 0.0}]
