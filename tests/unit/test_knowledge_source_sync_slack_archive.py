"""A `slack` source's sync turn previews its archive import after the live legs
(`source_sync_slack._ArchiveSide`), over a fake Slack, an export built from it and job
rows held in memory: channels are admitted by the statuses the turn probed, the floor is
the channel's own, live sync's rules judge with nothing written, the leg asks Slack
nothing, and a leg cut short by its pass's leg time asks for the next turn. The export's
names stand in for a member lookup that turn alone."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.clients import slack as slack_client
from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import (
    archive_leg,
    screening,
    source_exclusions,
    source_push,
    source_sync,
    source_sync_slack,
)
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.archive_jobs import JobRow, new_job_id
from server.knowledge.domain.slack import Person
from server.knowledge.domain.slack_archive import ArchiveCounts
from server.knowledge.domain.source_exclusions import UNREADABLE as EXCLUSIONS_UNREADABLE
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit import test_knowledge_source_slack as slack_tests
from tests.unit.archive_jobs_fake import FakeJobs
from tests.unit.slack_archive_fake import FakeUploads, build_export, split
from tests.unit.slack_fake import SCOPES, TEAM, refused
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    T0,
    _added,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import _Docs, _msg, _thread
from tests.unit.test_knowledge_source_sync_slack import docs as docs

DAY = T0.replace(hour=12)  # after the channels' read_from: live sync's
OLD = datetime(2026, 3, 1, 9, tzinfo=UTC)  # long before the read floor
LINKS = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP)]


@dataclass
class Leg:
    jobs: FakeJobs
    uploads: FakeUploads
    leg_s: list[float]  # the leg time each turn's pass gives
    passes: list[source_sync.Pass]
    asked: list[KnowledgeSource]
    # The Slack requests made while each leg ran a job.
    during: list[list[str]]
    shared: bool = False  # every turn runs in the first turn's pass

    def job(self, w: _World, src: KnowledgeSource) -> JobRow:
        export = build_export(w.slack, dms=False)
        shas = self.uploads.put_parts(src.org, src.namespace, split(export, 4096))
        at = w.now[0] - timedelta(hours=1)
        row = JobRow(
            org=src.org,
            namespace=src.namespace,
            source_name=src.name,
            source_id=src.source_id,
            job_id=new_job_id(),
            state="previewing",
            created_at=at,
            changed_at=at,
            part_sha256=tuple(shas),
        )
        return self.jobs.seed(row)

    def row(self, job: JobRow) -> JobRow:
        return self.jobs.of(job.job_id).job


@pytest.fixture
def leg(world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch) -> Iterator[Leg]:
    state = Leg(
        FakeJobs(now=world.now[0]).install(monkeypatch),
        FakeUploads().install(monkeypatch),
        [300.0],
        [],
        [],
        [],
    )

    def make_pass(left: int = 40) -> source_sync.Pass:
        if state.shared and state.passes:
            return state.passes[0]
        start = time.monotonic()
        run = source_sync.Pass(
            budget=PassBudget(start, start + 450.0), left=left, leg_s=state.leg_s[0]
        )
        state.passes.append(run)
        return run

    async def leg_open() -> bool:
        return True

    async def screen_open() -> bool:
        return True

    async def ask_sync(src: KnowledgeSource) -> None:
        state.asked.append(src)

    real = archive_leg._run_job

    async def run_job(turn: Any, view: Any) -> None:
        before = len(world.slack.requests)
        await real(turn, view)
        state.during.append([r.url.path for r in world.slack.requests[before:]])

    monkeypatch.setattr(slack_tests, "_pass", make_pass)
    monkeypatch.setattr(archive_leg, "leg_open", leg_open)
    monkeypatch.setattr(archive_leg, "_run_job", run_job)
    monkeypatch.setattr(archive_leg, "_now", lambda: world.now[0])
    monkeypatch.setattr(screening, "screen_open", screen_open)
    monkeypatch.setattr(source_push, "ask_sync", ask_sync)
    yield state


def _channels(w: _World) -> None:
    """`design` holds two messages long before the floor, the second with the opt-out
    reaction, and a thread on a day live sync reads; `random`, which the source does not
    hold, one old message; `leadership` does not have the app."""
    w.slack.channel(LEADERSHIP, "leadership", member=False)
    reacted = {"name": "no_entry_sign", "users": ["U0000BEN1"], "count": 1}
    w.slack.messages[DESIGN] = [
        _msg(OLD, "kickoff"),
        _msg(OLD + timedelta(hours=1), "leave me out", reactions=[reacted]),
    ]
    _thread(w, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    w.slack.messages[RANDOM] = [_msg(OLD + timedelta(days=1), "elsewhere")]


def test_a_turn_previews_its_import_under_its_own_statuses_asking_slack_nothing(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"
    src = _added(world, links=LINKS)
    world.set_controls(src, optout_reaction="no_entry_sign")
    _channels(world)
    job = leg.job(world, src)
    result = _turn(world, src, monkeypatch)

    row = leg.row(job)
    counts = ArchiveCounts.from_json(row.counts)
    assert (row.state, row.team_id) == ("previewed", TEAM)
    by = counts.by_channel
    assert (by[LEADERSHIP].reason, by[LEADERSHIP].days) == ("not_in_channel", 0)
    assert (by[RANDOM].reason, by[RANDOM].live_status, by[RANDOM].days) == (
        "not_read_live",
        "not_held",
        1,
    )
    # The old day is planned without the message that opts out; the thread on the
    # floor's side is live sync's.
    assert counts.skipped == {"opted_out": 1, "live_window": 2}
    assert (counts.documents, by[DESIGN].documents, counts.messages) == (1, 1, 4)
    assert leg.during == [[]]
    # The leg wrote no document: every write is the live legs'.
    old_day = slack_domain.day_address(TEAM, DESIGN, OLD.date())
    assert old_day not in docs.written()
    assert not result.continues and leg.asked == []
    assert 0 < leg.passes[0].leg_s < 300.0


def test_a_leg_cut_short_by_its_pass_s_leg_time_asks_for_the_next_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    leg.leg_s[0] = 1e-9
    result = _turn(world, src, monkeypatch)

    assert result.continues and [s.name for s in leg.asked] == [src.name]
    assert leg.row(job).state == "previewing" and leg.passes[0].leg_s <= 0
    leg.leg_s[0] = 300.0
    result = _turn(world, src, monkeypatch)
    assert leg.row(job).state == "previewed" and not result.continues


def test_a_pass_that_gives_no_leg_time_asks_for_a_turn_and_reads_no_export(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    leg.leg_s[0] = 0.0
    result = _turn(world, src, monkeypatch)

    assert result.continues and len(leg.asked) == 1
    assert leg.row(job) == job and leg.during == [] and leg.uploads.reads == []


def test_a_turn_with_no_import_job_leaves_no_work(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    result = _turn(world, src, monkeypatch)

    assert not result.continues and leg.asked == [] and leg.during == []


@pytest.mark.parametrize(
    ("scopes", "asked"),
    [("users:read", []), ("users:read,users:read.email", ["U0000ANA1"])],
    ids=["names", "emails"],
)
def test_an_export_s_names_stand_in_for_a_lookup_this_turn_only_without_emails(
    monkeypatch: pytest.MonkeyPatch, scopes: str, asked: list[str]
) -> None:
    calls: list[str] = []

    async def user_info(token: str, member: str) -> slack_client.SlackUser:
        calls.append(member)
        return slack_client.SlackUser(member, "Ana Lima", "ana@example.com", False, False)

    monkeypatch.setattr(slack_client, "user_info", user_info)
    team = "T0SEEDED1"  # no other test's workspace, so the process's cache holds none of it
    users = source_sync_slack._Users(team, frozenset(scopes.split(",")), "token")
    users.seed({"U0000ANA1": Person("U0000ANA1", "ana")})
    people = asyncio.run(users.resolve({"U0000ANA1"}, strict=True))

    assert calls == asked
    assert people["U0000ANA1"].name == ("Ana Lima" if asked else "ana")
    # A seeded name is never cached for a later turn.
    cached = source_sync_slack._CACHE.get((team, "U0000ANA1", users.with_email))
    assert (cached is not None) == bool(asked)


@pytest.mark.parametrize(
    ("leadership", "reason"),
    [
        ({"private": True}, "channel_private"),
        ({"external": True}, "channel_external"),
        ({"archived": True}, "archived"),
        ({"member": False}, "not_in_channel"),
    ],
    ids=["private", "external", "archived", "no_app"],
)
def test_a_channel_the_turn_found_stopped_is_skipped_for_its_status(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    leadership: dict[str, bool],
    reason: str,
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.channel(LEADERSHIP, "leadership", **leadership)
    world.slack.messages[LEADERSHIP] = [_msg(OLD, "plans")]
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert (counts.by_channel[LEADERSHIP].reason, counts.by_channel[LEADERSHIP].days) == (
        reason,
        1,
    )
    assert counts.by_channel[DESIGN].documents == 1


def test_a_channel_the_turn_could_not_settle_is_unreadable_and_the_rest_go_on(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.messages[LEADERSHIP] = [_msg(OLD, "plans")]
    world.slack.queue("conversations.info", refused("internal_error"))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert counts.by_channel[LEADERSHIP].reason == "state_unreadable"
    assert counts.by_channel[DESIGN].documents == 1 and leg.row(job).state == "previewed"


def test_a_turn_that_stops_before_its_legs_runs_no_import_leg(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)

    async def unreadable(src: KnowledgeSource) -> tuple[()]:
        raise ExclusionsUnreadable("the exclusion list is not readable")

    monkeypatch.setattr(source_exclusions, "held", unreadable)
    result = _turn(world, src, monkeypatch)

    assert result.error == EXCLUSIONS_UNREADABLE
    assert leg.row(job) == job and leg.during == [] and leg.asked == []


def test_the_turns_of_one_pass_share_its_leg_time(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    leg.shared, leg.leg_s[0] = True, 1e-9
    _turn(world, src, monkeypatch)
    assert len(leg.during) == 1 and leg.passes[0].leg_s <= 0
    # A later turn of the same pass finds its leg time spent: no export is opened.
    reads = len(leg.uploads.reads)
    result = _turn(world, src, monkeypatch)

    assert result.continues and len(leg.asked) == 2 and len(leg.during) == 1
    assert len(leg.uploads.reads) == reads and leg.row(job).state == "previewing"


def test_a_fleet_short_of_the_job_table_runs_no_leg(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    ran: list[Any] = []

    async def closed() -> bool:
        return False

    async def run_leg(turn: Any) -> None:
        ran.append(turn)

    monkeypatch.setattr(archive_leg, "leg_open", closed)
    monkeypatch.setattr(archive_leg, "run_leg", run_leg)
    result = _turn(world, src, monkeypatch)

    assert ran == [] and leg.row(job) == job and not result.continues
