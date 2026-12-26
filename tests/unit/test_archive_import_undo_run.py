"""The archive import leg's undo (`server/knowledge/app/archive_leg.py`) over job rows and
documents held in memory: it retires each copy the job wrote that still carries it at the
revision it read, keeps one live sync rewrote or a legal hold covers, spends the leg's own
allowance across turns, resumes after a crash with no count lost, and ends `undone` with
its figures counted again from the store, audited and measured."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import archive_leg
from server.knowledge.domain.archive_jobs import (
    JOB_STALL,
    LEG_FAILURES_MAX,
    DecisionRow,
    JobRow,
    UndoCounts,
    effective_state,
    new_job_id,
)
from server.knowledge.domain.slack import day_address
from server.knowledge.domain.slack_archive import ArchiveCounts, job_prefix
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
from server.knowledge.store import documents
from server.observability import metrics
from tests.unit.archive_jobs_fake import FakeCopy
from tests.unit.slack_fake import TEAM
from tests.unit.test_archive_import_preview import NAME, NOW, NS, ORG, SID, World, _decision, _leg
from tests.unit.test_archive_import_preview import w as w  # the fixture

PREFIX = job_prefix(TEAM)
UNDO_AT = NOW - timedelta(minutes=5)


@pytest.fixture
def u(w: World) -> World:
    """The world with the turn's removals made in the jobs' documents."""
    w.turn.documents = w.jobs.copies
    w.turn.removed_at = NOW
    return w


@pytest.fixture
def owed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The addresses whose publication is owed: none unless a test adds one."""
    found: list[str] = []

    async def copies_owed(*args: Any, **kw: Any) -> list[str]:
        return list(found)

    monkeypatch.setattr(documents, "copies_owed", copies_owed)
    return found


@pytest.fixture
def measured(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    monkeypatch.setattr(metrics, "record_archive_job", lambda **kw: jobs.append(kw))
    return jobs


def _addresses(n: int, channel: str = "C0000001") -> list[str]:
    return [day_address(TEAM, channel, date(2026, 3, 1) + timedelta(days=i)) for i in range(n)]


def _queued(w: World, uris: list[str], *, state: str = "done", **over: Any) -> JobRow:
    """A job that wrote `uris` and ended `state`, with an undo of them confirmed."""
    at = NOW - timedelta(hours=2)
    job = JobRow(
        **{
            "org": ORG,
            "namespace": NS,
            "source_name": NAME,
            "source_id": SID,
            "job_id": new_job_id(),
            "state": state,
            "created_at": at,
            "changed_at": at,
            "ended_at": at,
            "team_id": TEAM,
            "counts": json.dumps({"documents": len(uris)}),
            **over,
        }
    )
    for uri in uris:
        w.jobs.copies[uri] = FakeCopy(job.job_id)
    return w.jobs.seed(job, _undo(job, len(uris), at=UNDO_AT))


def _undo(job: JobRow, documents: int, *, at: datetime) -> DecisionRow:
    return replace(
        _decision(job, "undo", at=at),
        preview=json.dumps({"as_of": "2026-12-13T11:55:00.000Z", "documents": documents}),
        decided_sha256="ab" * 32,
    )


def _figures(w: World, job: JobRow) -> UndoCounts | None:
    return UndoCounts.of(json.loads(w.row(job).counts))


def _live(w: World, uris: list[str]) -> list[str]:
    return [uri for uri in uris if w.jobs.copies[uri].removed_at is None]


async def _until_undone(w: World, job: JobRow, *, left: int | None = None, legs: int = 20) -> int:
    for n in range(1, legs + 1):
        w.turn.left = left
        await _leg(w)
        if w.row(job).state != "undoing":
            return n
    raise AssertionError("the undo never ended")


async def test_an_undo_retires_each_copy_the_job_wrote_and_ends_undone(
    u: World, measured: list[dict[str, Any]]
) -> None:
    uris = _addresses(3)
    job = _queued(u, uris)
    u.jobs.copies[uris[1]].revision = 4  # a copy the job wrote again
    others = {
        f"{PREFIX}C0000001/day/2026-04-01": FakeCopy("ai_" + "e" * 24),  # another job's
        f"{PREFIX}C0000001/day/2026-04-02": FakeCopy(""),  # live sync's
        f"{job_prefix('T0999')}C0000001/day/2026-03-01": FakeCopy(job.job_id),  # outside
    }
    u.jobs.copies.update(others)

    await _leg(u)

    row = u.row(job)
    assert (row.state, row.ended_at, row.changed_at) == ("undone", NOW, NOW)
    assert u.turn.retired == [(uris[0], 1), (uris[1], 4), (uris[2], 1)]
    assert _live(u, uris) == [] and all(c.removed_at is None for c in others.values())
    assert u.turn.writes == []  # an undo writes no document
    # The undo's figures beside the import's own, and the undo taken up.
    assert ArchiveCounts.from_json(row.counts).documents == 3
    assert _figures(u, job) == UndoCounts(documents=3, removed=3, outcome="undone")
    assert json.loads(row.checkpoint) == {"undo_of": UNDO_AT.isoformat()}
    assert effective_state(u.jobs.of(job.job_id), NOW) == "undone"
    # Taken up first: the state it came from, the undo it took up and when it started.
    taken = next(r for r in u.jobs.rows if r.state == "undoing")
    cp = json.loads(taken.checkpoint)
    assert (cp["undo_from"], cp["undo_of"], cp["undo_started_at"]) == (
        "done",
        UNDO_AT.isoformat(),
        NOW.isoformat(),
    )
    # Every read bounded by the export's prefix and the source's tag.
    assert {r[1:] for r in u.jobs.copy_reads} == {(NS, PREFIX, source_tag(NAME), job.job_id)}
    ((event, kw),) = u.audits
    assert event == "knowledge.source.archive_import.ended" and kw["actor"] == SYNC_WORKER_ACTOR
    assert kw["subject"] == {
        "source_name": NAME,
        "job_id": job.job_id,
        "state": "undone",
        "undo": {"documents": 3, "removed": 3, "held": 0, "rewritten": 0, "outcome": "undone"},
    }
    assert measured == [{"state": "undone", "seconds": 0.0}]
    assert not u.turn.continues


async def test_a_copy_live_sync_rewrote_is_kept_and_counted_rewritten(u: World) -> None:
    uris = _addresses(4)
    job = _queued(u, uris)
    u.jobs.copies[uris[0]] = FakeCopy("")  # rewritten before the undo started
    u.turn.rewrites = {uris[2]}  # rewritten after its page read it

    await _leg(u)

    assert u.row(job).state == "undone"
    assert u.jobs.copies[uris[2]] == FakeCopy("", 2)
    assert _live(u, uris) == [uris[0], uris[2]]
    assert _figures(u, job) == UndoCounts(documents=4, removed=2, rewritten=2, outcome="undone")


async def test_a_held_copy_is_kept_until_an_undo_after_its_release(
    u: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = _addresses(3)
    job = _queued(u, uris)
    u.turn.held_uris = {uris[1]}

    await _leg(u)

    assert _live(u, uris) == [uris[1]]
    assert _figures(u, job) == UndoCounts(documents=3, removed=2, held=1, outcome="undone")
    assert u.row(job).state == "undone"

    # Released, then undone again an hour on: its figures are its own.
    then = NOW + timedelta(hours=1)
    monkeypatch.setattr(archive_leg, "_now", lambda: then)
    u.turn.held_uris, u.turn.removed_at = set(), then
    later = _undo(u.row(job), 1, at=then - timedelta(minutes=1))
    u.jobs.seed(u.row(job), later)
    assert effective_state(u.jobs.of(job.job_id), then) == "undo_queued"
    await _leg(u)

    assert _live(u, uris) == []
    assert _figures(u, job) == UndoCounts(documents=1, removed=1, outcome="undone")
    assert json.loads(u.row(job).checkpoint) == {"undo_of": later.created_at.isoformat()}


async def test_an_undo_spends_its_own_allowance_and_goes_on_next_turn(u: World) -> None:
    uris = _addresses(5)
    job = _queued(u, uris)

    u.turn.left = 2
    await _leg(u)

    assert (u.row(job).state, len(_live(u, uris))) == ("undoing", 3)
    assert (u.turn.asked, u.turn.continues) == (1, True)
    figures = _figures(u, job)
    assert figures is not None and figures.removed == 2
    assert json.loads(u.row(job).checkpoint)["after"] == uris[1]

    assert await _until_undone(u, job, left=2) == 2
    assert _live(u, uris) == [] and [uri for uri, _ in u.turn.retired] == uris
    assert _figures(u, job) == UndoCounts(documents=5, removed=5, outcome="undone")


async def test_a_stop_saves_nothing_new_and_asks_for_the_next_turn(u: World) -> None:
    uris = _addresses(2)
    job = _queued(u, uris)
    u.turn.stop_after = 1

    await _leg(u)

    assert u.row(job).state == "undoing" and _live(u, uris) == uris
    assert (u.turn.asked, u.turn.continues) == (1, True)


async def test_a_crash_mid_batch_resumes_and_the_end_counts_every_removal(u: World) -> None:
    uris = _addresses(4)
    job = _queued(u, uris)
    u.turn.fail_after = 2  # the process stops before its first save

    await _leg(u)

    row = u.row(job)
    assert row.state == "undoing" and json.loads(row.checkpoint)["failures"] == 1
    figures = _figures(u, job)
    assert figures is not None and figures.removed == 0  # the batch was not saved
    assert len(_live(u, uris)) == 2

    u.turn.fail_after = None
    await _leg(u)

    assert u.row(job).state == "undone" and _live(u, uris) == []
    assert _figures(u, job) == UndoCounts(documents=4, removed=4, outcome="undone")
    assert [uri for uri, _ in u.turn.retired] == uris  # none removed twice


async def test_an_undo_failing_every_turn_gives_the_job_its_ended_state_back(u: World) -> None:
    uris = _addresses(2)
    job = _queued(u, uris, state="cancelled")
    u.turn.fail_after = 0

    for _ in range(LEG_FAILURES_MAX):
        await _leg(u)

    row = u.row(job)
    assert row.state == "cancelled" and _live(u, uris) == uris
    assert effective_state(u.jobs.of(job.job_id), NOW) == "cancelled"  # no undo pending
    assert _figures(u, job) == UndoCounts(documents=2, outcome="failed")
    (event, kw) = u.audits[-1]
    assert event == "knowledge.source.archive_import.ended"
    assert kw["subject"]["undo"] == "failed" and kw["subject"]["state"] == "cancelled"


async def test_a_later_undo_counts_its_own_failed_turns(
    u: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = _addresses(2)
    job = _queued(u, uris, state="cancelled")
    u.turn.fail_after = 0
    for _ in range(LEG_FAILURES_MAX):
        await _leg(u)
    assert "failures" not in json.loads(u.row(job).checkpoint)

    # Undone again, and the first take-up of it fails.
    u.turn.fail_after = None
    u.jobs.decisions[(ORG, NS, NAME, job.job_id)]["undo"] = _undo(u.row(job), 2, at=NOW)
    take_up = archive_leg._take_up_undo
    failing = [RuntimeError("the take-up write failed")]

    async def failing_once(job: Any) -> None:
        if failing:
            raise failing.pop()
        await take_up(job)

    monkeypatch.setattr(archive_leg, "_take_up_undo", failing_once)
    await _leg(u)

    assert effective_state(u.jobs.of(job.job_id), NOW) == "undo_queued"
    assert json.loads(u.row(job).checkpoint)["failures"] == 1

    await _leg(u)

    assert u.row(job).state == "undone" and _live(u, uris) == []
    assert _figures(u, job) == UndoCounts(documents=2, removed=2, outcome="undone")


@pytest.mark.parametrize("taken", [False, True], ids=["undo_queued", "undoing"])
async def test_a_stalled_undo_gives_the_job_its_ended_state_back_and_says_so(
    u: World, monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    uris = _addresses(3)
    job = _queued(u, uris)
    if taken:  # taken up, one copy removed, then no turn for JOB_STALL
        u.turn.left = 1
        await _leg(u)
    then = NOW + JOB_STALL + timedelta(hours=1)
    monkeypatch.setattr(archive_leg, "_now", lambda: then)

    await _leg(u)

    assert u.row(job).state == "done" and len(_live(u, uris)) == 3 - int(taken)
    assert effective_state(u.jobs.of(job.job_id), then) == "done"  # no undo pending
    assert _figures(u, job) == UndoCounts(documents=3, removed=int(taken), outcome="stalled")
    (event, kw) = u.audits[-1]
    assert event == "knowledge.source.archive_import.ended"
    assert kw["subject"]["undo"] == "stalled" and kw["subject"]["state"] == "done"


async def test_the_end_waits_for_the_job_s_addresses_to_be_published(
    u: World, owed: list[str]
) -> None:
    uris = _addresses(2)
    job = _queued(u, uris)
    owed.append(uris[0])

    await _leg(u)

    row = u.row(job)
    assert (row.state, row.paused_reason) == ("undoing", "publication_pending")
    assert _live(u, uris) == [] and u.turn.asked == 1

    # A pause that persists asks no turn of its own: the sync passes take it up.
    await _leg(u)

    assert u.row(job) == row and u.turn.asked == 1

    owed.clear()
    await _leg(u)

    assert u.row(job).state == "undone"
    assert _figures(u, job) == UndoCounts(documents=2, removed=2, outcome="undone")


@pytest.mark.parametrize("taken", [False, True], ids=["undo_queued", "undoing"])
async def test_a_leg_without_the_undo_leaves_a_waiting_or_running_one_untouched(
    u: World, monkeypatch: pytest.MonkeyPatch, taken: bool
) -> None:
    """A build before the undo drives previews and imports alone: its leg reads both undo
    states as known and passes them by, so only a turn of a build that undoes moves one."""
    uris = _addresses(3)
    job = _queued(u, uris)
    if taken:  # taken up and one copy removed by a turn of this build
        u.turn.left = 1
        await _leg(u)
        assert effective_state(u.jobs.of(job.job_id), NOW) == "undoing"
    state, written, retired = u.row(job), len(u.jobs.inserts), list(u.turn.retired)
    monkeypatch.setattr(archive_leg, "_DRIVEN", frozenset({"previewing", "queued", "running"}))

    await _leg(u)

    assert u.row(job) == state and len(u.jobs.inserts) == written
    assert u.turn.retired == retired and len(_live(u, uris)) == 3 - int(taken)
