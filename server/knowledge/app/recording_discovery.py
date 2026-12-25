"""One sync turn of a `recording` source read by scope: the meetings of the store users it
names, or of every active user of the store account but the excluded ones, found by dated
listings, never by meeting id.

An account scope lists the account's active users first, every page of them. An account
with more than `knowledge_recording_account_max_users` ends the turn `too_many_users`
before any meeting is listed, written or retired, its position unchanged: when the store
answers the account's total, that takes one request.

A full listing walks the windows of the last `backfill_days` (`recording_scope.plan_windows`),
newest first, and each window for every user in `user_key` order before the next one. A
user's window is listed whole, every page of its chain, before any of its meetings is
written, so a page token the store refuses (`PageTokenExpired`) walks the window again from
its first page and never writes a meeting twice; after PAGE_RESTARTS restarts the turn ends
`page_token_expired`. Once the walk completes, each incremental listing reads from SETTLE_S
before the start of the last complete one to the day it starts, however many turns it
takes; it lists INCREMENTAL_BATCH users before it writes them, so it reads the stored
copies at what it listed once a batch, and a pass bound reached while it lists costs at
most one batch's listing. A full listing starts when one is due a full interval after the
last full walk ended, when the source was paused past a window, and when its config
changed. A full sync request is served by the first full walk that begins after it
(`sources.full_request_waits`): one made while a walk runs lets that walk finish, and the
turn that finishes it starts the next walk from the newest window, so requests made
closer together than a walk lasts never keep it from its oldest windows.

With `summaries` on and the credential's scopes for them, each user's window also lists
the user's meeting summaries (`recording.user_summaries`): a summary of a listed meeting
is read when its revision is not the stored summary's, and one of a meeting the
recordings listing does not name lists that meeting as an instance with no cloud
transcript, read from its meeting transcript, when the source reads meeting transcripts.
A summaries listing the store refuses leaves the turn incomplete and keeps the user's
recordings.

While the source follows the store, a full listing also lists each user's trash for the
window, and once the user's window is written records for removal the stored copies of
each trashed meeting no listing of the turn names live (`record_store_deleted`), each
meeting once a turn; a window the turn does not finish records none of its trash, which
the next turn lists again. A trashed meeting only its summary still lists is not written
first. A meeting in both listings moved between the two requests, so it is kept and the
next full listing settles it. A listing speaks for a copy when it shows a transcript file,
or the audio or video a transcriber's copy was read from (`_speaks_for`). A trashed
recording with neither says nothing of the meeting transcript a copy may have been read
from, and a trash listing the store refuses says nothing at all: neither records anything,
since absence is never evidence. At the turn's end, the follow candidates of each meeting
it listed live speaking for its copy, transcript and summary, are cancelled
(`_cancel_shown`): the store shows the meeting, as after a person restores it from the
trash. Following turned off during the turn stops the trash requests at the next save of
the position, or at once when the turn has a trashed meeting to record.

The position is the last user whose window was listed to its end with every meeting
written (`WindowCursor`, a user named by `user_key`). It moves in memory at each user, is
saved at most every CHECKPOINT_EVERY_S and at each window boundary, and the turn's end
records it: a rate limit, the pass bound or a failure resumes at the next user, and a crash
lists again at most the time between two saves, whose meetings are found unchanged. A user
the store answers 404 for (`UserGone`) is counted once a full listing, in `users_gone` by key,
not asked again until the next full listing starts, and nothing of theirs is written or
retired: a meeting no longer listed is never retired.

A source whose audience is each meeting's attendees runs in the namespace's mirror: its
listed meetings are stored at their address with the source's suffix
(`sources.stored_uri`), each written with its host's email beside its participants
(`kinds.recording.access`), and its position is saved in its own state there.

Logs name the source by id, a user by `user_key`, a window by its index, and counts: never a
topic, an email, a user as configured, a page token or a transcript.
"""

from __future__ import annotations

import bisect
import functools
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from itertools import batched
from typing import Any

from server.clients import recording, upstream_draw
from server.core.ch import own_write_reads, query_tag
from server.knowledge.app import (
    document_removals,
    recording_summaries,
    source_sync_mirror,
    store_check,
    sync_health,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_sync_recording import (
    Session,
    ZoomDiscussionSource,
    fetch_and_write,
    listing_item,
    listing_meta,
    media_files,
    record_store_deleted,
    summary_step,
)
from server.knowledge.domain import media, recording_scope
from server.knowledge.domain.recording_copies import (
    MEETING_REVISION,
    summary_address,
    summary_revision,
)
from server.knowledge.domain.recording_scope import (
    CHECKPOINT_EVERY_S,
    INCREMENTAL_BATCH,
    MAX_WINDOW_PAGES,
    PAGE_RESTARTS,
    TOO_MANY_USERS_TEXT,
    USERS_SCOPE_TEXT,
    RecordingScope,
    WindowCursor,
    incremental_window,
    plan_windows,
    walk_order,
    window_days,
)
from server.knowledge.domain.sources import (
    KnowledgeSource,
    full_request_waits,
    home,
    recording_mirrored,
    source_key,
    stored_uri,
)
from server.knowledge.domain.store_check import follow_change_id
from server.knowledge.domain.transcripts import parse_time
from server.knowledge.store import sources as source_store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger("loom.knowledge.source_sync")

DISCOVERY_TAG = "knowledge.recording.discovery"
# The listing item key of a meeting a summaries listing named and the recordings listing
# did not.
SUMMARY_ONLY = "summary_only"
RATE_LIMITED_TEXT = (
    "The meeting store asked Loom to slow down; this source and every source on the same "
    "store account and app pause until {until}, then go on from the last listed user."
)
PAGE_TOKEN_TEXT = (
    f"The meeting store refused a page token {PAGE_RESTARTS + 1} times while one user's "
    "month was listed; the next turn lists that month again from its first page."
)
USERS_PAGE_TOKEN_TEXT = (
    f"The meeting store refused a page token {PAGE_RESTARTS + 1} times while the account's "
    "users were listed; the next turn lists them again from their first page."
)

# Seams a test moves time through.
_monotonic = time.monotonic


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.replace(microsecond=0).isoformat()


# One user's listed meetings in a window, as listing items, by the user's key.
_Listed = tuple[str, list[dict[str, Any]]]


class _Walk:
    """One turn's walk: its windows, users and position, and what it records of them."""

    def __init__(
        self,
        src: KnowledgeSource,
        rs: RecordingScope,
        detail: dict[str, Any],
        result: sync.TurnResult,
        now: datetime,
        source: ZoomDiscussionSource,
        users: Sequence[str],
        hosts: dict[str, str],
    ) -> None:
        self.src, self.result, self.now = src, result, now
        self.source = source
        self.token = source.session.token
        # Each user's summaries are listed, and a meeting they alone name is listed when it
        # can be read from its meeting transcript.
        self.summaries = source.summaries
        self.summary_meetings = source.meeting_transcripts
        # Each user's email, the host of the meetings listed for them, as far as known: an
        # account user's from the users listing, a configured email as is. Read only for a
        # participants audience, whose access lists name the host.
        self.hosts = hosts
        self.attendees = rs.audience == "participants"
        cursor = recording_scope.decoded(detail.get("window_cursor"))
        # A full sync request no walk has taken: an incremental listing gives way to a walk
        # that serves it, and a running walk hands over to one when it ends.
        self.asked = full_request_waits(detail, cursor)
        gone = detail.get("users_gone")
        self.gone = {k for k in gone if isinstance(k, str)} if isinstance(gone, list) else set()
        # The meetings handed to the pass this turn, each once, and whether a recordings
        # listing named them: a meeting a summaries listing alone named is handed again
        # when a recordings listing names it later in the turn.
        self.seen: dict[str, bool] = {}
        # The addresses of the meetings a listing that read the trash too named live,
        # speaking for their copies (`_speaks_for`), whose follow candidates the turn's end
        # cancels.
        self.shown: set[str] = set()
        # The addresses of each user's trashed meetings, by the user's key, until their
        # window is written, and those handed to be recorded this turn: a window cut short
        # records none, and a meeting two users list (one person named twice) is handed once.
        self.trashed: dict[str, set[str]] = {}
        self.trash_handed: set[str] = set()
        self.digest = recording_scope.config_sha256(rs)
        changed = detail.get("config_sha256") != self.digest
        window: tuple[date, date] | None = None
        if cursor is not None and cursor.phase == "incremental":
            if not (cursor.window or cursor.user_key):
                # An incremental listing that has listed no user yet starts with this turn.
                cursor = replace(cursor, started_at=now)
            # It ends on the day it started, so a user it lists in a later turn is listed
            # to the day the next one reaches back from.
            window = incremental_window(cursor.listed_to or cursor.started_at, cursor.started_at)
        if (
            cursor is None
            or changed
            or (
                cursor.phase == "incremental"
                and (window is None or self.asked or sync.full_due(detail))
            )
        ):
            # A changed config lists as a first listing does, so the people it adds read
            # as a backfill; every full listing asks once more the users the store did not
            # know. Beginning now, it serves every request made so far.
            kept = None if cursor is None or changed else cursor.listed_to
            cursor, window = WindowCursor("full", now, 0, "", kept), None
            self.gone = set()
            self.asked = False
        self.cursor = cursor
        self.windows = [window] if window else plan_windows(cursor.started_at, rs.backfill_days)
        self.order = walk_order(src.source_id, users, rs.exclude_users)
        self.keys = [k for k, _ in self.order]
        # A full listing may take many turns. Only a turn that walks it from its start sees
        # every meeting it lists, so only that turn is a full one to the pass, which drops
        # its held and kept-out records of the meetings a full turn did not see.
        self.full = cursor.phase == "full"
        result.full = self.full and not (cursor.window or cursor.user_key)
        result.kind_state |= {
            "config_sha256": self.digest,
            "days_total": sum(map(window_days, self.windows)),
            "users_total": len(self.order),
            "page_token_expired": result.kind_state.get("page_token_expired", 0),
            "window_advanced_at": str(detail.get("window_advanced_at") or "") or _iso(now),
            "users_gone": sorted(self.gone),
            "users_not_found": len(self.gone),
        }
        self.advance(window=True)

    @property
    def trash(self) -> bool:
        """Whether the walk lists each user's trash too: a full listing of a source that
        follows the store, until a re-read finds following turned off."""
        return self.full and self.source.follows_store

    def advance(self, *, window: bool = False) -> None:
        """The position as the state records it, and the users walked of its window; with
        `window`, the window changed, and with it the days listed."""
        key = self.cursor.user_key
        state = self.result.kind_state
        state["window_cursor"] = self.cursor.encoded()
        state["users_walked"] = bisect.bisect_right(self.keys, key) if key else 0
        if window:
            state["days_listed"] = sum(map(window_days, self.windows[: self.cursor.window]))

    def user_done(self, key: str) -> None:
        """The user's window is written: the position moves past them, and their trashed
        meetings are handed to be recorded (`record_store_deleted`)."""
        self.cursor = replace(self.cursor, user_key=key)
        self.result.kind_state["window_advanced_at"] = _iso(_now())
        self.advance()
        if trashed := self.trashed.pop(key, None):
            self.source.deleted_to_record |= trashed - self.trash_handed
            self.trash_handed |= trashed

    def user_gone(self, key: str) -> None:
        """A user the store no longer knows, counted once a full listing."""
        self.gone.add(key)
        self.result.kind_state |= {
            "users_gone": sorted(self.gone),
            "users_not_found": len(self.gone),
        }

    def window_done(self, w: int) -> None:
        self.cursor = replace(self.cursor, window=w + 1, user_key="")
        self.advance(window=True)

    def walked(self) -> None:
        """The whole listing is walked. A full one records when it ended, from which the
        next full listing is due, and when it began, so a full request made before then is
        served. It hands over to incremental listings from its start, or, when a full sync
        was asked for after it began, to the next full walk, which begins at this turn's
        start, after that request. An incremental one's start is where the next one reaches
        back from: the next listing's days, as of now, are the ones the state counts."""
        start = self.cursor.started_at
        if self.cursor.phase == "full":
            # The walk's own record: its last turn may end short of complete (a meeting
            # that failed, a cut listing) or not be a full one to the pass, and such a turn
            # records no full listing. A walk of many turns may take longer than the full
            # interval, so the next is due from its end, never from its start.
            self.result.kind_state |= {
                "full_listed_at": _iso(_now()),
                "full_walked_from": start.isoformat(),
            }
            oldest = self.windows[-1][0]
            self.result.waits = {
                k: v for k, v in self.result.waits.items() if not _older(v, oldest)
            }
            if self.asked:
                # As many days from a newer start, so `days_total` stays; the users the store
                # did not know are asked once more.
                self.cursor = WindowCursor("full", self.now, 0, "", start)
                self.result.kind_state |= {"users_gone": [], "users_not_found": 0}
                self.advance(window=True)
                return
            self.cursor = WindowCursor("incremental", self.now, 0, "", start)
        else:
            self.cursor = replace(self.cursor, listed_to=start, window=0, user_key="")
        upcoming = incremental_window(start, self.now)
        self.result.kind_state["days_total"] = window_days(upcoming) if upcoming else 0
        self.advance(window=True)

    async def host(self, user: str) -> str:
        """The email of the user whose meetings are listed, for a participants audience's
        access lists: a configured user id is looked up once a turn, '' when the store
        does not know it. '' for a namespace audience, which looks nothing up."""
        if not self.attendees:
            return ""
        if user not in self.hosts:
            found = await recording.get_user(self.token, user)
            self.hosts[user] = found.email if found is not None else ""
        return self.hosts[user]

    async def checkpoint(self) -> None:
        """Save the position now, every other key of the state kept: insurance against a
        crash, which the turn's end records again. A mirrored source's is in its own state
        under its mirror. A walk that lists the trash reads following again, so a switch
        turned off stops its trash requests."""
        keys = (
            "window_cursor",
            "days_listed",
            "users_walked",
            "window_advanced_at",
            "users_gone",
            "users_not_found",
            "config_sha256",
            "days_total",
            "users_total",
        )
        changes = {k: self.result.kind_state[k] for k in keys}
        if recording_mirrored(self.src):
            await source_sync_mirror.save_own_detail(self.src, changes)
        elif not await source_ops.save_sync_detail(self.src, changes):
            raise sync.SourceGone(source_key(self.src.org, self.src.namespace, self.src.name))
        if self.trash:
            self.source.follows_store = await store_check.follows(self.src)


def _older(wait: object, oldest: date) -> bool:
    """Whether a file wait's revision, a meeting's start, falls before the listing's oldest
    day: no listing names that meeting again."""
    # A meeting transcript's revision is the start with a suffix.
    at = parse_time(str(wait[0]).partition("#")[0]) if isinstance(wait, list) and wait else None
    return at is not None and at.date() < oldest


async def turn(
    src: KnowledgeSource,
    detail: dict[str, Any],
    run: sync.Pass,
    rs: RecordingScope,
    result: sync.TurnResult,
    source: ZoomDiscussionSource,
) -> None:
    """Walk the scope's users from the stored position, writing each listed meeting not
    stored yet through `source`, on an open session; then cancel the follow candidates of
    the meetings it showed live (`_cancel_shown`)."""
    with query_tag(DISCOVERY_TAG):
        read = await _read_users(rs, result, source.session)
        if read is None:
            # Nothing listed, written or retired: the position stays, and with it the
            # meetings judged in the walk's listing.
            source.judge_in(detail, detail.get(recording_summaries.JUDGED_IN_KEY))
            return
        walk = _Walk(src, rs, detail, result, _now(), source, *read)
        await _turn(src, detail, run, walk)
        await _cancel_shown(walk)


async def _turn(src: KnowledgeSource, detail: dict[str, Any], run: sync.Pass, walk: _Walk) -> None:
    source, result = walk.source, walk.result
    # A full walk is one listing over all its turns, named by its start.
    source.judge_in(detail, walk.cursor.started_at.isoformat() if walk.full else None)
    sync.start_waits(result, detail)
    stored = await sync.stored_copies_with_room(src, result) if walk.full else {}
    # A full listing writes each user's window once it is listed, against the copies it
    # read at its start. An incremental one, a few days long, lists a batch of users first,
    # then reads the copies at the addresses listed, once a batch.
    size = 1 if walk.full else INCREMENTAL_BATCH
    saved = _monotonic()
    for w in range(walk.cursor.window, len(walk.windows)):
        left = walk.order[bisect.bisect_right(walk.keys, walk.cursor.user_key) :]
        for batch in batched(left, size):
            listed = await _list(src, walk, run, batch, w, stored)
            if not walk.full and (uris := _addresses(listed)):
                stored = await sync.stored_copies_with_room(src, result, listed=uris)
            for key, entries in listed:
                if not await _write(src, walk, run, source, entries, stored):
                    return  # this user's window is not done
                walk.user_done(key)
                await record_store_deleted(src, source)
                if _monotonic() - saved >= CHECKPOINT_EVERY_S:
                    await walk.checkpoint()
                    saved = _monotonic()
            if len(listed) < len(batch):
                return  # the listing ended the turn
        walk.window_done(w)
        await walk.checkpoint()
        saved = _monotonic()
    walk.walked()


def _addresses(listed: Sequence[_Listed]) -> list[str]:
    """The addresses whose stored copies an incremental listing reads: each listed
    meeting's, and its summary's when the listing names one."""
    uris: list[str] = []
    for _, entries in listed:
        for f in entries:
            uris.append(f["uri"])
            if "summary_revision" in f and (summary := summary_address(f["uri"])):
                uris.append(summary)
    return uris


async def _list(
    src: KnowledgeSource,
    walk: _Walk,
    run: sync.Pass,
    batch: Sequence[tuple[str, str]],
    w: int,
    stored: Mapping[str, Mapping[str, str]],
) -> list[_Listed]:
    """Each user of `batch` with their meetings in window `w`, in order, up to the user
    whose listing ended the turn (its failure recorded) or the pass bound; `stored`: the
    copies a full walk read at its start, which its trash listing judges."""
    listed: list[_Listed] = []
    for key, user in batch:
        pass_context.check_stop()
        if bound := run.cut_by():
            walk.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            break
        entries = await _listed(src, walk, key, user, w, stored)
        if entries is None:
            break
        listed.append((key, entries))
    return listed


async def _write(
    src: KnowledgeSource,
    walk: _Walk,
    run: sync.Pass,
    source: ZoomDiscussionSource,
    entries: list[dict[str, Any]],
    stored: dict[str, dict[str, str]],
) -> bool:
    """Hand one user's listed meetings to the pass, each once a turn, and count them; False
    when the turn must stop. A meeting a summaries listing alone named is handed again
    when a recordings listing names it later in the turn, and never replaces the copy
    stored at its address."""
    result = walk.result
    for f in entries:
        summary_only = SUMMARY_ONLY in f
        recorded = walk.seen.get(f["id"])
        if recorded or (recorded is not None and summary_only):
            continue  # listed under another user too
        walk.seen[f["id"]] = not summary_only
        meta = listing_meta(f)
        prior = stored.get(f["id"])
        if recorded is None:
            result.documents_seen += 1
            # The start, which a meeting transcript's revision carries with a suffix.
            result.newest = max(result.newest, sync.capped(f["start"], walk.now))
        else:  # handed again after a summaries listing's entry: its copy as that left it
            prior = await _copy_now(src, f["uri"])
        if summary_only and prior is not None and prior["source_uri"] == f["uri"]:
            # A summaries listing says nothing of the meeting's recordings: the stored
            # copy, a cloud transcript among them, stands.
            f["modifiedTime"] = prior["source_revision"]
        elif (
            not walk.full
            and prior is not None
            and not _with_transcript_file(f)
            and prior["source_revision"] == media.machine_revision(f["start"])
        ):
            # A transcriber's copy of a meeting still listed with no transcript file is
            # read again on a full walk alone, which finds a meeting transcript the store
            # made since: an incremental walk neither describes it nor charges the pass bound.
            f["modifiedTime"] = prior["source_revision"]
        write = functools.partial(fetch_and_write, src, source, f, meta, run, result, prior=prior)
        source.listed[f["id"]] = f  # what `describe` reads, held only while it is handled
        try:
            handled = await sync.sync_item(src, f, f["uri"], prior, run, result, write, meta=meta)
        finally:
            del source.listed[f["id"]]
        if not handled:
            return False
        # A meeting handed again judges its summary again only after its transcript's write.
        if (recorded is None or f["id"] in source.written_maps) and not await summary_step(
            src, source, f, meta, stored, run, result
        ):
            return False
    return True


async def _copy_now(src: KnowledgeSource, uri: str) -> dict[str, str] | None:
    """The source's copy at `uri` with this turn's writes in view; None for none."""
    namespace, tag = home(src)
    with own_write_reads():
        found = await source_store.revisions_at(src.org, namespace, tag, [uri])
    return found[0] if found else None


async def _listed(
    src: KnowledgeSource,
    walk: _Walk,
    key: str,
    user: str,
    w: int,
    stored: Mapping[str, Mapping[str, str]],
) -> list[dict[str, Any]] | None:
    """The meetings of one user's window, as listing items; None when the turn ends on the
    listing (its failure recorded)."""
    result = walk.result
    if key in walk.gone:
        return []  # the store did not know the user earlier in this full listing
    try:
        listing = await _walk_window(recording.user_recordings, user, walk.windows[w], walk)
    except recording.UserGone:
        log.info("recording discovery %s: user %s is not known to the store", src.source_id, key)
        walk.user_gone(key)
        return []
    except (recording.VendorError, recording.PageTokenExpired) as e:
        _ended(result, e, PAGE_TOKEN_TEXT)
        return None
    if listing.cut:
        result.mark(sync.TurnMark.INCOMPLETE_RESULT)
    entries = []
    for entry in listing.meetings:
        if (f := listing_entry(entry, user_key=key)) is None:
            result.unconverted_for("no_address")
        else:
            entries.append(f)
    if walk.summaries:
        summaries = await _summaries_listed(src, walk, key, user, w)
        if summaries is None:
            return None
        entries += _with_summaries(entries, summaries, key, add=walk.summary_meetings)
    if walk.trash and not await _trash_listed(src, walk, key, user, w, entries, stored):
        return None
    try:
        host = await walk.host(user) if entries else ""
    except recording.VendorError as e:
        _failed(result, e)
        return None
    entries = [_placed(src, f, host) for f in entries]
    log.debug(
        "recording discovery %s: window %d user %s listed %d meetings",
        src.source_id,
        w,
        key,
        len(entries),
    )
    return entries


def _rate_limited(result: sync.TurnResult) -> None:
    """The turn fails on the store's rate limit, naming when its account's sources go on."""
    scope = upstream_draw.current()
    until = sync_health.paused_text(scope.paused_until if scope is not None else None)
    result.fail("rate_limited", RATE_LIMITED_TEXT.format(until=until or "the store allows more"))


async def _summaries_listed(
    src: KnowledgeSource, walk: _Walk, key: str, user: str, w: int
) -> list[recording.ListedSummary] | None:
    """One user's meeting summaries of a window; None when the store's rate limit ends the
    turn. Any other refusal leaves the turn incomplete and lists none, so the user's
    recordings are still written."""
    try:
        listing = await _walk_window(recording.user_summaries, user, walk.windows[w], walk)
    except recording.RateLimited:
        _rate_limited(walk.result)
        return None
    except (recording.PageTokenExpired, recording.UserGone, recording.VendorError) as e:
        log.info(
            "recording discovery %s: the summaries of user %s were not listed: %s",
            src.source_id,
            key,
            type(e).__name__,
        )
        walk.result.mark(sync.TurnMark.INCOMPLETE_RESULT)
        return []
    if listing.cut:
        walk.result.mark(sync.TurnMark.INCOMPLETE_RESULT)
    return listing.summaries


async def _trash_listed(
    src: KnowledgeSource,
    walk: _Walk,
    key: str,
    user: str,
    w: int,
    entries: list[dict[str, Any]],
    stored: Mapping[str, Mapping[str, str]],
) -> bool:
    """One user's trash of a window: each trashed meeting whose listing speaks for its
    copy in `stored` (`_speaks_for`) that no recordings listing of the turn names,
    `entries` among them, kept in `walk.trashed` until the user's window is written and
    taken out of `entries`, so a meeting only its summary still lists is not written
    first; the meetings `entries` lists live speaking for theirs added to `walk.shown`.
    False when the store's rate limit ends the turn. Any other refusal keeps none."""
    try:
        listing = await _walk_window(
            functools.partial(recording.user_recordings, trash=True),
            user,
            walk.windows[w],
            walk,
        )
    except recording.RateLimited:
        _rate_limited(walk.result)
        return False
    except (recording.PageTokenExpired, recording.UserGone, recording.VendorError) as e:
        log.info(
            "recording discovery %s: the trash of user %s was not listed: %s",
            src.source_id,
            key,
            type(e).__name__,
        )
        return True
    live = [f for f in entries if SUMMARY_ONLY not in f]
    listed = {f["id"] for f in live}
    trashed: dict[str, str] = {}
    for entry in listing.meetings:
        f = listing_entry(entry, user_key=key)
        if (
            f is not None
            and _speaks_for(f, stored)
            and f["id"] not in listed
            and walk.seen.get(f["id"]) is not True
        ):
            trashed[f["id"]] = stored_uri(src, f["uri"])
    if trashed:
        entries[:] = [f for f in entries if f["id"] not in trashed]
        walk.trashed[key] = set(trashed.values())
    walk.shown.update(stored_uri(src, f["uri"]) for f in live if _speaks_for(f, stored))
    return True


def _with_transcript_file(f: dict[str, Any]) -> bool:
    """Whether a listed meeting has a transcript file."""
    return not f["modifiedTime"].endswith(MEETING_REVISION)


def _speaks_for(f: dict[str, Any], stored: Mapping[str, Mapping[str, str]]) -> bool:
    """Whether a listing, live or of the trash, of meeting `f` speaks for its copy in
    `stored`: it shows a transcript file, or the audio or video a transcriber's copy was
    read from (`stt:` revision), which the store check asks about too. A listing of one
    with neither says nothing of the meeting transcript a copy may have been read from,
    which the store may keep or delete apart from the recording."""
    if _with_transcript_file(f):
        return True
    prior = stored.get(f["id"])
    return (
        prior is not None
        and media.is_machine(prior["source_revision"])
        and bool(media_files(f.get("recording")))
    )


async def _cancel_shown(walk: _Walk) -> None:
    """The follow candidates of the meetings the turn listed live speaking for their copies
    (`walk.shown`), transcript and summary, cancelled while the source follows the store:
    the store shows them again (a person restored a trashed meeting), so what a trash
    listing or a store check recorded of them is stale, however long the share guard held
    it (`document_removals.cancel_candidates_at`, a read of the follow change's open
    candidates, usually none)."""
    if not walk.shown or not walk.source.follows_store:
        return
    summaries = (a for u in walk.shown if (a := summary_address(u)) is not None)
    await document_removals.cancel_candidates_at(
        walk.src.org,
        walk.src.namespace,
        {*walk.shown, *summaries},
        cause="store_deleted",
        change_id=follow_change_id(walk.src.source_id),
    )


def _ended(
    result: sync.TurnResult, e: recording.VendorError | recording.PageTokenExpired, expired: str
) -> None:
    """Record the listing failure that ends the turn: a page token the store refused past
    the restarts (`expired` says which listing), else as `_failed`."""
    if isinstance(e, recording.PageTokenExpired):
        result.fail("page_token_expired", expired)
    else:
        _failed(result, e)


def _failed(result: sync.TurnResult, e: recording.VendorError) -> None:
    """Record the store answer that ends the turn: its rate limit, a refused credential or
    any other answer."""
    if isinstance(e, recording.RateLimited):
        _rate_limited(result)
    elif isinstance(e, recording.CredentialRefused):
        result.fail("credential_invalid", sync.client_error(e))
    else:
        result.fail("failed", sync.client_error(e))


async def _read_users(
    rs: RecordingScope, result: sync.TurnResult, session: Session
) -> tuple[tuple[str, ...], dict[str, str]] | None:
    """The users a walk reads and the email of each it knows: a users scope's as named,
    an account's from its users listing (`_account_users`); None when the turn ends on
    that listing."""
    if rs.scope == "users":
        return rs.users, {u: u for u in rs.users if "@" in u}
    hosts = await _account_users(rs, result, session)
    return None if hosts is None else (tuple(hosts), hosts)


async def _account_users(
    rs: RecordingScope, result: sync.TurnResult, session: Session
) -> dict[str, str] | None:
    """The account's active users a walk reads, each store user id with its email, the
    excluded ones (by id or email) left out; None when the turn ends on the listing (its
    failure recorded), on a credential that cannot list the users, or on an account with
    more active users than `knowledge_recording_account_max_users`, before any meeting is
    listed."""
    if scope := recording.lacking(session.scopes, recording.USER_LIST_SCOPES):
        # Named before the listing, whose 403 would name no scope; the copies lapse as
        # for a refused credential until an admin adds it.
        result.fail("credential_invalid", USERS_SCOPE_TEXT.format(scope=scope))
        return None
    bound = int(settings.knowledge_recording_account_max_users)
    try:
        found = await _list_users(session.token, bound + 1, result)
    except (recording.VendorError, recording.PageTokenExpired) as e:
        _ended(result, e, USERS_PAGE_TOKEN_TEXT)
        return None
    count = found.total if found.total is not None else len(found.users)
    if count > bound:
        result.fail("too_many_users", TOO_MANY_USERS_TEXT.format(bound=bound))
        result.unconverted_for("too_many_users")
        return None
    if not found.complete:
        result.mark(sync.TurnMark.INCOMPLETE_RESULT)
    ex = rs.exclude_users
    return {u.id: u.email for u in found.users if u.id and not {u.id, u.email} & ex}


async def _list_users(token: str, max_users: int, result: sync.TurnResult) -> recording.UserListing:
    """The account's users, the chain listed again from its first page up to
    PAGE_RESTARTS times when the store refuses a page token; PageTokenExpired past that."""
    for _ in range(PAGE_RESTARTS):
        try:
            return await recording.list_users(token, max_users=max_users)
        except recording.PageTokenExpired:
            result.kind_state["page_token_expired"] = (
                result.kind_state.get("page_token_expired", 0) + 1
            )
    return await recording.list_users(token, max_users=max_users)  # one more refusal ends it


async def _walk_window[L](
    read: Callable[..., Awaitable[L]], user: str, window: tuple[date, date], walk: _Walk
) -> L:
    """One user's listing of a window by `read` (their recordings or meeting summaries),
    its chain walked again from its first page up to PAGE_RESTARTS times when the store
    refuses a page token; PageTokenExpired past that."""
    listing = functools.partial(
        read, walk.token, user, start=window[0], end=window[1], max_pages=MAX_WINDOW_PAGES
    )
    for _ in range(PAGE_RESTARTS):
        try:
            return await listing()
        except recording.PageTokenExpired:
            walk.result.kind_state["page_token_expired"] += 1
    return await listing()  # one more refusal ends the turn


def _with_summaries(
    entries: list[dict[str, Any]],
    summaries: Sequence[recording.ListedSummary],
    key: str,
    *,
    add: bool,
) -> list[dict[str, Any]]:
    """Mark each listed meeting whose summary a summaries listing names with the summary's
    revision (`summary_revision`; '' when the store gave no change time, which names no
    change of a stored summary), and, with `add`, answer the meetings it names that the
    recordings listing does not, as entries with no cloud transcript file marked
    SUMMARY_ONLY."""
    listed = {f["id"]: f for f in entries}
    added: list[dict[str, Any]] = []
    for summary in summaries:
        f = listed.get(summary.meeting_uuid)
        if f is None:
            if not add:
                continue
            f = listing_item(
                summary.meeting_uuid,
                summary.meeting_id,
                summary.start,
                described={"topic": summary.topic, "share_url": "", "recording_files": []},
                host_key=key,
            )
            f[SUMMARY_ONLY] = True
            listed[f["id"]] = f
            added.append(f)
        at = summary.modified_at
        f["summary_revision"] = summary_revision(at) if at is not None else ""
    return added


def _placed(src: KnowledgeSource, f: dict[str, Any], host_email: str) -> dict[str, Any]:
    """A listed meeting as the walk hands it on: at its stored address (with the source's
    suffix for a mirrored source, `sources.stored_uri`), and with `host_email`, the email
    of the user it was listed for, when known. The email is held only while the turn
    handles the meeting, for the access list of a participants audience."""
    placed = f | {"uri": stored_uri(src, f["uri"])}
    return placed | {"host_email": host_email} if host_email else placed


def listing_entry(entry: dict[str, Any], *, user_key: str) -> dict[str, Any] | None:
    """A listed meeting instance as a listing item, at the address an ids listing gives it,
    so a source moved from ids to a scope keeps every document; None without a valid
    instance uuid."""
    uuid = str(entry.get("uuid") or "")
    if not recording.valid_uuid(uuid):
        return None
    files = [f for f in entry.get("recording_files") or [] if isinstance(f, dict)]
    return listing_item(
        uuid,
        str(entry.get("id") or ""),
        str(entry.get("start_time") or ""),
        described={
            "topic": entry.get("topic"),
            "share_url": entry.get("share_url"),
            "recording_files": files,
        },
        host_key=user_key,
    )


__all__ = [
    "DISCOVERY_TAG",
    "PAGE_TOKEN_TEXT",
    "RATE_LIMITED_TEXT",
    "USERS_PAGE_TOKEN_TEXT",
    "listing_entry",
    "turn",
]
