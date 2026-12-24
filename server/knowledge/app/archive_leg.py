"""The archive import leg (docs/architecture/document-sources.md#archive-import): after
its live legs, a chat source's sync turn takes the source's oldest previewing import job
on and previews it, writing nothing but the job's own rows.

The leg reads the export from its upload parts (`archive_parts`): the member list, then
`users.json`, whose workspace must be the source's before anything else is read, then
`channels.json`. Each channel is admitted by the turn's own statuses, probed this turn
(`ArchiveTurn.admission`), and by the request's channels; a channel neither admits is
counted from the member list as day files never read, and a direct, group or
multi-person conversation always is. An admitted channel is read twice: an index pass
over its day files, in day order, records each thread's root day and reply days, keeping
at the channel's end only the threads that cross days, and the day files holding
messages of another UTC day than their own; an item pass then plans each thread whole at
its root's day, gathering replies from other days through the index (each other day
file read once for all the threads of a day), and each UTC day's messages outside any
thread as its channel-day, gathered from every day file holding them, so an export cut
at another midnight than UTC's gives the channel-days live sync writes. Every planned
document goes through the floor rule (the floor's whole UTC day is live sync's), the
held-address rule (any stored copy wins) and the turn's judge, which applies live sync's
rules with no side effect.

The walk checkpoints on the job row: its counts and position at most every
`CHECKPOINT_S` and at every stop, and the channel's index on the job's index row at each
stop in the index pass and before the first save of its item pass, so no turn reads a
channel's day files twice for its index. A leg stops at its pass's leg time and asks for
the next turn; a cancel stops it at a member boundary, its counts kept. A turn that
cannot settle the channel the walk stopped in pauses the job there, unadvanced, before
it opens the export, and a channel whose status changed otherwise starts the preview
over. The preview ends `previewed` with its hash and an expiry `ARCHIVE_PREVIEW_TTL`
away, during which the job holds its parts.

One leg runs in a process at a time (`ARCHIVE_LEGS_PER_PROCESS`), whichever concurrent
sync or request worker turns ask, so the process holds one leg's memory at most: two
upload parts, one member and its parse tree, the channel's thread index and
`REPLY_CACHE_BYTES` of parsed day files. A leg that finds the slot held, or its pass's
leg time spent (`Pass.leg_time`), does no work and asks for a turn; so does one that
stops with work left, once it has left the slot. A request the namespace's sources
lease refuses is logged and leaves the job to the next sync pass.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Final, Literal, Protocol

from server.auth import machines
from server.clients import slack
from server.core import leases
from server.core.datetimes import utc_now
from server.knowledge.app import archive_import, archive_parts, screening
from server.knowledge.app import source_sync as sync
from server.knowledge.app.archive_parts import ArchiveReader, ArchiveUnreadable, MemberTooLarge
from server.knowledge.domain.archive_jobs import (
    ARCHIVE_IMPORT_MIGRATION,
    ARCHIVE_PREVIEW_TTL,
    ENDED,
    KNOWN,
    JobView,
    effective_state,
    live_state,
)
from server.knowledge.domain.slack import day_address, parse_ts, thread_address
from server.knowledge.domain.slack_archive import (
    ArchiveChannel,
    ArchiveCounts,
    ArchiveFormatError,
    ArchiveItem,
    ArchiveLayout,
    ArchivePaused,
    ArchiveUser,
    Judged,
    SkipReason,
    ThreadSpan,
    add_day,
    archive_team,
    channel_day,
    channel_days,
    cross_day,
    days_done,
    flat_by_day,
    index_after,
    index_from_json,
    index_to_json,
    layout,
    orphans_of,
    parse_channels,
    parse_day,
    parse_users,
    plan_members,
    plan_message,
    preview_digest,
    replies_by_thread,
    roots_of,
    spread_from_json,
    spread_to_json,
    thread_messages,
)
from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, json_object
from server.knowledge.store import archive_imports
from server.observability import audit

log = logging.getLogger(__name__)

CHECKPOINT_S: Final = 10.0  # not a setting: the most preview work a crash repeats
CANCEL_CHECK_S: Final = 5.0  # not a setting: how stale a cancel may be when the leg reads it
# not a setting: parsed day files kept for gathering replies, each charged PARSED_FACTOR
# times its bytes, about what its parse tree takes (archive_parts).
REPLY_CACHE_BYTES: Final = 64 * 2**20
PARSED_FACTOR: Final = 8
LEG_FAILURES_MAX: Final = 5  # not a setting: failing turns in a row before a job ends failed
# not a setting: the legs one process runs at once, whichever concurrent sync or request
# worker turns ask, so a process holds one leg's memory at most. Taken without waiting.
ARCHIVE_LEGS_PER_PROCESS: Final = 1
_LEG_SLOT = asyncio.Semaphore(ARCHIVE_LEGS_PER_PROCESS)
# The turn's own errors: its handlers end it (a lost lease, a removed source, a rate limit,
# a refused token), and no job row is written after them.
_TURNS: Final = (sync.SourceGone, leases.LeaseLost, slack.Throttled, slack.CredentialRefused)
# The day files of a channel, as the layout lists them: (day, member name).
_Days = Sequence[tuple[date, str]]


class ArchiveTurn(Protocol):
    """What the leg asks of the sync turn it runs in (`source_sync_slack._ArchiveSide`):
    this turn's own view of the source, with no upstream call beyond the turn's."""

    src: KnowledgeSource
    team_id: str

    def admission(self, channel_id: str) -> SkipReason | None:
        """None when the turn reads the channel live now, else why it does not."""
        ...

    def live_status(self, channel_id: str) -> str:
        """For `not_read_live`: `not_held`, or the source's follow status of the channel."""
        ...

    def floor(self, channel_id: str) -> datetime: ...

    def uri(self, address: str) -> str:
        """`address` as the source's copy of it is stored, which the held-address rule
        and the judge read it by: a member-access source's with its source's suffix."""
        ...

    def held(self, uri: str) -> tuple[Literal["", "live", "imported"], str]:
        """Whether a copy is stored at the address, and the import job of one an import
        wrote."""
        ...

    async def room(self, planned: int) -> bool:
        """Whether the source's document ceiling and the org's limit take one more
        document beside `planned`."""
        ...

    def start_leg(self) -> bool:
        """Starts the leg's clock at the pass's leg time left; False when none is left."""
        ...

    def end_leg(self) -> None:
        """Charges the pass the time the leg took."""
        ...

    def stopping(self) -> bool:
        """Whether the leg's time is spent: the pass's leg time, or the pass's own end. A
        lost turn lease cancels the turn, the leg with it (`leases.cluster_lease`)."""
        ...

    def seed_users(self, users: Mapping[str, ArchiveUser]) -> None: ...

    async def judge(self, channel_id: str, item: ArchiveItem) -> Judged:
        """Live sync's rules on the item, with no write and no record kept; ArchivePaused
        when they cannot be applied yet."""
        ...

    async def request_turn(self) -> None: ...

    def progressed(self) -> None:
        """Marks the turn as leaving work for the next one."""
        ...


class _Cancelled(Exception):
    """A cancel reached the leg at a member boundary; `counts` are its figures there."""

    def __init__(self, counts: ArchiveCounts) -> None:
        super().__init__("cancelled")
        self.counts = counts


class _Restart(Exception):
    """The walk's checkpoint no longer fits what the turn reads: the preview starts over."""


def _now() -> datetime:
    return utc_instant(utc_now())


def _monotonic() -> float:
    return time.monotonic()


async def leg_open() -> bool:
    """Whether every live process runs the job table's migration, kept 30 s per process; a
    fleet that cannot be read keeps the leg closed. The leg waits for it, refusing nothing."""
    return await machines.fleet_at_cached(ARCHIVE_IMPORT_MIGRATION)


async def run_leg(turn: ArchiveTurn) -> None:
    """The source's import jobs for this turn: those that ended while no leg ran are
    settled, then the oldest previewing job is previewed under the process's leg slot."""
    try:
        await _leg(turn)
    except _TURNS:
        raise
    except Exception as e:  # noqa: BLE001 — a job table that cannot be read or written must not fail the live turn the leg follows; the next turn tries again
        src = turn.src
        log.warning(
            "archive import %s/%s: leg not run: %s", src.namespace, src.name, type(e).__name__
        )


async def _leg(turn: ArchiveTurn) -> None:
    views = await archive_import.jobs_of(turn.src)
    now = _now()
    await _settle(views, now)
    view = _actionable(views, now)
    if view is None:
        return
    # No await between the check and the take, so a second turn never waits on the slot.
    if _LEG_SLOT.locked() or not turn.start_leg():
        # A later turn with the slot free and leg time left takes the job on.
        await _ask_turn(turn)
        return
    async with _LEG_SLOT:
        try:
            more = await _run_job(turn, view)
        finally:
            turn.end_leg()
    if more:
        await _ask_turn(turn)


async def _ask_turn(turn: ArchiveTurn) -> None:
    """Marks the turn as leaving work, then asks for the next turn, out of the slot and
    the leg's time. A request the namespace's sources lease refuses leaves the job, its
    position saved, to the next sync pass."""
    turn.progressed()
    try:
        await turn.request_turn()
    except _TURNS:
        raise
    except Exception as e:  # noqa: BLE001 — a refused request must not fail the job's turn; the sync pass takes the job up
        src = turn.src
        log.warning(
            "archive import %s/%s: next turn not asked: %s",
            src.namespace,
            src.name,
            type(e).__name__,
        )


def _actionable(views: Sequence[JobView], now: datetime) -> JobView | None:
    """The oldest job reading `previewing`. A job in a state this build does not know is
    left to the build that wrote it, and so is every later job of the source."""
    for view in sorted(views, key=lambda v: (v.job.created_at, v.job.job_id)):
        state = effective_state(view, now)
        if state not in KNOWN:
            return None
        if state == "previewing":
            return view
    return None


async def _settle(views: Sequence[JobView], now: datetime) -> None:
    """Ends the jobs no leg will drive again: a cancelled run, and a stalled job by how it
    stalled (`live_state`). A stalled undo gets back the ended state it started from, so
    the import's outcome stays. A state this build does not know is left as it is."""
    for view in views:
        state = effective_state(view, now)
        if state == "cancelling":
            await _Job(view).end("cancelled")
        elif state == "stalled":
            how = live_state(view, now)
            if how in ("queued", "previewing", "running"):
                await _Job(view).end("failed", error="job_stalled")
            elif how == "cancelling":
                await _Job(view).end("cancelled")
            elif how in ("undo_queued", "undoing"):
                await _restore(_Job(view), how)


async def _restore(job: _Job, how: str) -> None:
    """A stalled undo's job back in the ended state it had: the stored one when the undo
    never started, else the one the undo recorded. The undo is marked taken up, so no
    undo is pending, and the counts so far stay. A job with no ended state to go back to
    is left as it is, as one in a state this build does not know is."""
    row = job.row
    cp = json_object(row.checkpoint)
    state = row.state if how == "undo_queued" else cp.get("undo_from")
    if not (isinstance(state, str) and state in ENDED):
        return
    undo = job.view.decisions.get("undo")
    if undo is not None:
        cp["undo_of"] = undo.created_at.isoformat()
    await job.write(state=state, checkpoint=json.dumps(cp, sort_keys=True))
    log.warning(
        "archive import %s/%s: job %s undo stalled, back to %s",
        row.namespace,
        row.source_name,
        row.job_id,
        state,
    )
    await audit.emit(
        "knowledge.source.archive_import.ended",
        org=row.org,
        namespace=row.namespace,
        actor=SYNC_WORKER_ACTOR,
        subject={
            "source_name": row.source_name,
            "job_id": row.job_id,
            "state": state,
            "undo": "stalled",
        },
    )


async def _run_job(turn: ArchiveTurn, view: JobView) -> bool:
    """The job's walk in this turn; whether a later turn goes on with it."""
    job = _Job(view)
    # The screen's fleet latch: no document is judged by a screen the fleet does not run.
    if not await screening.screen_open():
        await job.pause("screen_unavailable")
        return False
    walk: _Walk | None = None
    more = False
    try:
        _settled_or_pause(turn, job)
        walk = await _open(turn, job)
        more = walk is not None and await walk.run()
    except _TURNS:
        raise
    except ArchivePaused as e:
        # A new pause asks for one turn, so an error that passes costs a request gap; one
        # that stays waits for the sync passes, and reads stalled after a week.
        more = await job.pause(e.reason)
    except _Cancelled as e:
        await job.end("cancelled", counts=e.counts)
    except ArchiveUnreadable as e:
        # The person's file is refused; stored parts gone fail the job, an operator's matter.
        state = "refused" if e.code == "archive_unreadable" else "failed"
        await job.end(state, error=e.code, error_reason=e.reason)
    except ArchiveFormatError as e:
        await job.end("refused", error="archive_unreadable", error_reason=e.reason)
    except Exception as e:  # noqa: BLE001 — one failing import must not fail its source's live turn; the job retries next turn, LEG_FAILURES_MAX times
        await job.failed_turn(e)
    log.info(
        "archive import %s/%s: job %s %s, %d members, %d documents planned",
        view.job.namespace,
        view.job.source_name,
        view.job.job_id,
        job.row.state,
        walk.members if walk else 0,
        walk.counts.documents if walk else 0,
    )
    return more


def _settled_or_pause(turn: ArchiveTurn, job: _Job) -> None:
    """ArchivePaused when this turn could not settle the channel the walk stopped in: the
    job waits there, unadvanced, and the export is not opened for a walk that cannot go
    on."""
    at = json_object(job.row.checkpoint).get("channel")
    if isinstance(at, str) and at and turn.admission(at) == "state_unreadable":
        raise ArchivePaused("state_unreadable")


async def _open(turn: ArchiveTurn, job: _Job) -> _Walk | None:
    """The export opened, its lists read and its workspace checked, before any channel's
    day file is read; None once a foreign workspace's export ended the job refused."""
    row = job.row
    job.started = row.started_at or _now()
    parts = await archive_parts.locate_parts(row.org, row.namespace, row.part_sha256)
    reader = await archive_parts.open_archive(row.org, row.namespace, parts)
    plan = plan_members([m.name for m in reader.members])
    if plan.channels_json is None:
        raise ArchiveUnreadable("archive_unreadable", "no_channels_json")
    users = await _list(reader, plan.users_json, parse_users, "no_users_json")
    team = archive_team(users)
    if team != turn.team_id:  # '' on a tie matches no source
        await job.end("refused", error="archive_wrong_workspace", team_id=team)
        return None
    channels = await _list(reader, plan.channels_json, parse_channels, "no_channels_json")
    turn.seed_users(users)
    return _Walk(turn, job, reader, layout(plan, channels), team)


async def _list[T](
    reader: ArchiveReader, name: str | None, parse: Callable[[bytes], T], missing: str
) -> T:
    """A list member parsed; a missing or oversized one is a file this does not read."""
    member = reader.member(name) if name else None
    if member is None:
        raise ArchiveUnreadable("archive_unreadable", missing)
    try:
        return await reader.read_json(member, parse)
    except MemberTooLarge:
        raise ArchiveUnreadable("archive_unreadable", "list_too_large") from None


def _failures(cp: Mapping[str, Any]) -> int:
    value = cp.get("failures")
    return value if isinstance(value, int) else 0


class _Job:
    """One job's row as this leg last wrote it: the leg holds the turn lease, so it is the
    row's one writer."""

    def __init__(self, view: JobView) -> None:
        self.view = view
        self.row = view.job
        self.started = view.job.started_at  # set once a leg opens the export

    async def write(self, *, at: datetime | None = None, **changes: Any) -> None:
        stamp = at or _now()
        fields: dict[str, Any] = {"paused_reason": "", **changes}
        row = replace(self.row, changed_at=stamp, started_at=self.started, **fields)
        await archive_imports.insert_job(row)
        self.row = row

    async def end(
        self,
        state: str,
        *,
        counts: ArchiveCounts | None = None,
        error: str = "",
        error_reason: str = "",
        **changes: Any,
    ) -> None:
        """The job's final row; a reason code goes in its counts, read back by `view`. An
        end on an error logs one warning with its code and reason code."""
        final = counts if counts is not None else ArchiveCounts.from_json(self.row.counts)
        if error_reason:
            final.extra["error_reason"] = error_reason
        if error:
            log.warning(
                "archive import %s/%s: job %s %s: %s %s",
                self.row.namespace,
                self.row.source_name,
                self.row.job_id,
                state,
                error,
                error_reason or "-",
            )
        at = _now()
        await self.write(
            at=at, state=state, error=error, ended_at=at, counts=final.to_json(), **changes
        )

    async def pause(self, reason: str) -> bool:
        """Writes the pause once, and whether it did: a job paused unchanged for JOB_STALL
        reads stalled."""
        if self.row.paused_reason == reason:
            return False
        log.info(
            "archive import %s/%s: job %s paused: %s",
            self.row.namespace,
            self.row.source_name,
            self.row.job_id,
            reason,
        )
        await self.write(paused_reason=reason)
        return True

    async def failed_turn(self, e: Exception) -> None:
        """A failed turn counted on the stored checkpoint, which a turn that advances a
        member resets; the job ends failed at LEG_FAILURES_MAX in a row."""
        log.warning(
            "archive import %s/%s: job %s turn failed: %s",
            self.row.namespace,
            self.row.source_name,
            self.row.job_id,
            type(e).__name__,
        )
        cp = json_object(self.row.checkpoint)
        failures = _failures(cp) + 1
        if failures >= LEG_FAILURES_MAX:
            await self.end("failed", error="leg_failed")
            return
        await self.write(checkpoint=json.dumps({**cp, "failures": failures}, sort_keys=True))

    async def cancelled(self) -> bool:
        row = self.row
        return await archive_imports.cancel_requested(
            row.org, row.namespace, row.source_name, row.job_id
        )


@dataclass(frozen=True, slots=True)
class _DayFile:
    """A day file's messages, its replies by the thread ts each answers and its messages
    outside a thread by their UTC day, grouped once as the file is parsed."""

    messages: list[dict[str, Any]]
    replies: dict[str, list[Mapping[str, Any]]]
    flat: dict[date, list[Mapping[str, Any]]]


def _decoded(
    stored: Mapping[str, Any],
) -> tuple[dict[str, ThreadSpan], dict[date, tuple[date, ...]]]:
    """An index row's thread index and spread."""
    return index_from_json(stored.get("index")), spread_from_json(stored.get("days"))


class _Parsed:
    """Parsed day files, least recently used out first, within REPLY_CACHE_BYTES at
    PARSED_FACTOR times each file's bytes."""

    def __init__(self) -> None:
        self._held: OrderedDict[str, tuple[_DayFile, int]] = OrderedDict()
        self._weight = 0

    def get(self, name: str) -> _DayFile | None:
        hit = self._held.get(name)
        if hit is None:
            return None
        self._held.move_to_end(name)
        return hit[0]

    def put(self, name: str, parsed: _DayFile, size: int) -> None:
        weight = PARSED_FACTOR * size
        if weight > REPLY_CACHE_BYTES:
            return
        while self._held and self._weight + weight > REPLY_CACHE_BYTES:
            _, (_, dropped) = self._held.popitem(last=False)
            self._weight -= dropped
        self._held[name] = (parsed, weight)
        self._weight += weight


@dataclass(slots=True)
class _Walk:
    """One job's walk over the export in one turn: its figures and position, saved on the
    job row together, so a later turn resumes where the last save left it."""

    turn: ArchiveTurn
    job: _Job
    reader: ArchiveReader
    lay: ArchiveLayout
    team: str
    counts: ArchiveCounts = field(default_factory=ArchiveCounts)
    # {channel, member, phase: index | items, failures}; no channel before the first save
    cp: dict[str, Any] = field(default_factory=dict)
    # The channel's thread index, and the channel whose final index the index row holds.
    index: dict[str, ThreadSpan] = field(default_factory=dict)
    index_saved: str = ""
    # The channel's day files holding messages of other UTC days (on the index row too),
    # and the UTC channel-days each day file plans (`channel_days`).
    spread: dict[date, tuple[date, ...]] = field(default_factory=dict)
    planned: dict[date, list[tuple[date, tuple[date, ...]]]] = field(default_factory=dict)
    by_day: dict[date, str] = field(default_factory=dict)  # the channel's day -> member
    parsed: _Parsed = field(default_factory=_Parsed)
    requested: frozenset[str] = frozenset()
    members: int = 0  # day files read this leg, for its log line
    saved_at: float = 0.0  # when the job row was last saved
    cancel_at: float = 0.0  # when a cancel was last read

    def __post_init__(self) -> None:
        self.saved_at = self.cancel_at = _monotonic()
        self.requested = frozenset(self.job.row.channels)
        cp = json_object(self.job.row.checkpoint)
        if cp.get("channel") in self.lay.days:
            self.counts, self.cp = ArchiveCounts.from_json(self.job.row.counts), cp
        else:
            self._fresh(_failures(cp))

    def _fresh(self, failures: int = 0) -> None:
        """Counts for a walk from the start: the channels and their day files, and the
        conversations' day files, which are never read, from the member list."""
        lay = self.lay
        self.counts = ArchiveCounts(
            channels_found=len(lay.channels),
            days_total=sum(len(days) for days in lay.days.values()),
        )
        if lay.conversations_skipped:
            self.counts.not_read_days("", "conversation_not_read", lay.conversations_skipped)
        self.cp = {"failures": failures}

    async def run(self) -> bool:
        """The walk from its checkpoint; whether it stopped with work left."""
        try:
            return await self._walk()
        except _Restart:
            log.info("archive import: job %s starts its preview over", self.job.row.job_id)
            self._fresh()
            return await self._walk()

    async def _walk(self) -> bool:
        channels = self.lay.channels
        at = str(self.cp.get("channel") or "")
        start = next((i for i, c in enumerate(channels) if c.channel_id == at), 0)
        for channel in channels[start:]:
            resumed = channel.channel_id == at
            reason = self._reason(channel.channel_id)
            # A resumed channel's figures so far were counted under another answer; one the
            # turn could not settle paused the job before the export was opened.
            if reason and resumed:
                raise _Restart
            if reason:
                self._skip(channel, reason)
            elif not await self._channel(channel, resumed=resumed):
                await self.save(force=True)
                return True
        await self._finish()
        return False

    def _reason(self, channel_id: str) -> SkipReason | None:
        """Why the channel is not read: the turn's answer first, even for a channel the
        request names, then the request's channels."""
        if reason := self.turn.admission(channel_id):
            return reason
        if self.requested and channel_id not in self.requested:
            return "outside_request"
        return None

    def _skip(self, channel: ArchiveChannel, reason: SkipReason) -> None:
        """A channel skipped whole: its day files counted from the member list, none read."""
        cid = channel.channel_id
        status = self.turn.live_status(cid) if reason == "not_read_live" else ""
        self.counts.channel(cid, channel.name, reason, live_status=status)
        if days := len(self.lay.days[cid]):
            self.counts.not_read_days(cid, reason, days)

    async def _channel(self, channel: ArchiveChannel, *, resumed: bool) -> bool:
        """The channel's index pass, then its item pass; False at a stop."""
        cid = channel.channel_id
        self.counts.channel(cid, channel.name)
        if not resumed:
            self.counts.channels_importable += 1
        days = self.lay.days[cid]
        self.by_day = dict(days)
        if resumed and self.cp.get("phase") == "items":
            if await self._stored_index(cid) is None:
                raise _Restart  # the item pass needs the channel's whole index
            self.index_saved = cid
            return await self._items(cid, days, str(self.cp.get("member") or ""))
        if not await self._index_pass(cid, days, resumed=resumed):
            return False
        return await self._items(cid, days, "")

    async def _stored_index(self, cid: str) -> str | None:
        """Takes the job's index row when it is the channel's, its thread index and spread,
        and answers the member it reached; None for another channel's row or none. The row
        is decoded in a worker thread, as a day file is parsed: at an index stop it holds
        every thread seen."""
        row = self.job.row
        stored = await archive_imports.index_of(row.org, row.namespace, row.source_name, row.job_id)
        if stored is None or stored.get("channel") != cid:
            return None
        self.index, self.spread = await asyncio.to_thread(_decoded, stored)
        return str(stored.get("member") or "")

    async def _index_pass(self, cid: str, days: _Days, *, resumed: bool) -> bool:
        """Each day file of the channel read once for its thread index and its spread, from
        where the index row left them; at a stop the row keeps every thread seen, so a
        reply on a later day still finds its root's day. False at a stop."""
        self.index, self.spread, self.index_saved = {}, {}, ""
        after = (await self._stored_index(cid) if resumed else None) or ""
        for day, name in days[index_after(days, after) :]:
            if (parsed := await self._day(name)) is not None:
                add_day(self.index, day, parsed.messages)
                if others := tuple(d for d in parsed.flat if d != day):
                    self.spread[day] = others
            self.cp = {"channel": cid, "member": name, "phase": "index", "failures": 0}
            if await self._stopping():
                await self._save_index(cid, name)
                return False
            await self.save()
        self.index = cross_day(self.index)
        self.cp = {"channel": cid, "member": "", "phase": "items", "failures": 0}
        return True

    async def _save_index(self, cid: str, member: str) -> None:
        index = await asyncio.to_thread(index_to_json, self.index)  # off the loop, as decoded
        body = {
            "channel": cid,
            "member": member,
            "index": index,
            "days": spread_to_json(self.spread),
        }
        await archive_imports.insert_index(self.job.row, body, at=_now())
        self.index_saved = cid if self.cp.get("phase") == "items" else ""

    async def _items(self, cid: str, days: _Days, after: str) -> bool:
        """Each day file after `after` planned: the threads rooted on it, then the UTC
        channel-days it plans, which take what other day files hold of them even when
        this one is past the reader's bounds. False at a stop."""
        self.planned = channel_days(self.by_day, self.spread)
        for day, name in days[index_after(days, after) :]:
            parsed = await self._day(name)
            if parsed is None:
                self.counts.not_read_days(cid, "member_too_large", 1)
            else:
                await self._threads(cid, day, parsed)
            await self._channel_days(cid, day, parsed)
            self.cp = {"channel": cid, "member": name, "phase": "items", "failures": 0}
            if await self._stopping():
                return False
            await self.save()
        return True

    async def _threads(self, cid: str, day: date, parsed: _DayFile) -> None:
        """Each thread rooted in a day file, whole; then each reply of the file whose root
        the export lacks, counted alone."""
        floor = self.turn.floor(cid)
        since, until = self.job.row.since, self.job.row.until
        roots = roots_of(parsed.messages)
        elsewhere = await self._replies_elsewhere(roots, day)
        for root in roots:
            ts = str(root["ts"])
            thread = thread_messages(root, [*parsed.replies.get(ts, ()), *elsewhere.get(ts, ())])
            if not thread:
                continue
            self.counts.threads += 1
            # A thread is decided by its root, never by its replies.
            reason = plan_message(root, floor=floor, since=since, until=until)
            uri = self.turn.uri(thread_address(self.team, cid, ts))
            await self._item(cid, ArchiveItem(uri, "thread", day, ts, thread), reason)
        self._add(cid, "root_not_in_archive", len(orphans_of(parsed.messages, self.index)))

    async def _channel_days(self, cid: str, day: date, parsed: _DayFile | None) -> None:
        """The UTC channel-days a day file plans, each gathered from every day file holding
        its messages outside a thread, at the address live sync writes it; each message
        left out under its own verdict (the floor's UTC day and later are live sync's)."""
        floor = self.turn.floor(cid)
        since, until = self.job.row.since, self.job.row.until
        for utc, files in self.planned.get(day, ()):
            parts = [await self._file(f, day, parsed) for f in files]
            flat = channel_day(p.flat.get(utc, ()) for p in parts if p is not None)
            verdicts = [(m, plan_message(m, floor=floor, since=since, until=until)) for m in flat]
            for why, n in Counter(why for _, why in verdicts if why).items():
                self._add(cid, why, n)
            if keep := tuple(m for m, why in verdicts if why is None):
                uri = self.turn.uri(day_address(self.team, cid, utc))
                await self._item(cid, ArchiveItem(uri, "day", utc, "", keep), None)

    async def _file(self, file_day: date, day: date, parsed: _DayFile | None) -> _DayFile | None:
        """The day file of `file_day`: `parsed` for the one being planned, else read."""
        if file_day == day:
            return parsed
        name = self.by_day.get(file_day)
        return await self._day(name) if name else None

    async def _replies_elsewhere(
        self, roots: Sequence[Mapping[str, Any]], day: date
    ) -> dict[str, list[Mapping[str, Any]]]:
        """The replies, by thread ts, that the threads rooted on `day` have on the other
        days the index records for them. Each such day file is read once for all of them,
        so one too large to keep among the parsed files is not parsed once a thread."""
        wanted: dict[date, list[str]] = {}
        for root in roots:
            ts = str(root["ts"])
            if (span := self.index.get(ts)) is not None:
                for other in span.reply_days:
                    if other != day:
                        wanted.setdefault(other, []).append(ts)
        found: dict[str, list[Mapping[str, Any]]] = {}
        for other in sorted(wanted):
            name = self.by_day.get(other)
            if name and (parsed := await self._day(name)) is not None:
                for ts in wanted[other]:
                    found.setdefault(ts, []).extend(parsed.replies.get(ts, ()))
        return found

    async def _item(self, cid: str, item: ArchiveItem, reason: SkipReason | None) -> None:
        """One planned document: skipped for `reason`, held by a stored copy (live wins),
        kept out by the judge, past the source's room, or planned."""
        n = len(item.messages)
        if reason:
            self._add(cid, reason, n)
            return
        held, job_id = self.turn.held(item.uri)
        if held == "live":
            self._add(cid, "exists_live", n)
            self.counts.documents_held_live += 1
            return
        if held == "imported" and job_id != self.job.row.job_id:
            self._add(cid, "already_imported", n)
            return
        judged = await self.turn.judge(cid, item)
        for why, dropped in judged.dropped.items():
            self._add(cid, why, dropped)
        if judged.reason:
            self._add(cid, judged.reason, n - sum(judged.dropped.values()))
            return
        if not await self.turn.room(self.counts.documents):
            self._add(cid, "source_full", len(judged.kept))
            return
        self.counts.add(cid, None, len(judged.kept), documents=1)
        for m in (judged.kept[0], judged.kept[-1]):
            if (at := parse_ts(str(m.get("ts") or ""))) is not None:
                self.counts.seen(at)

    def _add(self, cid: str, reason: SkipReason, n: int) -> None:
        if n:
            self.counts.add(cid, reason, n)

    async def _day(self, name: str) -> _DayFile | None:
        """A day file parsed, from the parsed files kept when there; None for one past the
        reader's member bounds."""
        if (hit := self.parsed.get(name)) is not None:
            return hit
        member = self.reader.member(name)
        if member is None:
            return None
        try:
            messages = await self.reader.read_json(member, parse_day)
        except MemberTooLarge:
            return None
        self.members += 1
        parsed = _DayFile(messages, replies_by_thread(messages), flat_by_day(messages))
        self.parsed.put(name, parsed, member.size)
        return parsed

    async def _stopping(self) -> bool:
        """At a member boundary: whether the leg's time is spent. A cancel read there, at
        most CANCEL_CHECK_S stale, ends the walk."""
        if self.turn.stopping():
            return True
        now = _monotonic()
        if now - self.cancel_at >= CANCEL_CHECK_S:
            self.cancel_at = now
            if await self.job.cancelled():
                self.counts.days_read = days_done(self.lay, self.cp)
                raise _Cancelled(self.counts)
        return False

    async def save(self, *, force: bool = False) -> None:
        """The counts and the position on the job row, at most every CHECKPOINT_S unless
        `force`; the walk's progress in day files comes from the position. The channel's
        whole index goes on the index row before the first save of its item pass."""
        now = _monotonic()
        if not force and now - self.saved_at < CHECKPOINT_S:
            return
        cid = str(self.cp.get("channel") or "")
        if self.cp.get("phase") == "items" and self.index_saved != cid:
            await self._save_index(cid, "")
        self.counts.days_read = days_done(self.lay, self.cp)
        await self.job.write(
            counts=self.counts.to_json(),
            checkpoint=json.dumps(self.cp, sort_keys=True),
            team_id=self.team,
        )
        self.saved_at = now

    async def _finish(self) -> None:
        """`previewed`, with the hash a confirm sends back and the preview's expiry."""
        as_of = _now()
        self.counts.days_read = self.counts.days_total
        figures = self.counts.to_json()
        await self.job.write(
            at=as_of,
            state="previewed",
            team_id=self.team,
            preview=figures,
            preview_sha256=preview_digest(self.job.row, self.counts, as_of),
            expires_at=as_of + ARCHIVE_PREVIEW_TTL,
            counts=figures,
            checkpoint="{}",
        )
