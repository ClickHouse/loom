"""One sync turn of a `recording` source read by scope: the meetings of the store users it
names, found by dated listings, never by meeting id.

A full listing walks the windows of the last `backfill_days` (`recording_scope.plan_windows`),
newest first, and each window for every user in `user_key` order before the next one. A
user's window is listed whole, every page of its chain, before any of its meetings is
written, so a page token the store refuses (`PageTokenExpired`) walks the window again from
its first page and never writes a meeting twice; after PAGE_RESTARTS restarts the turn ends
`page_token_expired`. Once the walk completes, incremental listings read from SETTLE_S before
the last complete one to today, and a full listing starts again when one is asked for or
due, when the source was paused past a window, and when its config changed.

The position is the last user whose window was listed to its end with every meeting
written (`WindowCursor`, a user named by `user_key`). It moves in memory at each user, is
saved at most every CHECKPOINT_EVERY_S and at each window boundary, and the turn's end
records it: a rate limit, the pass bound or a failure resumes at the next user, and a crash
lists again at most the time between two saves, whose meetings are found unchanged. A user
the store answers 404 for (`UserGone`) is counted once a full listing, in `users_gone` by key,
not asked again until the next full listing starts, and nothing of theirs is written or
retired: a meeting no longer listed is never retired.

Logs name the source by id, a user by `user_key`, a window by its index, and counts: never a
topic, an email, a user as configured, a page token or a transcript.
"""

from __future__ import annotations

import functools
import logging
import time
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any

from server.clients import recording, upstream_draw
from server.core.ch import query_tag
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app import sync_health
from server.knowledge.app.source_sync_recording import fetch_and_write, listing_item, listing_meta
from server.knowledge.domain import recording_scope
from server.knowledge.domain.recording_scope import (
    CHECKPOINT_EVERY_S,
    MAX_WINDOW_PAGES,
    PAGE_RESTARTS,
    RecordingScope,
    WindowCursor,
    incremental_window,
    plan_windows,
    walk_order,
    window_days,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.transcripts import parse_time
from server.workers import pass_context

log = logging.getLogger("loom.knowledge.source_sync")

DISCOVERY_TAG = "knowledge.recording.discovery"
RATE_LIMITED_TEXT = (
    "The meeting store asked Loom to slow down; this source and every source on the same "
    "store account and app pause until {until}, then go on from the last listed user."
)
PAGE_TOKEN_TEXT = (
    f"The meeting store refused a page token {PAGE_RESTARTS + 1} times while one user's "
    "month was listed; the next turn lists that month again from its first page."
)

# Seams a test moves time through.
_monotonic = time.monotonic


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(at: datetime) -> str:
    return at.replace(microsecond=0).isoformat()


class _Walk:
    """One turn's walk: its windows, users and position, and what it records of them."""

    def __init__(
        self,
        src: KnowledgeSource,
        rs: RecordingScope,
        detail: dict[str, Any],
        result: sync.TurnResult,
        now: datetime,
        token: str,
    ) -> None:
        self.src, self.result, self.now, self.token = src, result, now, token
        cursor = recording_scope.decoded(detail.get("window_cursor"))
        gone = detail.get("users_gone")
        self.gone = {k for k in gone if isinstance(k, str)} if isinstance(gone, list) else set()
        self.digest = recording_scope.config_sha256(rs)
        changed = detail.get("config_sha256") != self.digest
        full_asked = bool(detail.get("full")) or sync.full_due(detail)
        if (
            cursor is None
            or changed
            or (cursor.phase == "incremental" and (full_asked or _incremental(cursor, now) is None))
        ):
            # A changed config lists as a first listing does, so the people it adds read
            # as a backfill; every full listing asks once more the users the store did not
            # know.
            kept = None if cursor is None or changed else cursor.listed_to
            cursor = WindowCursor("full", now, 0, "", kept)
            self.gone = set()
        self.cursor = cursor
        self.windows: list[tuple[date, date]] = (
            plan_windows(cursor.started_at, rs.backfill_days)
            if cursor.phase == "full"
            else [_incremental(cursor, now) or (now.date(), now.date())]
        )
        self.order = walk_order(src.source_id, rs.users, rs.exclude_users)
        result.full = cursor.phase == "full"
        result.kind_state |= {
            "config_sha256": self.digest,
            "days_total": sum(map(window_days, self.windows)),
            "users_total": len(self.order),
            "page_token_expired": 0,
            "window_advanced_at": str(detail.get("window_advanced_at") or "") or _iso(now),
        }
        self.advance()

    def advance(self) -> None:
        """The position as the state records it, and the progress figures it gives."""
        key = self.cursor.user_key
        self.result.kind_state |= {
            "window_cursor": self.cursor.encoded(),
            "days_listed": sum(map(window_days, self.windows[: self.cursor.window])),
            "users_walked": sum(k <= key for k, _ in self.order) if key else 0,
            "users_gone": sorted(self.gone),
            "users_not_found": len(self.gone),
        }

    def user_done(self, key: str) -> None:
        self.cursor = replace(self.cursor, user_key=key)
        self.result.kind_state["window_advanced_at"] = _iso(_now())
        self.advance()

    def window_done(self, w: int) -> None:
        self.cursor = replace(self.cursor, window=w + 1, user_key="")
        self.advance()

    def walked(self) -> None:
        """The whole listing is walked: a full one hands over to incremental listings from
        its start, an incremental one moves the start of the next to this turn's."""
        if self.cursor.phase == "full":
            self.cursor = WindowCursor("incremental", self.now, 0, "", self.cursor.started_at)
            oldest = self.windows[-1][0]
            self.result.waits = {
                k: v for k, v in self.result.waits.items() if not _older(v, oldest)
            }
        else:
            self.cursor = replace(self.cursor, listed_to=self.now, window=0, user_key="")
        self.advance()

    async def checkpoint(self) -> None:
        """Save the position now, every other key of the state kept: insurance against a
        crash, which the turn's end records again."""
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
        if not await source_ops.save_sync_detail(
            self.src, {k: self.result.kind_state[k] for k in keys}
        ):
            raise sync.SourceGone(sync._cursor_of(self.src))


def _incremental(cursor: WindowCursor, now: datetime) -> tuple[date, date] | None:
    return incremental_window(cursor.listed_to or cursor.started_at, now)


def _older(wait: object, oldest: date) -> bool:
    """Whether a file wait's revision, a meeting's start, falls before the listing's oldest
    day: no listing names that meeting again."""
    at = parse_time(str(wait[0])) if isinstance(wait, list) and wait else None
    return at is not None and at.date() < oldest


async def turn(
    src: KnowledgeSource,
    detail: dict[str, Any],
    run: sync.Pass,
    rs: RecordingScope,
    result: sync.TurnResult,
    source: Any,
) -> None:
    """Walk the scope's users from the stored position, writing each listed meeting not
    stored yet through `source` (a `ZoomDiscussionSource` on an open session)."""
    with query_tag(DISCOVERY_TAG):
        await _turn(src, detail, run, rs, result, source)


async def _turn(
    src: KnowledgeSource,
    detail: dict[str, Any],
    run: sync.Pass,
    rs: RecordingScope,
    result: sync.TurnResult,
    source: Any,
) -> None:
    walk = _Walk(src, rs, detail, result, _now(), source.session.token)
    sync.start_waits(result, detail)
    stored = await sync.stored_copies_with_room(src, result) if result.full else {}
    seen: set[str] = set()
    saved = _monotonic()
    for w in range(walk.cursor.window, len(walk.windows)):
        for key, user in walk.order:
            if key <= walk.cursor.user_key:
                continue  # listed in this window by an earlier turn
            pass_context.check_stop()
            if bound := run.cut_by():
                result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
                return
            entries = await _listed(src, walk, key, user, w)
            if entries is None:
                return
            if not result.full and entries:
                stored |= await sync.stored_copies_with_room(
                    src, result, listed=[f["uri"] for f in entries]
                )
            for f in entries:
                if f["id"] in seen:
                    continue  # listed under another user too
                seen.add(f["id"])
                source.listed[f["id"]] = f
                meta = listing_meta(f)
                prior = stored.get(f["id"])
                write = functools.partial(
                    fetch_and_write, src, source, f, meta, run, result, new=prior is None
                )
                if not await sync.sync_item(src, f, f["uri"], prior, run, result, write, meta=meta):
                    return  # this user's window is not done
            walk.user_done(key)
            if _monotonic() - saved >= CHECKPOINT_EVERY_S:
                await walk.checkpoint()
                saved = _monotonic()
        walk.window_done(w)
        await walk.checkpoint()
        saved = _monotonic()
    walk.walked()


async def _listed(
    src: KnowledgeSource, walk: _Walk, key: str, user: str, w: int
) -> list[dict[str, Any]] | None:
    """The meetings of one user's window, as listing items; None when the turn ends on the
    listing (its failure recorded)."""
    result = walk.result
    if key in walk.gone:
        return []  # the store did not know the user earlier in this full listing
    try:
        listing = await _walk_window(user, walk.windows[w], result, walk.token)
    except recording.RateLimited:
        scope = upstream_draw.current()
        until = sync_health.paused_text(scope.paused_until if scope is not None else None)
        result.fail(
            "rate_limited", RATE_LIMITED_TEXT.format(until=until or "the store allows more")
        )
        return None
    except recording.PageTokenExpired:
        result.fail("page_token_expired", PAGE_TOKEN_TEXT)
        return None
    except recording.UserGone:
        log.info("recording discovery %s: user %s is not known to the store", src.source_id, key)
        walk.gone.add(key)
        walk.advance()
        return []
    except recording.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
        return None
    except recording.VendorError as e:
        result.fail("failed", sync.client_error(e))
        return None
    if listing.cut:
        result.mark(sync.TurnMark.INCOMPLETE_RESULT)
    entries = []
    for entry in listing.meetings:
        if (f := listing_entry(entry, user_key=key)) is None:
            result.unconverted_for("no_address")
        else:
            entries.append(f)
    log.debug(
        "recording discovery %s: window %d user %s listed %d meetings",
        src.source_id,
        w,
        key,
        len(entries),
    )
    return entries


async def _walk_window(
    user: str, window: tuple[date, date], result: sync.TurnResult, token: str
) -> recording.Listing:
    """One user's window, its chain walked again from its first page up to PAGE_RESTARTS
    times when the store refuses a page token; PageTokenExpired past that."""
    for restart in range(PAGE_RESTARTS + 1):
        try:
            return await recording.user_recordings(
                token, user, start=window[0], end=window[1], max_pages=MAX_WINDOW_PAGES
            )
        except recording.PageTokenExpired:
            if restart == PAGE_RESTARTS:
                raise
            result.kind_state["page_token_expired"] += 1
    raise AssertionError("unreachable")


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


__all__ = ["DISCOVERY_TAG", "PAGE_TOKEN_TEXT", "RATE_LIMITED_TEXT", "listing_entry", "turn"]
