"""The turn store: one row per chat event, taken through two leased passes.

The admission pass (`pick_stored`) leases a `stored` turn with no order rule and leaves it
`admitted`. The answering pass (`pick`) leases an `admitted` turn only once every earlier
open turn of the same requester in the same thread has ended, and settles it. A row holds
platform ids, enums, counts and times, never message, question or answer text. Beside the
turns the store keeps a person's delegation grant and PKCE verifier, when each private
line last went to them, and in `chat_app_meta` what the replicas share: the owner alerts
sent, the periodic jobs' leases, the audience groups' counts and the public conversations
`audience.map` lists, by key. A meta key holds conversation ids, group names, counts,
times and reasons, never a person's name or email.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

State = Literal["stored", "admitted", "running", "posted", "failed", "dead"]
# A question within its person's limit; the first one past it in the window; a later one.
PersonVerdict = Literal["ok", "notice", "mark"]
EventKind = Literal["mention", "direct", "follow_up", "edit", "automation"]
Delivery = Literal["thread", "asker"]
# The platform signals a turn records in `marks.open` before or as it places them: the
# start mark on the question, the session status, the progress message, and the end mark
# still to place; and the end mark a replayed turn's earlier ending left on the question.
MarkKey = Literal["start", "status", "progress", "end", "replayed"]
# The states a turn ends in, whose open signals the settle sweep clears.
ENDED: tuple[State, ...] = ("posted", "failed", "dead")
# A label a vote records: the thumbs' and the feedback dialog's.
FeedbackValue = Literal["correct", "unsure", "wrong", "partly_correct"]

# The most posts `marks.posted` keeps for one turn.
POSTED_MAX = 32
# The reason `replay` gives a dead turn: its last attempt may have posted the answer.
REPLAYED = "replayed"
# The sweep keeps a prompt for the longest interval a line may repeat at, and a PKCE
# verifier for a day after a consent link last used it: a link lives an hour at most.
PROMPT_KEEP = timedelta(days=90)
VERIFIER_KEEP = timedelta(days=1)
# The period of a daily job's lease (`claim_daily`): an hour under a day, so each day's
# run starts no later than the last day's did.
DAILY_LEASE_S = 23 * 3600


def turn_id(platform: str, workspace: str, conversation: str, message_key: str) -> str:
    """One chat message's turn: the same post delivered as a mention and as a direct
    message, or redelivered, is one turn. The event kind is not part of it."""
    joined = "\x1f".join((platform, workspace, conversation, message_key))
    return hashlib.sha256(joined.encode()).hexdigest()


@dataclass(frozen=True)
class NewTurn:
    turn_id: str
    platform: str
    workspace: str
    conversation: str
    # The thread root's key in a thread, the message's own key at the top of a channel,
    # and '' at the top of a direct conversation: the scope turns are ordered in.
    thread_key: str
    message_key: str
    requester: str  # the platform user id
    event_kind: EventKind
    posted_at: datetime  # the platform's message time: the order turns run in


@dataclass(frozen=True)
class Turn(NewTurn):
    """One `chat_turns` row; a later store migration adds its column's field here."""

    state: State
    delivery: Delivery
    attempts: int
    next_attempt_at: datetime
    # When the turn's current wait for a slot began; None once it ended.
    queued_since: datetime | None
    lease_holder: str
    lease_until: datetime | None
    run_id: str
    request_id: str
    outcome: str
    reason: str
    marks: Mapping[str, Any]  # platform ids only
    dm_conversation: str
    dm_message_key: str
    created_at: datetime
    updated_at: datetime
    stop_requested_at: datetime | None  # when a Stop was first asked for, on any replica
    was: State | None = None  # the state a pick took it from


# The columns a row is read through; a column a newer build added is left out.
TURN_COLUMNS: tuple[str, ...] = tuple(f.name for f in fields(Turn) if f.name != "was")


@dataclass(frozen=True)
class StoreCounts:
    by_state: Mapping[State, int]


@dataclass(frozen=True)
class DueTurns:
    turns: int  # open turns whose next attempt is due: waiting for a pass
    oldest_s: float  # the oldest one's wait since its next_attempt_at


class StoreUnavailable(Exception):
    """The database cannot be reached: the caller retries and never acks."""


class LeaseLost(Exception):
    """The fence found another replica's live lease on the turn."""


def posted_item(conversation: str, key: str, kind: str, part: str, seq: str = "") -> dict[str, str]:
    """One entry of `marks.posted`: what a turn left in chat, and for a message of an
    answer posted as several its place in the set, `k/n`."""
    item = {"conversation": conversation, "key": key, "kind": kind, "part": part}
    return item | {"seq": seq} if seq else item


def posted_items(turn: Turn) -> list[Mapping[str, object]]:
    """The entries the turn's `marks.posted` holds (`posted_item`), skipping any that is
    no object."""
    posted = turn.marks.get("posted")
    return (
        [item for item in posted if isinstance(item, Mapping)] if isinstance(posted, list) else []
    )


class Store(Protocol):
    """The Postgres store (two or more replicas) and the embedded one (exactly one)."""

    async def open(self) -> None:
        """Connect and apply the backend's numbered migrations in order, once."""

    async def close(self) -> None: ...

    async def ping(self) -> None:
        """One trivial statement; `StoreUnavailable` when the database cannot answer."""

    async def take_owner(self) -> bool:
        """Whether this process may serve from the store. The embedded file has one
        owner, which holds an exclusive lock on it for the process's life; a shared
        store has none, and answers True."""

    async def put(self, new: NewTurn) -> bool:
        """Store a new turn; False when the turn exists."""

    async def pick_stored(self, holder: str, ttl_s: int) -> Turn | None:
        """Lease the oldest due `stored` turn for its admission pass: no order rule."""

    async def pick(self, holder: str, ttl_s: int) -> Turn | None:
        """Lease the oldest due `admitted` turn that no earlier open turn of its
        requester in its thread holds back, for its answering pass."""

    async def mark_admitted(self, turn_id: str, holder: str) -> bool:
        """End the admission pass: back to `admitted`, the pass not counted as an
        attempt, `queued_since` kept. False when the lease was lost."""

    async def earlier_open(self, turn: Turn) -> bool:
        """Whether an earlier turn of the requester in the thread is still open: the
        rule `pick` applies, for one turn."""

    async def add_posted(self, turn_id: str, item: Mapping[str, str]) -> None:
        """Record a post in `marks.posted`: one item per key, at most `POSTED_MAX`."""

    async def clear_posted(self, turn_id: str, keys: Collection[str]) -> None:
        """Forget the posts of `keys` in `marks.posted`: they were deleted. A post recorded
        since they were read stays recorded."""

    async def record_feedback_fallback(
        self, *, run_id: str, voter: str, platform: str, workspace: str, value: FeedbackValue
    ) -> None:
        """Keep a vote Loom could not record, as Loom does one per (run, voter): a later
        vote of the voter on the run replaces it. `voter` is the platform user id; no
        note is ever kept."""

    async def turn(self, turn_id: str) -> Turn | None: ...

    async def claim_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> bool:
        """Record the signal `key` in `marks.open` unless it is there; True when this call
        recorded it, so two callers never place two of one signal. Recording, replacing
        or dropping a signal leaves `updated_at` alone, so a dead turn keeps the time it
        died."""

    async def replace_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> None:
        """Record `value` for the signal `key` in place of the one recorded; nothing when
        none is, so a signal already cleared is never recorded again."""

    async def drop_mark(self, turn_id: str, key: MarkKey) -> None:
        """Forget the signal `key`: it is cleared, or nothing is left to clear."""

    async def request_stop(self, turn_id: str) -> State | None:
        """Record a Stop on an open turn, keeping the first time asked; the turn's state,
        or None when it ended or does not exist."""

    async def stops_for(self, holder: str) -> list[str]:
        """The running turns this holder leases whose Stop was asked for."""

    async def turn_by_dm(
        self, platform: str, workspace: str, dm_conversation: str, dm_message_key: str
    ) -> Turn | None:
        """The turn whose answer was delivered to the asker's direct conversation as the
        message `dm_message_key`: a reply under it there is a follow-up of that turn."""

    async def open_in_session(
        self, platform: str, workspace: str, conversation: str, thread: str, requester: str
    ) -> Turn | None:
        """The requester's oldest open turn whose open session status names `thread`."""

    async def other_session_owner(self, turn: Turn, thread: str) -> bool:
        """Whether another running turn's open session status names the same thread."""

    async def claim_unsettled(self, *, limit: int, max_attempts: int) -> list[str]:
        """The ids of ended turns with signals still open, at most `limit`, each counted
        as one more settle attempt; a turn is taken 5 seconds after it ended, then after a
        wait that starts at 10 seconds and doubles with each attempt up to 10 minutes,
        kept in `next_attempt_at`, and one at `max_attempts` is not taken."""

    async def abandon_unsettled(self, *, max_attempts: int) -> list[str]:
        """Forget the open signals of ended turns at `max_attempts`; their ids."""

    async def set_request_id(self, turn_id: str, request_id: str) -> str:
        """Give the turn `request_id` unless it has one; the id the turn holds."""

    async def set_delivery(
        self,
        turn_id: str,
        holder: str,
        delivery: Delivery,
        *,
        dm_conversation: str = "",
        dm_message_key: str = "",
    ) -> bool:
        """Record where the turn's answer goes, and once it went to the asker's direct
        conversation, where it landed; an empty `dm_*` keeps the one recorded. False
        unless `holder` runs the turn."""

    async def renew(self, turn_ids: Sequence[str], holder: str, ttl_s: int) -> set[str]:
        """Extend the leases this holder still has; the ids renewed."""

    async def fence(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        """Before a post: keep the lease, or take back a lapsed one; False when another
        replica holds a live lease."""

    async def take_waiting(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        """Lease a turn that waits, `stored` or `admitted`, to `holder`; False when it
        does not wait, as when a pick or an earlier call took it, so one caller alone
        takes it."""

    async def settle(
        self,
        turn_id: str,
        holder: str,
        *,
        state: Literal["posted", "failed"],
        outcome: str,
        reason: str,
        run_id: str,
        request_id: str,
        marks: Mapping[str, Any],
    ) -> bool:
        """End the turn; False when the lease was lost."""

    async def requeue(
        self,
        turn_id: str,
        holder: str,
        *,
        to: Literal["stored", "admitted"],
        counted: bool,
        delay_s: float,
        reason: str,
        max_attempts: int,
    ) -> State | None:
        """Release the lease into `to` after `delay_s`, or into `dead` when a counted
        attempt reached `max_attempts`; None when the lease was lost."""

    async def per_person(self, turn: Turn, *, questions: int, window_s: int) -> PersonVerdict:
        """Count the requester's turns created in the last `window_s` seconds and posted
        before this one, under a lock per requester, so two replicas never both see room
        for one more: under `questions`, "ok"; else "notice" when no turn of theirs in
        the window got it, recorded as the reason `limited_notice`, and "mark" otherwise,
        recorded as `per_person`."""

    async def requeue_kept(
        self, turn_id: str, holder: str, *, retry_after_s: float, queue_wait_s: int, reason: str
    ) -> bool:
        """Back to `admitted` after `retry_after_s`, the attempt not counted and
        `queued_since` kept; False when the lease was lost, or when the turn's wait for
        a slot would pass `queue_wait_s` before the retry."""

    async def expire_queued(self, holder: str, *, queue_wait_s: int, ttl_s: int) -> Turn | None:
        """Lease to `holder` the open turn that waited longest for a slot, once that
        wait passed `queue_wait_s`; None when no turn did. One turn per call, so a turn
        is leased only when it is next to be refused. A turn waiting behind an earlier
        open turn of its requester in its thread is not waiting for a slot and is never
        taken."""

    async def reap(self, max_attempts: int, limit: int = 500) -> list[tuple[str, State]]:
        """Return lapsed leases to `stored`, or `dead` at `max_attempts`."""

    async def replay(self, turn_id: str) -> bool:
        """A dead turn back to `stored` with no attempts and the reason `REPLAYED`, no
        Stop and no settle attempts; its `marks.open` drops an end mark still to place
        and records the `failed` mark its death left as `replayed`. False when none is
        dead."""

    async def dead(self, limit: int) -> list[Turn]:
        """Dead turns, newest first: by `updated_at`, the time each died, which the
        settle sweep's work on its signals leaves alone."""

    async def forget(
        self, platform: str, person: str, workspace: str | None
    ) -> tuple[int, int, int, int]:
        """Delete a person's turns, fallback feedback rows, delegation rows (grants and
        verifiers) and prompts, by their platform member id, in one transaction; the four
        counts."""

    async def claim_daily(self, name: str, holder: str) -> bool:
        """True for one holder per 23 hours: the replica that runs a daily job."""

    async def meta_claim(self, key: str) -> bool:
        """Write `key` unless it exists: True for exactly one of any claims made at once."""

    async def meta_delete(self, keys: Collection[str]) -> None:
        """Delete each of `keys`."""

    async def meta_release(
        self, prefix: str, keep: Collection[str] = (), *, older_than_s: float = 0
    ) -> None:
        """Delete every key starting with `prefix` but those in `keep`, of those last
        written at least `older_than_s` ago."""

    async def meta_lease(self, key: str, holder: str, period_s: int) -> bool:
        """True for one holder per `period_s`: the replica that runs a periodic job."""

    async def meta_renew(self, key: str, holder: str) -> bool:
        """Start the period of the lease `holder` holds again; False once another holder
        took it."""

    async def meta_lease_held(self, key: str, period_s: int) -> bool:
        """Whether a holder took or renewed the lease within `period_s`, so no other
        holder may take it yet."""

    async def meta_release_lease(self, key: str, holder: str) -> None:
        """End the lease `holder` holds, so any holder may take it; a lease another
        holder took is left alone."""

    async def meta_get(self, key: str) -> str | None:
        """The key's value; None when it is not stored."""

    async def meta_put(self, key: str, value: str) -> None:
        """Write the key's value, replacing any it held."""

    async def sweep(self, retention_days: int, batch: int = 1000) -> tuple[int, int, int, int]:
        """Delete turns and fallback feedback rows older than the retention, prompts older
        than `PROMPT_KEEP` and verifiers unwritten for `VERIFIER_KEEP`; the four counts."""

    async def grant_get(
        self, platform: str, workspace: str, requester: str, keys: Sequence[str]
    ) -> dict[str, str]:
        """The values stored under `keys` for the member, by key; a key with none is left
        out."""

    async def grant_put(
        self,
        platform: str,
        workspace: str,
        requester: str,
        values: Mapping[str, str],
        dropped: Collection[str],
        now: datetime,
    ) -> None:
        """Write `values` and delete `dropped` for the member in one transaction, each
        written key's `updated_at` set to `now`, an unchanged value's included."""

    async def claim_prompt(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        interval: timedelta,
        now: datetime,
    ) -> bool:
        """Record the line (`kind`, `target`) as sent to the member at `now`, unless one was
        within `interval`. True for exactly one of any claims made at once, so a line goes
        once per interval however many replicas send it."""

    async def release_prompt(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        sent_at: datetime,
    ) -> None:
        """Delete the claim of the line made at `sent_at`, so the line may go again: one
        whose post failed for now. A claim made at another time stands."""

    async def prompt_live(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        interval: timedelta,
        now: datetime,
    ) -> bool:
        """Whether a claim of the line made within `interval` before `now` stands."""

    async def counts(self) -> StoreCounts: ...

    async def due(self) -> DueTurns:
        """The open turns due for a pass, read over the open turns only."""

    async def slot_wait(self) -> float:
        """How long, in seconds, the open turn that has waited longest for a slot has
        waited, of the turns `expire_queued` would take: one held back by its requester's
        earlier open turn in its thread is not waiting for a slot. 0 when none waits."""
