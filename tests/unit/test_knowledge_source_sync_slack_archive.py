"""A `slack` source's sync turn previews and imports its archive after the live legs
(`source_sync_slack._ArchiveSide`), over a fake Slack, an export built from it and job
rows held in memory: channels are admitted by the statuses the turn probed, the floor is
the channel's own, live sync's rules judge with nothing written or recorded in the gate
(the exclusion list, the message bound, the opt-out reaction, retention, the source's
rules, the authors it excludes and its secret policy), the leg asks Slack nothing a rule
does not need, and a leg cut short by its pass's leg time asks for the next turn, in a
sync turn of its own and in a request worker pass. The export's names stand in for a
member lookup that turn alone. A confirmed import writes each thread and channel-day at
the address live sync composes, by its write and marked with its job, leaves an address
another copy holds, and spends its own allowance, never the pass's document bound. Its
undo retires the job's copies at the revision it read, on the same allowance, and keeps
a held one."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast, get_args

import httpx
import pytest

from server.clients import slack as slack_client
from server.code.app.index import repo_registry
from server.code.app.index.pass_budget import PassBudget
from server.core import leases, org_quota
from server.core.errors import OverloadedError, QuotaExceededError, SecretRefusedError
from server.knowledge.app import (
    archive_leg,
    screening,
    source_draw,
    source_exclusions,
    source_gate,
    source_push,
    source_requests,
    source_sync,
    source_sync_slack,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.archive_parts import ArchiveMember, ArchiveReader
from server.knowledge.domain import access_list, screen
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.archive_jobs import DecisionRow, JobRow, UndoCounts, new_job_id
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.slack import Person
from server.knowledge.domain.slack_archive import ArchiveCounts, SkipReason
from server.knowledge.domain.source_exclusions import UNREADABLE as EXCLUSIONS_UNREADABLE
from server.knowledge.domain.source_exclusions import Exclusion, ExclusionsUnreadable
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home
from server.knowledge.store import archive_imports, documents
from server.settings import settings
from server.workers import pass_context
from tests.unit import test_knowledge_source_slack as slack_tests
from tests.unit.archive_jobs_fake import FakeJobs
from tests.unit.conftest import RequestMarkers
from tests.unit.slack_archive_fake import FakeUploads, build_export, split
from tests.unit.slack_fake import SCOPES, TEAM, TOKEN, refused
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    T0,
    _added,
    _gate,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_gate import _rule
from tests.unit.test_knowledge_source_sync_slack import BEN, _answer, _Docs, _msg, _thread
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_slack_private_options import MEMBERS, SECRET
from tests.unit.test_slack_private_options import _added as _private_added
from tests.unit.test_slack_private_options import private as private  # the fixtures
from tests.unit.test_slack_private_turn import mirror as mirror

DAY = T0.replace(hour=12)  # after the channels' read_from: live sync's
OLD = datetime(2026, 3, 1, 9, tzinfo=UTC)  # long before the read floor
LINKS = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP)]
REACTION = "no_entry_sign"
ENG = "C0000ENG1"
FOLLOW = {"type": "follow", "include": ["eng-*"]}
CLOUD = "AKIA" + "Q7" * 8  # a cloud access key id the secret screen finds


@dataclass
class Leg:
    jobs: FakeJobs
    uploads: FakeUploads
    leg_s: list[float]  # the leg time each turn's pass gives
    passes: list[source_sync.Pass]
    asked: list[KnowledgeSource]
    # The Slack requests made while each leg ran a job.
    during: list[list[str]]
    # Every turn runs in its own copy of one pass, as a sync pass's turns do (`_turn_pass`).
    shared: bool = False
    # Whether each leg that ran a job changed what the turn's gate records.
    gate_moved: list[bool] = field(default_factory=list)
    # Heads a point read finds that the turn's read of every copy did not: address ->
    # (actor, the import job in the copy's metadata).
    unlisted: dict[str, tuple[str, str]] = field(default_factory=dict)
    src: KnowledgeSource | None = None  # the source of the last job
    # Per job a leg ran: the pass's document bound and the turn's changed count, before
    # and after it.
    charged: list[tuple[int, int, int, int]] = field(default_factory=list)

    def job(self, w: _World, src: KnowledgeSource) -> JobRow:
        self.src = src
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

    def run_counts(self, job: JobRow) -> ArchiveCounts:
        """An import's counts without the channels it found changed since the preview, so
        they compare with the preview's."""
        counts = ArchiveCounts.from_json(self.row(job).counts)
        counts.extra.pop("changed_channels", None)
        return counts

    def confirm(self, job: JobRow) -> None:
        row = self.row(job)
        assert row.state == "previewed"
        self._decide(row, "confirm", sha256=row.preview_sha256)

    def undo(self, job: JobRow, documents: int) -> None:
        """An undo of the ended job, confirmed with a count of `documents`."""
        row = self.row(job)
        preview = json.dumps({"as_of": row.changed_at.isoformat(), "documents": documents})
        self._decide(row, "undo", sha256="ab" * 32, preview=preview)

    def _decide(self, row: JobRow, kind: str, *, sha256: str, preview: str = "{}") -> None:
        self.jobs.decisions.setdefault((row.org, row.namespace, row.source_name, row.job_id), {})[
            kind
        ] = DecisionRow(
            org=row.org,
            namespace=row.namespace,
            source_name=row.source_name,
            source_id=row.source_id,
            job_id=row.job_id,
            row_kind=kind,
            decided_by="human:ana@acme.example.com",
            created_at=row.changed_at,
            decided_sha256=sha256,
            preview=preview,
        )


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
            return source_sync._turn_pass(state.passes[0])
        start = time.monotonic()
        run = source_sync.Pass(
            budget=PassBudget(start, start + 450.0),
            left=left,
            leg_time=source_sync.LegTime(state.leg_s[0]),
        )
        state.passes.append(run)
        return source_sync._turn_pass(run) if state.shared else run

    async def leg_open() -> bool:
        return True

    async def screen_open() -> bool:
        return True

    async def ask_sync(src: KnowledgeSource) -> None:
        state.asked.append(src)

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        """The head at `uri`: a copy the turn wrote, else one `unlisted` names."""
        written = [i.metadata for _, i, _ in reversed(docs.items) if i.meta.address == uri]
        if written:
            actor, job = SYNC_WORKER_ACTOR, str(dict(written[0]).get("source_import_job") or "")
        elif uri in state.unlisted:
            actor, job = state.unlisted[uri]
        else:
            return None
        tag = home(state.src)[1] if state.src else ""
        metadata = json.dumps({"source_import_job": job} if job else {})
        return documents.DocumentRow(
            org=org,
            namespace=namespace,
            source_uri=uri,
            doc_id="d1",
            content="",
            tags=[tag],
            metadata=metadata,
            version=1,
            ingested_at=world.now[0],
            actor=actor,
        )

    real = archive_leg._run_job

    async def run_job(turn: Any, view: Any) -> bool:
        before, gate = len(world.slack.requests), source_gate.current()
        recorded = _recorded(gate)
        left, changed = turn.t.run.left, turn.t.result.changed
        more = await real(turn, view)
        state.during.append([r.url.path for r in world.slack.requests[before:]])
        state.gate_moved.append(_recorded(gate) != recorded)
        state.charged.append((left, turn.t.run.left, changed, turn.t.result.changed))
        return more

    monkeypatch.setattr(slack_tests, "_pass", make_pass)
    monkeypatch.setattr(archive_leg, "leg_open", leg_open)
    monkeypatch.setattr(archive_leg, "_run_job", run_job)
    monkeypatch.setattr(archive_leg, "_now", lambda: world.now[0])
    monkeypatch.setattr(screening, "screen_open", screen_open)
    monkeypatch.setattr(source_push, "ask_sync", ask_sync)
    monkeypatch.setattr(documents, "get_one", get_one)
    yield state


def _recorded(gate: source_gate.Gate | None) -> Any:
    """What a turn's gate records of the items it kept out or left undecided."""
    if gate is None:
        return None
    kept = {reason: dict(items) for reason, items in gate.kept_now.items()}
    return (kept, set(gate.cut_now), list(gate.known_new), dict(gate.unchecked_now))


def _preview(
    w: _World, leg: Leg, src: KnowledgeSource, monkeypatch: pytest.MonkeyPatch
) -> tuple[JobRow, ArchiveCounts]:
    """One turn of `src` with a previewing job of the export: the job's row and counts."""
    job = leg.job(w, src)
    _turn(w, src, monkeypatch)
    row = leg.row(job)
    return row, ArchiveCounts.from_json(row.counts)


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
    assert 0 < leg.passes[0].leg_time.left < 300.0


def test_a_leg_cut_short_by_its_pass_s_leg_time_asks_for_the_next_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    leg.leg_s[0] = 1e-9
    result = _turn(world, src, monkeypatch)

    assert result.continues and [s.name for s in leg.asked] == [src.name]
    assert leg.row(job).state == "previewing" and leg.passes[0].leg_time.left <= 0
    leg.leg_s[0] = 300.0
    result = _turn(world, src, monkeypatch)
    assert leg.row(job).state == "previewed" and not result.continues


def test_a_request_the_sources_lease_refuses_at_a_stop_fails_no_turn_of_the_job(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    leg.leg_s[0] = 1e-9

    async def busy(src: KnowledgeSource) -> None:
        raise OverloadedError("another change to the document sources is running; retry")

    monkeypatch.setattr(source_push, "ask_sync", busy)
    with caplog.at_level(logging.WARNING, logger=archive_leg.__name__):
        result = _turn(world, src, monkeypatch)

    # The turn still leaves its work to the next one, and the job keeps its stop.
    row = leg.row(job)
    assert result.continues
    assert row.state == "previewing" and json.loads(row.checkpoint)["failures"] == 0
    assert json.loads(row.checkpoint)["channel"] == DESIGN
    assert any("next turn not asked: OverloadedError" in r.getMessage() for r in caplog.records)


def test_a_leg_reached_after_its_pass_s_end_reads_nothing_and_asks_for_a_turn(
    world: _World, docs: _Docs, leg: Leg
) -> None:
    src = _added(world, links=LINKS)
    job = leg.job(world, src)
    now = time.monotonic()
    run = source_sync.Pass(
        budget=PassBudget(now - 60.0, now - 1.0), left=40, leg_time=source_sync.LegTime(300.0)
    )
    result = source_sync.TurnResult()
    side = source_sync_slack._ArchiveSide(
        cast(Any, SimpleNamespace(run=run, result=result)),
        src,
        TEAM,
        archive_leg.ARCHIVE_DOCUMENTS_PER_TURN,
    )
    asyncio.run(archive_leg.run_leg(side))

    assert result.continues and [s.name for s in leg.asked] == [src.name]
    assert leg.row(job) == job and leg.uploads.reads == [] and run.leg_time.left == 300.0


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


def test_a_followed_channel_waiting_for_its_notice_is_not_read_live_with_its_status(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The follow item resolves the channel this turn, and it waits for its notice: the
    # turn does not read it live, so the import reads none of its day files.
    world.slack.channel(ENG, "eng-api")
    world.slack.messages[ENG] = [_msg(OLD, "plans"), _msg(OLD + timedelta(days=1), "more")]
    src = _added(world, links=None, items=[FOLLOW], members_notified=False)
    read: list[str] = []
    real = ArchiveReader.read_json

    async def read_json(self: ArchiveReader, m: ArchiveMember, parse: Any) -> Any:
        read.append(m.name)
        return await real(self, m, parse)

    monkeypatch.setattr(ArchiveReader, "read_json", read_json)
    row, counts = _preview(world, leg, src, monkeypatch)

    eng = counts.by_channel[ENG]
    assert row.state == "previewed"
    assert (eng.reason, eng.live_status, eng.days, eng.messages) == (
        "not_read_live",
        "pending_notice",
        2,
        0,
    )
    assert read and not [name for name in read if name.startswith("eng-api/")]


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
    assert len(leg.during) == 1 and leg.passes[0].leg_time.left <= 0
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


# ---- live sync's rules, with nothing written or recorded --------------------------------


@pytest.mark.parametrize(
    ("policy", "skipped", "documents"),
    [("refuse", {"secret_refused": 1}, 0), ("redact", {}, 1)],
)
def test_the_source_s_secret_policy_judges_an_old_day_holding_a_credential(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    skipped: dict[str, int],
    documents: int,
) -> None:
    # A masked value is still written; only a refusal keeps the day out. The policy is
    # the one the turn's writes screen under (`_kind_turn` binds it).
    src = _added(world, links=LINKS)
    world.set_controls(src)
    world.controls[src.name]["secret_policy"] = policy
    world.slack.messages[DESIGN] = [_msg(OLD, f"the key is {CLOUD}")]
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed"
    assert (counts.skipped, counts.documents, counts.messages) == (skipped, documents, 1)


def test_a_detector_failure_leaves_an_old_day_planned_under_the_refuse_policy(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A write's screen holds a text its detector fails on, and refuses none: so does the
    # preview, which plans the day and ends previewed.
    src = _added(world, links=LINKS)
    world.set_controls(src)
    world.controls[src.name]["secret_policy"] = "refuse"
    world.slack.messages[DESIGN] = [_msg(OLD, f"the key is {CLOUD}")]

    def broken(text: str) -> Any:
        raise ValueError("the detector failed")

    monkeypatch.setattr(screen, "detect", broken)
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed"
    assert (counts.skipped, counts.documents, counts.messages) == ({}, 1, 1)


def test_a_judge_outside_a_sync_turn_s_screen_plans_nothing(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every sync turn binds the policy its writes screen under; with none bound the judge
    # fails the job's turn rather than plan an item no screen judged.
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff")]
    monkeypatch.setattr(screening, "turn_policy", lambda: None)
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewing" and json.loads(row.checkpoint)["failures"] == 1
    assert counts.documents == 0


def test_retention_cuts_an_old_thread_to_its_recent_messages_and_keeps_out_an_old_day(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Slack thread kept under retention is written without its messages past it, as a
    # live rewrite leaves it; a day whose last message is past it stays out whole.
    src = _added(world, links=LINKS)
    world.set_controls(src, retention_days=30)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff"), _msg(OLD + timedelta(hours=1), "plan")]
    recent = world.now[0] - timedelta(days=40), world.now[0] - timedelta(days=5)
    _thread(world, DESIGN, OLD + timedelta(hours=2), [OLD + timedelta(hours=3), *recent])
    _thread(world, DESIGN, OLD + timedelta(hours=4), [OLD + timedelta(hours=5)])
    _, counts = _preview(world, leg, src, monkeypatch)

    # The day's two messages, the first thread's three past the cut, the second whole.
    assert counts.skipped == {"retention": 7}
    assert (counts.documents, counts.messages, counts.threads) == (1, 8, 2)
    assert leg.gate_moved == [False]


def test_a_rule_drops_its_message_from_an_old_day_and_keeps_out_a_thread_it_matches(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [
        _msg(OLD, "from ana"),
        _msg(OLD + timedelta(minutes=1), "from ben", BEN),
    ]
    _thread(world, DESIGN, OLD + timedelta(hours=2), [OLD + timedelta(hours=3)])  # Ben replies
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=7200)
    _, counts = _preview(world, leg, src, monkeypatch)

    assert counts.skipped == {"rule": 3}
    assert (counts.documents, counts.messages) == (1, 4)
    # Nothing is kept out in the gate's record: it describes live items.
    assert leg.gate_moved == [False] and world.gates[-1].kept_now == {}


def test_the_opt_out_reaction_on_a_root_keeps_its_thread_out_and_on_a_reply_does_not(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"
    src = _added(world, links=LINKS)
    world.set_controls(src, optout_reaction=REACTION)
    reacted = [{"name": REACTION, "users": [BEN], "count": 1}]
    opted = _thread(world, DESIGN, OLD, [OLD + timedelta(hours=1)])
    replied = _thread(world, DESIGN, OLD + timedelta(hours=2), [OLD + timedelta(hours=3)])
    world.slack.threads[(DESIGN, opted)][0]["reactions"] = reacted
    world.slack.threads[(DESIGN, replied)][1]["reactions"] = reacted
    _, counts = _preview(world, leg, src, monkeypatch)

    assert counts.skipped == {"opted_out": 2}
    assert (counts.documents, counts.messages, counts.threads) == (1, 4, 2)


def test_an_old_day_on_the_exclusion_list_stays_out(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff"), _msg(OLD + timedelta(hours=1), "plan")]
    listed = slack_domain.day_address(TEAM, DESIGN, OLD.date())

    async def held(src: KnowledgeSource) -> tuple[Exclusion, ...]:
        return (Exclusion(listed, "doc_1", "design, 1 March"),)

    monkeypatch.setattr(source_exclusions, "held", held)
    _, counts = _preview(world, leg, src, monkeypatch)

    assert (counts.skipped, counts.documents, counts.messages) == ({"excluded": 2}, 0, 2)


def test_an_old_day_past_the_message_bound_is_too_large(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Live sync gives up a day or a thread past MAX_ITEM_MESSAGES whole; so does the plan.
    monkeypatch.setattr(source_sync_slack, "MAX_ITEM_MESSAGES", 2)
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD + timedelta(minutes=i), f"m{i}") for i in range(3)]
    world.slack.messages[DESIGN].append(_msg(OLD + timedelta(days=1), "next day"))
    _, counts = _preview(world, leg, src, monkeypatch)

    assert (counts.skipped, counts.documents, counts.messages) == ({"too_large": 3}, 1, 4)


def _excluding(monkeypatch: pytest.MonkeyPatch, *, ready: bool = True) -> None:
    """Whether every live process leaves the excluded authors out (`_excluded_authors`)."""

    async def fleet(migration: int) -> bool:
        return ready

    monkeypatch.setattr(source_sync_slack, "fleet_at_cached", fleet)


@pytest.mark.parametrize(
    ("ready", "skipped", "documents"),
    [(True, {"answer_app_post": 2}, 1), (False, {}, 2)],
    ids=["excluded", "older_build_copies"],
)
def test_an_answer_app_post_is_left_out_and_its_thread_keeps_the_replies_people_wrote(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    ready: bool,
    skipped: dict[str, int],
    documents: int,
) -> None:
    # The default list leaves the app's posts out of every copy once each live process
    # does: a day of its posts alone plans nothing, and a thread it started keeps the
    # reply a person wrote. Before that, live sync still copies them, and so does the plan.
    _excluding(monkeypatch, ready=ready)
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_answer(OLD, "Refunds take five days.")]
    ts = _thread(world, DESIGN, OLD + timedelta(hours=2), [OLD + timedelta(hours=3)])
    root = world.slack.threads[(DESIGN, ts)][0]  # the listed parent too
    root.update(_answer(OLD + timedelta(hours=2), "Returns too."))
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed" and counts.skipped == skipped
    assert (counts.documents, counts.messages, counts.threads) == (documents, 3, 1)


HELPER, HELPER_BOT = "U0000BOT1", "B0000BOT1"  # a bot member the source may exclude


@pytest.mark.parametrize("entry", [HELPER, HELPER_BOT], ids=["member", "bot"])
def test_an_author_the_source_excludes_by_id_never_reaches_the_screen(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    # The author's messages are left out before the refuse policy reads the render, as a
    # write leaves them out: a day of theirs alone plans nothing, and the credential they
    # posted keeps no other message out.
    _excluding(monkeypatch)
    src = _added(world, links=LINKS)
    world.set_controls(src)
    world.controls[src.name] |= {"exclude_authors": [entry], "secret_policy": "refuse"}
    leaked = f"the key is {CLOUD}"
    world.slack.messages[DESIGN] = [
        _msg(OLD, leaked, HELPER, bot_id=HELPER_BOT),
        _msg(OLD + timedelta(days=1), "kickoff"),
        _msg(OLD + timedelta(days=1, hours=1), leaked, HELPER, bot_id=HELPER_BOT),
    ]
    ts = _thread(world, DESIGN, OLD + timedelta(days=2), [OLD + timedelta(days=2, hours=1)])
    world.slack.threads[(DESIGN, ts)][1].update(user=HELPER, bot_id=HELPER_BOT, text=leaked)
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed" and counts.skipped == {"answer_app_post": 3}
    assert (counts.documents, counts.messages, counts.threads) == (2, 5, 1)


@pytest.mark.parametrize(
    ("channels", "prefixes", "name", "skipped", "documents"),
    [
        ([], [], "design", {"bot_thread": 2}, 1),
        ([DESIGN], [], "design", {}, 2),
        ([], ["des"], "design", {}, 2),
        ([], ["des"], "talk", {"bot_thread": 2}, 1),
    ],
    ids=["left_out", "kept_channel", "kept_by_name", "renamed_away"],
)
def test_a_thread_no_person_wrote_in_is_left_out_of_an_import_as_live_sync_leaves_it(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    channels: list[str],
    prefixes: list[str],
    name: str,
    skipped: dict[str, int],
    documents: int,
) -> None:
    # Under the bot thread rule a thread only a bot wrote in plans nothing, and one a
    # person replied in is planned; in a channel the rule keeps, by its id or by a prefix
    # of the name the turn's lookup read (the channel's current name), both are.
    _excluding(monkeypatch)
    src = _added(world, links=LINKS)
    world.slack.channel(DESIGN, name)
    world.set_controls(src)
    world.controls[src.name] |= {
        "bot_threads_exclude": 1,
        "bot_threads_keep_channels": channels,
        "bot_threads_keep_channel_prefixes": prefixes,
    }
    alone = _thread(world, DESIGN, OLD, [OLD + timedelta(hours=1)])
    for m in world.slack.threads[(DESIGN, alone)]:
        m.update(user=HELPER, bot_id=HELPER_BOT)
    answered = _thread(world, DESIGN, OLD + timedelta(days=1), [OLD + timedelta(days=1, hours=1)])
    world.slack.threads[(DESIGN, answered)][0].update(user=HELPER, bot_id=HELPER_BOT)
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed" and counts.skipped == skipped
    assert counts.documents == documents


def test_an_import_keeps_a_bot_thread_by_its_channel_s_name_and_never_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an import keeps a bot-only thread of a channel whose name the turn did
    not read, through a prefix its id starts with (the id is what a title falls back to),
    or leaves out one whose channel's name starts with a kept prefix."""
    from server.knowledge.domain.source_controls import BotThreads

    # A thread the rule does not keep is judged on its render, whose every turn is a bot's.
    monkeypatch.setattr(source_sync_slack._ArchiveSide, "_rendered", lambda *_: "rendered")
    monkeypatch.setattr(source_sync_slack.slack_domain, "bot_written", lambda r: r == "rendered")
    rule = BotThreads(True, keep_channel_prefixes=(DESIGN[:5].lower(), "des"))
    t: Any = SimpleNamespace(bot_threads=rule, entries={DESIGN: {"name": "design"}})
    t.channel_name = lambda cid: source_sync_slack._Turn.channel_name(t, cid)
    t.name = lambda cid: source_sync_slack._Turn.name(t, cid)
    side = source_sync_slack._ArchiveSide(cast(Any, t), cast(Any, None), TEAM, 1)
    item: Any = SimpleNamespace(messages=[_msg(OLD, "disk full", HELPER, bot_id=HELPER_BOT)])
    people = {HELPER: Person(HELPER, "alerts", non_human=True)}
    assert not asyncio.run(side._bot_thread(DESIGN, item, tuple(item.messages), people))
    for entries in ({}, {DESIGN: {"name": ""}}):
        t.entries = entries
        assert asyncio.run(side._bot_thread(DESIGN, item, tuple(item.messages), people))


def test_a_source_rule_keeps_out_a_bot_thread_before_the_bot_thread_rule(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As live sync, which checks the source's rules on a thread's listing before it reads
    # the thread, so the two agree on the count and on what a hold's release judges.
    _excluding(monkeypatch)
    src = _added(world, links=LINKS)
    world.set_controls(src)
    world.controls[src.name] |= {"bot_threads_exclude": 1}
    alone = _thread(world, DESIGN, OLD, [OLD + timedelta(hours=1)])
    for m in world.slack.threads[(DESIGN, alone)]:
        m.update(user=HELPER, bot_id=HELPER_BOT)
    _rule(world, "r_1", "author", {"non_human": "true"}, age_s=7200)
    _, counts = _preview(world, leg, src, monkeypatch)

    assert counts.skipped == {"rule": 2} and counts.documents == 0


@pytest.mark.parametrize("status", [s for s in slack_domain.CHANNEL_STATUSES if s != "ok"])
def test_every_status_a_turn_stops_a_channel_for_skips_it_under_its_own_word(
    status: str,
) -> None:
    # A private source's channel that turned public or is a group direct message is
    # settled, as a public source's that turned private is: never `state_unreadable`,
    # which a walk stopped there would wait on until it stalls.
    t = SimpleNamespace(unreadable=set(), entries={ENG: {"status": status}}, items={ENG: {}})
    allowance = archive_leg.ARCHIVE_DOCUMENTS_PER_TURN
    side = source_sync_slack._ArchiveSide(cast(Any, t), cast(Any, None), TEAM, allowance)

    assert status in get_args(SkipReason) and side.admission(ENG) == status


def test_a_name_a_rule_compares_that_cannot_be_read_pauses_the_job_unadvanced(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The token reads emails, so the export's names stand in for no lookup.
    source_sync_slack._CACHE.clear()
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff")]
    _rule(world, "r_1", "participant", {"email": "c@example.com"}, age_s=7200)
    world.slack.queue("users.info", httpx.Response(503, json={"ok": False}))
    job = leg.job(world, src)
    result = _turn(world, src, monkeypatch)

    row = leg.row(job)
    assert (row.state, row.paused_reason) == ("previewing", "participants_unreadable")
    assert ArchiveCounts.from_json(row.counts) == ArchiveCounts.from_json(job.counts)
    assert leg.during == [["/api/users.info"]]
    assert result.continues and [s.name for s in leg.asked] == [src.name]


@pytest.mark.parametrize(
    ("dropped", "first"),
    [
        ({"rule": 1, "opted_out": 2}, "opted_out"),
        ({"rule": 3, "opted_out": 2, "retention": 1}, "rule"),
        ({"retention": 2, "rule": 2}, "retention"),
    ],
)
def test_an_item_kept_out_whole_takes_the_reason_that_dropped_the_most(
    dropped: dict[Any, int], first: str
) -> None:
    assert source_sync_slack._first(dropped) == first


def test_a_turn_reads_the_org_s_room_only_for_a_job_and_inside_the_leg(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff")]

    async def unreadable(org: str, unit: str, *, read: bool = False) -> int | None:
        raise ConnectionError("the org's limit is not readable")

    monkeypatch.setattr(org_quota, "room", unreadable)
    # No job: nothing of the leg's is read, and the live turn ends as it would.
    assert _turn(world, src, monkeypatch).status == "ok"
    # A job: the failed read is one failed turn of the job, never of the live turn.
    job = leg.job(world, src)
    result = _turn(world, src, monkeypatch)

    row = leg.row(job)
    assert result.status == "ok" and row.state == "previewing"
    assert json.loads(row.checkpoint)["failures"] == 1


def test_a_preview_plans_no_more_documents_than_the_org_s_room_takes(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three old days to plan and room for two in a counted org this process never saw at
    # its limit: the leg reads the org's count anyway, once, and holds the third day back
    # as the run would.
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD + timedelta(days=d), f"day {d}") for d in range(3)]
    reads: list[tuple[str, str]] = []

    async def counted(org: str, unit: str) -> int:
        reads.append((org, unit))
        return 8

    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "limit", lambda org, unit: 10)
    monkeypatch.setattr(org_quota, "counted_usage", counted)
    monkeypatch.setattr(org_quota, "_hints", {})
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed" and reads == [(ORG, org_quota.DOCUMENTS)]
    # The org's limit held the day back, not the source's bound: its count says so.
    assert (counts.documents, counts.skipped, counts.messages) == (2, {"org_full": 1}, 3)


def test_a_preview_plans_no_more_documents_than_the_source_s_bound_takes(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Three old days to plan, room for two under the source's document bound and no org
    # limit: the third day is held back by the source's bound, which its count names.
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD + timedelta(days=d), f"day {d}") for d in range(3)]
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed"
    assert (counts.documents, counts.skipped, counts.messages) == (2, {"source_full": 1}, 3)


def test_a_document_past_both_limits_counts_the_source_s(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Room for two under the source's bound and two under the org's limit (8 of 10): the
    # third day is past both, and the source's bound, checked first, names it.
    src = _added(world, links=LINKS)
    world.slack.messages[DESIGN] = [_msg(OLD + timedelta(days=d), f"day {d}") for d in range(3)]

    async def counted(org: str, unit: str) -> int:
        return 8

    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "limit", lambda org, unit: 10)
    monkeypatch.setattr(org_quota, "counted_usage", counted)
    monkeypatch.setattr(org_quota, "_hints", {})
    row, counts = _preview(world, leg, src, monkeypatch)

    assert row.state == "previewed"
    assert (counts.documents, counts.skipped, counts.messages) == (2, {"source_full": 1}, 3)


# ---- a request worker pass ------------------------------------------------------------


def test_a_request_worker_pass_bounds_its_legs_and_serves_every_marker(
    world: _World,
    docs: _Docs,
    leg: Leg,
    request_markers: RequestMarkers,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two sources, each with an import waiting: the first leg spends the pass's leg time
    # and stops at its first day file, saved; the second source's turn still runs in the
    # same pass, and its leg reads nothing and asks for a turn.
    first = _added(world, links=LINKS)
    _added(world, name="ops-slack", links=[f"https://acme.slack.com/archives/{RANDOM}"])
    second = world.store.rows[(ORG, NS, "ops-slack")]
    _channels(world)
    jobs = [leg.job(world, src) for src in (first, second)]
    served: list[tuple[str, source_sync.Pass]] = []
    monkeypatch.setattr(source_sync, "ARCHIVE_PROMPT_LEG_MAX_S", 1e-9)
    monkeypatch.setattr(source_ops, "credential_of", lambda s: TOKEN)
    monkeypatch.setattr(source_sync, "store", world.store)
    monkeypatch.setattr(source_requests, "_PROCESS", source_requests._Process())

    async def sync_one(marker: KnowledgeSource, run: source_sync.Pass, *_: Any, **__: Any) -> None:
        """The marker's source's real turn in the worker's pass, recorded."""
        src = world.store.rows[(marker.org, marker.namespace, marker.name)]
        served.append((src.name, run))
        read = dict(world.store.states.get(src.name) or {})
        end = source_sync.pass_end(run)
        gate = _gate(world, src)
        policy = screening.policy_for(gate.controls, source_name=src.name)
        with (
            source_gate.bound(gate),
            screening.sync_turn(policy),
            source_draw.sync_scope(src, deadline=end),
        ):
            result = await source_sync_slack.turn(src, read, run)
        await source_sync._write_state(src, read, result)

    async def no_holder(name: str, **_: Any) -> bool:
        return False

    async def no_repos(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(source_sync, "_sync_one", sync_one)
    monkeypatch.setattr(leases, "has_live_holder", no_holder)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_repos)
    monkeypatch.setattr(source_requests, "require_registry_read", lambda: None)
    for src in (first, second):
        request_markers.pending[(ORG, NS, src.name)] = True

    async def one_pass() -> None:
        pass_context.begin(source_requests.WORKER, resume_cursor="")
        try:
            await source_requests.run_once()
        finally:
            pass_context.clear()

    asyncio.run(one_pass())

    assert [name for name, _ in served] == [first.name, second.name]
    run = served[0][1]
    assert served[1][1] is run and run.leg_time.left <= 0
    stopped = leg.row(jobs[0])
    assert stopped.state == "previewing" and json.loads(stopped.checkpoint)["channel"] == DESIGN
    # One leg ran a job; the second opened no export and wrote nothing.
    assert leg.row(jobs[1]) == jobs[1] and len(leg.during) == 1
    assert [s.name for s in leg.asked] == [first.name, second.name]


# ---- a confirmed import -----------------------------------------------------------------

OLD_DAY = slack_domain.day_address(TEAM, DESIGN, OLD.date())
NEXT_DAY = slack_domain.day_address(TEAM, DESIGN, OLD.date() + timedelta(days=1))
BOT = "U0000BOT1"


def _metadata(docs: _Docs, uri: str) -> list[dict[str, Any]]:
    return [dict(item.metadata) for _, item, _ in docs.items if item.meta.address == uri]


def test_a_confirmed_import_writes_at_the_live_address_marked_with_its_job(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    row = leg.row(job)
    counts = ArchiveCounts.from_json(row.counts)
    assert row.state == "done"
    assert counts.extra.pop("changed_channels") == [] and counts.to_json() == row.preview
    (md,) = _metadata(docs, OLD_DAY)
    assert md["source_import_job"] == job.job_id
    assert (md["source_item_type"], md["source_day"]) == ("slack_channel_day", str(OLD.date()))
    assert (md["source_channel_id"], md["source_message_count"]) == (DESIGN, 2)
    # The live legs' copies carry no job: the address is live sync's.
    live = [m for _, item, _ in docs.items if item.meta.address != OLD_DAY for m in [item.metadata]]
    assert live and all("source_import_job" not in m for m in live)
    # The import asked Slack nothing, and spent none of the pass's document bound.
    assert leg.during[-1] == []
    before, after, changed_before, changed_after = leg.charged[-1]
    assert before == after and changed_after == changed_before + 1


def test_an_imported_copy_of_a_member_access_channel_takes_the_channel_s_list(
    world: _World, docs: _Docs, mirror: Any, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an imported copy of a private channel is written with another access
    list than a live copy of it gets: its human members' confirmed emails read this turn."""
    _private_added(world, MEMBERS)
    src = slack_tests._stored(world)
    world.slack.messages[SECRET] = [_msg(OLD, "kickoff")]
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    assert leg.row(job).state == "done"
    imported = [
        kw for _, item, kw in docs.items if item.metadata.get("source_import_job") == job.job_id
    ]
    want = access_list.AccessList(emails=("ann@example.com", "cat@example.com"))
    assert [kw["permissions"] for kw in imported] == [want]


def test_an_imported_thread_is_written_as_a_live_thread_with_the_export_s_names(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an archived thread is written at another address than live sync's, with
    another revision, reply count or write call than a live thread's, without its job, or
    with names a lookup reads instead of the export's, or when an app's turn is written as
    a person's."""
    world.slack.scopes = "channels:history,channels:read,users:read"  # names, no emails
    source_sync_slack._CACHE.clear()
    src = _added(world, links=LINKS)
    world.slack.users[BOT] = {
        "id": BOT,
        "real_name": "Deploys",
        "is_bot": True,
        "profile": {"display_name": "deploys"},
    }
    ts = slack_domain.ts_of(OLD + timedelta(hours=2))
    replies = [
        _msg(OLD + timedelta(hours=3), "deployed", BOT, thread_ts=ts),
        _msg(OLD + timedelta(days=1), "thanks", "U0000BEN1", thread_ts=ts),
    ]
    root = _msg(OLD + timedelta(hours=2), "the plan", thread_ts=ts, reply_count=2)
    world.slack.messages[DESIGN] = [_msg(OLD, "kickoff"), root]
    world.slack.threads[(DESIGN, ts)] = [root, *replies]
    job = leg.job(world, src)
    world.slack.users[BOT]["profile"]["display_name"] = "renamed"  # what a lookup reads now
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    _turn(world, src, monkeypatch)

    assert leg.row(job).state == "done"
    uri = slack_domain.thread_address(TEAM, DESIGN, ts)
    assert docs.written() == [OLD_DAY, uri]  # the day's channel-day, then its thread
    ((f, thread, kw),) = [x for x in docs.items if x[1].meta.address == uri]
    md = dict(thread.metadata)
    assert md["source_import_job"] == job.job_id
    assert (md["source_item_type"], md["source_thread_ts"]) == ("slack_thread", ts)
    assert (md["source_reply_count"], md["source_message_count"]) == (2, 3)
    # Its revision is its newest message's time, as a live write of the thread stores it.
    assert f["modifiedTime"] == source_sync.stamp_of(OLD + timedelta(days=1))
    assert kw == {"ingested_format": "slack", "description": "Slack thread in #design"}
    # The export's names stand in for a lookup, and the app's turn is a bot's.
    assert [p.name for p in thread.turn_map.participants] == ["Ana Lima", "deploys", "Ben Ode"]
    assert [t.author_kind for t in thread.turn_map.turns] == ["person", "bot", "person"]
    assert leg.during[-1] == []


@pytest.mark.parametrize(
    ("head", "reason"),
    [
        ((SYNC_WORKER_ACTOR, ""), "exists_live"),
        ((SYNC_WORKER_ACTOR, "ai_" + "d" * 24), "already_imported"),
        (("human:ben@acme.example.com", ""), "write_refused"),
    ],
    ids=["live", "another job", "another writer"],
)
def test_a_head_the_turn_did_not_list_holds_its_address(
    world: _World,
    docs: _Docs,
    leg: Leg,
    monkeypatch: pytest.MonkeyPatch,
    head: tuple[str, str],
    reason: str,
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    leg.unlisted[OLD_DAY] = head  # a copy whose delivery the turn's read of copies missed
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert leg.row(job).state == "done" and OLD_DAY not in docs.written()
    assert counts.skipped[reason] == 2 and counts.documents == 0
    assert counts.documents_held_live == (1 if reason == "exists_live" else 0)


def test_a_write_the_secret_policy_refuses_is_counted_and_the_import_goes_on(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.messages[DESIGN].append(_msg(OLD + timedelta(days=1), "next day"))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    real = source_sync_slack.discussion_writes.write_item

    async def write_item(src: KnowledgeSource, f: Any, item: Any, **kw: Any) -> bool:
        if item.meta.address == OLD_DAY:
            raise SecretRefusedError(kinds=["aws_access_key"])
        return await real(src, f, item, **kw)

    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", write_item)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert leg.row(job).state == "done"
    assert counts.skipped["secret_refused"] == 2 and counts.documents == 1
    assert _metadata(docs, NEXT_DAY)[0]["source_import_job"] == job.job_id


def test_a_write_past_the_org_s_documents_limit_counts_org_full_for_the_rest(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The org reached its limit after the leg read its room: the store refuses the first
    # write, and the leg holds the rest back under the org's limit, never the source's.
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.messages[DESIGN].append(_msg(OLD + timedelta(days=1), "next day"))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    real = source_sync_slack.discussion_writes.write_item

    async def write_item(src: KnowledgeSource, f: Any, item: Any, **kw: Any) -> bool:
        if item.meta.address == OLD_DAY:
            raise QuotaExceededError("documents", 10, 10, 1, "2026-09-01T00:00:00+00:00")
        return await real(src, f, item, **kw)

    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", write_item)
    _turn(world, src, monkeypatch)

    counts = ArchiveCounts.from_json(leg.row(job).counts)
    assert leg.row(job).state == "done"
    assert counts.skipped["org_full"] == 3 and counts.documents == 0
    assert "source_full" not in counts.skipped
    assert OLD_DAY not in docs.written() and NEXT_DAY not in docs.written()


def test_an_import_spends_its_own_allowance_and_goes_on_next_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.messages[DESIGN].append(_msg(OLD + timedelta(days=1), "next day"))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    monkeypatch.setattr(archive_leg, "ARCHIVE_DOCUMENTS_PER_TURN", 1)

    result = _turn(world, src, monkeypatch)
    assert leg.row(job).state == "running" and result.continues
    assert OLD_DAY in docs.written() and NEXT_DAY not in docs.written()

    # A stop comes at a member boundary: the floor's day file is a later turn's.
    for _ in range(3):
        if leg.row(job).state == "done":
            break
        _turn(world, src, monkeypatch)
    assert leg.row(job).state == "done"
    assert [docs.written().count(u) for u in (OLD_DAY, NEXT_DAY)] == [1, 1]


def _imported(docs: _Docs, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads of a job's copies answered from the turn's documents: each live copy
    under the prefix whose stored row names the job, at its head's revision."""

    def live(prefix: str, job_id: str) -> list[str]:
        return sorted(
            uri
            for uri, row in docs.rows.items()
            if row["import_job"] == job_id and uri.startswith(prefix)
        )

    async def import_copies(
        org: str, ns: str, prefix: str, tag: str, job_id: str, *, after: str, **_: Any
    ) -> list[tuple[str, int]]:
        return [(uri, docs.heads[uri].revision) for uri in live(prefix, job_id) if uri > after]

    async def undo_figures(
        org: str, ns: str, prefix: str, tag: str, job_id: str, head: bytes, **_: Any
    ) -> tuple[int, str]:
        return len(live(prefix, job_id)), ""

    async def removed_since(org: str, ns: str, prefix: str, *_: Any, **__: Any) -> int:
        return sum(uri.startswith(prefix) for uri in docs.retired)

    monkeypatch.setattr(archive_imports, "import_copies", import_copies)
    monkeypatch.setattr(archive_imports, "undo_figures", undo_figures)
    monkeypatch.setattr(archive_imports, "removed_since", removed_since)


def _done(world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch) -> JobRow:
    """An import of `design`'s two old days that ended done."""
    src = _added(world, links=LINKS)
    _channels(world)
    world.slack.messages[DESIGN].append(_msg(OLD + timedelta(days=1), "next day"))
    job = leg.job(world, src)
    _turn(world, src, monkeypatch)
    leg.confirm(job)
    _turn(world, src, monkeypatch)
    assert leg.row(job).state == "done"
    assert {OLD_DAY, NEXT_DAY} <= set(docs.rows)
    _imported(docs, monkeypatch)
    docs.retired.clear()
    return job


def _undo_turn(world: _World, leg: Leg, monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """A turn of the last job's source; the pass's document bound before and after each
    undo leg it ran."""
    charged: list[tuple[int, int]] = []
    real = archive_leg._run_undo

    async def run_undo(turn: Any, view: Any, now: datetime) -> bool:
        left = turn.t.run.left
        more = await real(turn, view, now)
        charged.append((left, turn.t.run.left))
        return more

    monkeypatch.setattr(archive_leg, "_run_undo", run_undo)
    assert leg.src is not None
    _turn(world, leg.src, monkeypatch)
    return charged


def test_an_undo_retires_the_job_s_copies_and_leaves_live_sync_s(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _done(world, docs, leg, monkeypatch)
    live = sorted(uri for uri, row in docs.rows.items() if not row["import_job"])
    leg.undo(job, 2)

    charged = _undo_turn(world, leg, monkeypatch)

    row = leg.row(job)
    assert row.state == "undone"
    assert docs.retired == [OLD_DAY, NEXT_DAY]
    assert live and sorted(uri for uri in docs.rows if uri in live) == live
    assert UndoCounts.of(json.loads(row.counts)) == UndoCounts(
        documents=2, removed=2, outcome="undone"
    )
    # The undo spends the leg's own allowance, never the pass's document bound.
    ((before, after),) = charged
    assert before == after


def test_an_undo_keeps_a_copy_rewritten_past_its_revision_and_a_held_one(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _done(world, docs, leg, monkeypatch)
    leg.undo(job, 2)
    world.held = HeldSet({}, {OLD_DAY: (1,)})  # a hold covers one copy
    real = archive_imports.import_copies

    async def read_then_rewritten(*args: Any, **kw: Any) -> list[tuple[str, int]]:
        page = await real(*args, **kw)
        if (head := docs.heads.get(NEXT_DAY)) is not None:  # live sync writes it again
            docs.heads[NEXT_DAY] = head._replace(revision=head.revision + 1)
            docs.rows[NEXT_DAY]["import_job"] = ""
        return page

    monkeypatch.setattr(archive_imports, "import_copies", read_then_rewritten)

    _undo_turn(world, leg, monkeypatch)

    row = leg.row(job)
    assert row.state == "undone" and docs.retired == []
    assert {OLD_DAY, NEXT_DAY} <= set(docs.rows)
    assert UndoCounts.of(json.loads(row.counts)) == UndoCounts(
        documents=2, held=1, rewritten=1, outcome="undone"
    )


def test_an_undo_spends_its_own_allowance_and_goes_on_next_turn(
    world: _World, docs: _Docs, leg: Leg, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _done(world, docs, leg, monkeypatch)
    leg.undo(job, 2)
    monkeypatch.setattr(archive_leg, "ARCHIVE_DOCUMENTS_PER_TURN", 1)

    _undo_turn(world, leg, monkeypatch)
    assert leg.row(job).state == "undoing" and docs.retired == [OLD_DAY]

    _undo_turn(world, leg, monkeypatch)
    assert leg.row(job).state == "undone" and docs.retired == [OLD_DAY, NEXT_DAY]
