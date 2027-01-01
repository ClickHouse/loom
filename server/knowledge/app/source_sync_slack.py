"""One sync turn of a `slack` source: its threads and channel-days are written with turn
maps and permalinks and follow Slack's edits, deletions and channel changes
(docs/architecture/document-sources.md, "A Slack source").

The turn runs only under the sync gate `_sync_turn` opened (`source_gate`: the source's
retention, exclusion rules, legal holds and speaker suppression, each read or the turn
blocked). The token's scopes are checked first (`slack.auth_test`), with reactions:read
while an opt-out reaction is set; a token Slack keeps refusing as revoked ends each turn
`credential_revoked` after a day, and past the admin-set period its copies are removed
(`source_revocation`). Then its workspace is checked against the source's and the
exclusion list read. A follow item is resolved against the public channels the app is in
(`slack_follow`): a newly matched channel waits for its notice and nothing of it is read
until an admin confirms the notice was posted in it, then it is read from that
confirmation like a channel item; one the app left, or that turned private or was
deleted, stops after two turns without it, one a pattern no longer matches at once, its
copies retired (restorable). A propose item offers the workspace's public channels its
patterns match, listed at most hourly: nothing joins or reads one until an admin confirms
it and a person adds the app, after which it is read from the confirmation as a followed
channel is. Then each channel's status is checked: a stopped one
(private, shared with another organisation, deleted, or the app removed from it) is never
looked up again until it is read again, and a private, shared or deleted one has its
documents removed (`privacy_remove`, held ones deferred). Each readable channel then has
two legs, each listing whole UTC days of its history, newest first:

- leg 1 lists today and the two days before every turn, so a message, thread or day of
  the last two days that was posted, edited or deleted is followed at the next turn;
- leg 2, the walk, lists every day before today down to the read floor (or the oldest
  stored day after a Read again) once a day, resumable at day boundaries; a day whose
  messages alone fill a listing's pages is given up as too large. With retention it
  lists only the days from the cut-off's, and reads the parent of each stored thread
  started before it alone.

A thread whose first message carries the opt-out reaction is never fetched, and removed
when stored; the gate decides every other item on its listing (`sync_item(meta=…)`),
reading a thread's replies first only when a rule needs repliers its listing left out.
A channel-day leaves out each message the reaction or a rule drops (a rule's after its
pending hour when the stored copy may hold the message), and is removed when none is
left. With the bot thread rule on, a thread no person wrote in is not written, and a
stored copy of one is removed when the thread is next read (`_bot_only`).
With retention, the days whose documents were removed for it are read again once
a week, so a thread with a new reply comes back, and a thread is written without its
messages past retention unless a legal hold keeps it.

A thread parent whose replies changed is fetched again and written as a thread; a day's
unthreaded messages are written as one channel-day. A reply edit is the one change
history does not show: two rounds re-read the stored threads with replies (`_recheck`),
the recent ones within 20 hours and the older within 7 days, paced by the measured
spacing of the turns. A document is removed as `store_deleted` only on two Slack
answers. Slack's history may end above a stored copy (the workspace's plan or retention
settings): what Slack stopped returning counts as deleted only while Slack still returns
an older message of the channel (`_absence_is_evidence`), so a copy older than every
message Slack returns is kept (`beyond_api_window`, counted by each completed walk), and
a channel-day is written again without such messages only to leave out a later one
Slack shows deleted or the reaction or a rule drops (`_day_held`); a re-read round skips
the threads a completed walk found below that history. A channel that turned private,
was shared or was deleted still has every copy removed. A channel-day whose every
message became a thread parent is retired, not removed. A rewrite that lost content
queues a purge of the older versions within the hour. The turn's Slack calls use at
most `SLACK_TURN_SHARE` of the pass's start window; one channel's failure ends only its
legs and is that channel's alone (`source_containers`): it keeps the position and
synced-through time it had before the leg that failed while the others advance, and the
turn fails only when every readable channel failed. The turn's state is written however
it ends. After the live legs, the archive import leg (`_archive_leg`) drives the source's
oldest waiting import job within the pass's leg time instead, and asks Slack only for the
members whose names a rule compares or a document shows (`users.info`).

A source of private channels reads the private channels the app is in, with a token of
the private scopes; a channel that turns public, is shared outside the organisation or
is a group direct message is stopped and its copies removed. Slack shows a private
channel the app is not in as deleted, so such a source takes a deleted channel as one
the app left: stopped, its copies kept. With member access its copies, and its sync
state, live in the namespace's mirror (`_mirrored_turn`): each reading channel's members
are read before its history (`_member_lists`), each copy's access list holds the
confirmed emails of the channel's human members (`_identities`), and the listing row
vouches for the lists once every one is written. When a list is kept, unread or holds
the listing back is set out in docs/architecture/document-sources.md ("Private
channels").
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import functools
import heapq
import logging
import math
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, TypedDict, cast

from server.clients import slack
from server.code.app.index.pass_budget import PassBudget
from server.core import governance_journal, ifc, leases, org_quota
from server.core.ch import query_tag, sequential_reads
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.core.errors import (
    ChecksRequiredError,
    EmbeddingRouteHeld,
    QuotaExceededError,
    SecretRefusedError,
    ValidationError,
)
from server.core.hashing import sha256_text
from server.core.instances import fleet_at_cached
from server.core.ttl_cache import TtlCache
from server.knowledge.app import (
    discussion_writes,
    document_removals,
    document_state,
    legal_holds,
    screening,
    slack_sources,
    source_gate,
    source_notices,
    source_profile,
    source_revocation,
    source_sync_mirror,
    source_unread,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import access_list, failures, screen, slack_follow
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import MECHANISM_OF_CAUSE
from server.knowledge.domain.slack import ADDRESS_PREFIX, Person, Rendered
from server.knowledge.domain.slack_archive import (
    ArchiveItem,
    ArchivePaused,
    ArchiveUser,
    Full,
    Judged,
    SkipReason,
    WriteOutcome,
)
from server.knowledge.domain.source_controls import (
    BOT_THREAD_PREFIXES_MIGRATION,
    BOT_THREADS_MIGRATION,
    PENDING_DELAY,
    BotThreads,
    StateDelta,
)
from server.knowledge.domain.source_exclusions import UNREADABLE as EXCLUSIONS_UNREADABLE
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable
from server.knowledge.domain.source_unread import channel_reason
from server.knowledge.domain.sources import (
    CREDENTIAL_REVOKED,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    channel_items,
    follow_item,
    home,
    json_object,
    mirror_uri_suffix,
    private_slack,
    propose_item,
    slack_mirrored,
)
from server.knowledge.store import discussion_turns, document_purge, documents, slack_removals
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import sources as store
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

APP_CHANNEL_PAGES = 5  # not a setting: users.conversations pages a channel check reads
FOLLOW_CHANNEL_PAGES = 10  # not a setting: users.conversations pages a follow resolution reads
FOLLOW_LOOKUPS = 50  # not a setting: missing followed channels a turn looks up
HISTORY_PAGES_PER_CHANNEL = 20  # not a setting: one listing of one channel (≈ 20,000 messages)
SLACK_TURN_SHARE = 0.25  # not a setting: share of the pass's start window a turn's calls use
RECENT_SHARE_LEFT = 0.5  # not a setting: channel check and leg 1 stop with half the share left
# not a setting: identities due a read that are read one by one (users.info), about what
# the member reads' share holds; more are read from the workspace's directory when cheaper
IDENTITY_LOOKUPS = 15
# not a setting: directory members read in the time of one users.info (users.list hands out
# 1000 a page at a fifth of users.info's tier)
DIRECTORY_COST = 200
# not a setting: member identities one process keeps unless LOOM_PROCESS_CACHE_ENTRIES
# names `knowledge.slack_member_identities`; a directory read stops once past the cache's
# bound (`_IDENTITIES.maxsize`), since reading on would evict the identities it just kept
IDENTITY_CACHE_MAX = 50_000
# not a setting: how long a process keeps where a workspace directory's read stands and its
# size, so a directory past the identity cache's bound is read again at most this often
DIRECTORY_TTL_S = 24 * 3600
WALK_SHARE_LEFT = 0.25  # not a setting: the rotation stops with a quarter left for the walks
RECHECK_PER_TURN = 60  # not a setting: thread re-reads a turn (72 s paced)
RECENT_S = 7 * 86400  # not a setting: a thread with a younger last message is recent
RECHECK_ROUND_S = 20 * 3600  # not a setting: the recent round's target, measured time
RECHECK_OLD_ROUND_S = 7 * 86400  # not a setting: the older round's target
RECHECK_OLD_MIN = 5  # not a setting: older threads re-read each turn at least
RECHECK_MARKS = 24  # not a setting: cursor marks a round keeps
REWRITE_MIN_S = 3600  # not a setting: leg 1 rewrites an item that only grew at most this often
CHANNEL_REMOVALS_PER_TURN = 500  # not a setting: one privacy_remove call per channel a turn
MAX_ITEM_MESSAGES = 5000  # not a setting: messages of one item; more is too_large
PURGE_PER_TURN = 100  # not a setting: purges of one turn, one purge_documents call a queue
PURGE_MIN_AGE_S = 3600  # not a setting: the purge leg waits until its oldest entry is this old
PURGE_QUEUE_MAX = 500  # not a setting: purges waiting; past it knowledge_retired_purge takes them
USER_CACHE_MAX = 10_000  # not a setting: members whose names one sync leader keeps
USER_CACHE_TTL_S = 6 * 3600  # not a setting: the name cache's lifetime
REMOVAL_SLICE = 500  # not a setting: addresses one privacy_remove call of a flush names
RETURNS_ROUND_S = 7 * 86400  # not a setting: every retention-removed day probed once a round
RETURNS_PER_TURN = 20  # not a setting: retention-removed day reads a turn at most (24 s paced)
SKIPPED_TYPES_KEPT = 50  # not a setting: block types one turn's figure names at most
# What a turn notes when a member list left out a member whose identity is not read yet.
IDENTITIES_PENDING = "members: a list leaves out members whose identity a later turn reads"
# Older than any message a workspace holds: a probe for older history lists from it.
_EARLIEST_TS = "1000000000.000000"  # not a setting

RECENT, OLDER = "slack_recheck_recent", "slack_recheck_older"
# The retention-returns round: {after, started, prev_started}, `after` the last
# "<channel>/<YYYY-MM-DD>" read; no served time.
RETURNS = "slack_retention_returns"
_RETURNS_KEYS = ("after", "started", "prev_started")
_NO_DAY = date(1970, 1, 1)
# The served time of each reply round, under the field name list and inspect answer.
CHECKED_KEY = {
    RECENT: "slack_reply_edits_reflected_at",
    OLDER: "slack_old_reply_edits_reflected_at",
}
_SKEW = timedelta(seconds=60)  # as `sync.capped`: Slack's own indexing delay
# A channel's error code when neither its lookup nor a history read settled its status.
_NOT_SHOWN = "channel_not_shown"
# A turn's own figures in the sync state, which no op serves: the messages whose
# attachments or blocks added a line to a render, each block type that rendered nothing,
# with a count, and the copies it kept beyond Slack's history.
RENDERED_RICH = "slack_rendered_rich"
SKIPPED_BLOCK_TYPES = "slack_skipped_block_types"
BEYOND_KEPT = "slack_beyond_kept"
# The threads the turn left out under the source's bot thread rule (`_bot_only`), which
# `knowledge.source.list` and `inspect` serve.
BOT_THREADS_LEFT_OUT = "bot_threads_left_out"
# The left-out threads the turn dropped from `BOT_THREADS_SEEN` past its bound; the next
# listing of each reads it again. Served beside `BOT_THREADS_LEFT_OUT`.
BOT_THREADS_FORGOTTEN = "bot_threads_forgotten"
# The threads the rule left out with no copy stored: item id -> the revision it was read
# at, or `{"revision": ..., "uncut": true}` for one judged with the messages a legal hold
# kept from the retention cut (`_LeftOut`), a map keyed by document
# (`sources.DOCUMENT_MAPS`). A later listing of one at that revision, by leg 1 or the walk,
# leaves it out again unread, as a stored copy at its revision is skipped; a listing at
# another revision drops the entry and reads the thread.
# An entry is kept while its thread starts at or above its channel's walk floor
# (`_walk_floor`; a channel the turn did not resolve keeps its entries as they were), under
# the lists that decided it (`BOT_THREADS_LISTS`, `_lists_key`), at most
# `knowledge_source_max_documents` of them, as many as the source's documents: past that
# the threads that started first are dropped first (`BOT_THREADS_FORGOTTEN`).
BOT_THREADS_SEEN = "slack_bot_threads_left_out"
BOT_THREADS_LISTS = "slack_bot_threads_lists"
_ROUND_KEYS: dict[str, Any] = {
    "after": "",
    "started": "",
    "marks": [],
    "prev_started": "",
    "prev_marks": [],
}

# The members whose names this process read: (team, member, whether the token held
# users:read.email) -> the person. An entry read without the email scope never stands
# in for one with it, nor the reverse.
_CACHE: TtlCache[tuple[str, str, bool], Person] = TtlCache(
    USER_CACHE_TTL_S, name="knowledge.slack_people", maxsize=USER_CACHE_MAX
)
# The member identities a private source's access lists are built from: (team, member)
# -> the identity and when it was read (monotonic), by `users.info` or from the
# workspace's directory. One lives knowledge_source_acl_stale_seconds, so no list rests on
# an identity older than the permission lag, and is due a read once half of that passed,
# so a list does not narrow while its members are read again. A channel's membership is
# read on every turn, never kept.
_IDENTITIES: TtlCache[tuple[str, str], tuple[slack_domain.MemberIdentity, float]] = TtlCache(
    lambda: float(settings.knowledge_source_acl_stale_seconds),
    name="knowledge.slack_member_identities",
    maxsize=IDENTITY_CACHE_MAX,
)


@dataclass(frozen=True, slots=True)
class _Directory:
    """Where this process's read of one workspace's member directory stands: the cursor
    its next page starts from ('' at the start), the members read since the start, and
    how many the last read that reached the end held, or that stopped past the identity
    cache's bound (0 before one)."""

    cursor: str = ""
    read: int = 0
    size: int = 0


# Each workspace's directory read, by team.
_DIRECTORIES: TtlCache[str, _Directory] = TtlCache(
    DIRECTORY_TTL_S, name="knowledge.slack_member_directories", maxsize=1024
)


class ParticipantsUnreadable(Exception):
    """A name a rule compares, a thread's replies a rule needs, or a name a document shows
    while a keep-out entry is active could not be read: the item waits, never judged or
    written on part of its participants."""


class _Users:
    """Members' names and emails for the items a turn writes, from the process's cache or
    one paced `users.info` each. Without users:read nothing is asked and a member is
    their id; without users:read.email no email is answered, even from the cache. An
    email is verified only when Slack says the member confirmed it. An archive import
    seeds the names its export lists (`seed`), which stand in for a lookup in this turn
    only, and only for a token without users:read.email (whose lookup also reads the
    email)."""

    def __init__(self, team_id: str, scopes: frozenset[str], token: str) -> None:
        self.team_id = team_id
        self.names = "users:read" in scopes
        self.with_email = "users:read.email" in scopes
        self._token = token
        # Members whose lookup failed this turn: a day naming one stores no listing key.
        self.failed: set[str] = set()
        # Members an export named, by id: this turn's alone, never in `_CACHE`.
        self.seeded: dict[str, Person] = {}

    def seed(self, people: Mapping[str, Person]) -> None:
        self.seeded.update(people)

    async def resolve(self, ids: set[str], *, strict: bool = False) -> dict[str, Person]:
        """Each member's person; with `strict` (a rule compares names or emails, or a
        keep-out entry is active, which may name a person by either alone) a lookup that
        fails raises ParticipantsUnreadable instead of answering the id."""
        if not self.names:
            return {i: Person(i, i) for i in ids}
        return {member: await self._one(member, strict) for member in sorted(ids)}

    async def _one(self, member: str, strict: bool) -> Person:
        key = (self.team_id, member, self.with_email)
        hit = _CACHE.get(key)
        if hit is not None:
            return hit
        if not self.with_email and (seeded := self.seeded.get(member)) is not None:
            return seeded
        try:
            user = await slack.user_info(self._token, member)
            email = user.email if self.with_email else ""
            person = Person(
                member,
                user.name or member,
                email,
                non_human=user.is_bot,
                email_verified=bool(email) and user.email_confirmed,
            )
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.NotFound:
            person = Person(member, member)
        except slack.VendorError as e:
            if strict:
                raise ParticipantsUnreadable(member) from e
            self.failed.add(member)
            return Person(member, member)
        _CACHE.put(key, person)
        return person


@dataclass(slots=True)
class _Window:
    """What a turn learned of one channel's history below a time."""

    # Slack returned no message older than this ts.
    none_below: str = ""
    # The oldest ts Slack returned this turn, to a listing or a probe: a copy that starts
    # after it has history below it.
    some_below: str = ""
    # A probe failed: no other is asked this turn, and nothing it would answer is decided.
    failed: bool = False

    def returned(self, ts: str) -> None:
        """Note a message Slack returned; an unreadable ts says nothing."""
        k = slack_domain.ts_key(ts)
        if k[0] >= 0 and (not self.some_below or k < slack_domain.ts_key(self.some_below)):
            self.some_below = ts


class _Permissions(TypedDict, total=False):
    """A copy's `permissions` keyword for its write, absent where the write's default holds."""

    permissions: access_list.AccessList


@dataclass(frozen=True, slots=True)
class _LeftOut:
    """A thread the bot thread rule left out with no copy (`BOT_THREADS_SEEN`): the revision
    it was read at, and whether the rule judged it `uncut`, with the messages before the
    retention cut-off that a legal hold kept in its render. Such an entry holds while a
    hold covers the thread, and after the hold ends too: the cut then keeps only some of
    the same bots' messages, which the rule leaves out as well."""

    revision: str
    uncut: bool = False

    @classmethod
    def of(cls, stored: Any) -> _LeftOut | None:
        """An entry as stored (`stored_form`); None for a form this build does not write."""
        if isinstance(stored, str):
            return cls(stored)
        if isinstance(stored, dict) and isinstance(revision := stored.get("revision"), str):
            return cls(revision, uncut=stored.get("uncut") is True)
        return None

    def stored_form(self) -> str | dict[str, Any]:
        """The revision alone, or an object that also says `uncut`: a build that reads only
        revisions skips such an entry, and so reads that thread again."""
        return {"revision": self.revision, "uncut": True} if self.uncut else self.revision


@dataclass(slots=True)
class _Turn:
    src: KnowledgeSource
    run: sync.Pass
    result: sync.TurnResult
    token: str = field(repr=False)
    auth: slack.SlackAuth
    now: datetime
    # The turn's gate (retention, rules, suppression) and its held set, read at turn start.
    gate: source_gate.Gate
    held: HeldSet
    # The opt-out reaction's name; '' when none is set.
    optout: str
    # The authors whose messages the turn leaves out (`_excluded_authors`).
    exclude_authors: tuple[str, ...]
    # The threads no person wrote in that the turn leaves out (`_bot_threads`), and those
    # it or an earlier turn left out with no copy, at their revisions (`BOT_THREADS_SEEN`).
    bot_threads: BotThreads
    bot_left_out: dict[str, _LeftOut]
    config: dict[str, Any]
    budget: PassBudget
    entries: dict[str, dict[str, Any]]
    # source_uri -> [head revision, queued_at]: older versions to purge.
    purge_below: dict[str, list[Any]]
    # source_uri -> [doc_id, queued_at]: channel-days retired because every message moved
    # into a thread, each waiting for its whole purge.
    purge_whole: dict[str, list[Any]]
    full_asked: datetime | None
    channel_cursor: str
    walk_cursor: str
    rounds: dict[str, dict[str, Any]]
    gap_s: float
    users: _Users
    # The confirmations of followed channels' notices, read at turn start: never written
    # by a turn.
    confirmed: dict[str, slack_follow.Confirmation]
    # The followed channel the last turn's lookups ended at: this turn's start after it.
    lookup_cursor: str
    # When the propose item last tried to list the workspace's public channels, and when
    # a person last asked for a turn; None for neither.
    propose_tried_at: datetime | None = None
    asked_at: datetime | None = None
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    all: list[dict[str, str]] = field(default_factory=list)
    owed: dict[str, list[str] | None] = field(default_factory=dict)
    stored: dict[str, dict[str, str]] = field(default_factory=dict)
    by_day: dict[tuple[str, date], list[dict[str, str]]] = field(default_factory=dict)
    # Per channel, the address and file id of each copy stored at turn start (`copies_of`).
    by_channel: dict[str, list[tuple[slack_domain.SlackAddress, str]]] = field(default_factory=dict)
    # Threads whose replies this turn read, and threads leg 1 left to grow (rewritten at
    # most once an hour): the reply rotation skips them.
    fetched: set[str] = field(default_factory=set)
    waiting: set[str] = field(default_factory=set)
    # Items a listing handed on this turn: a walk over the days leg 1 listed skips them.
    handled: set[str] = field(default_factory=set)
    excluded: set[str] = field(default_factory=set)
    # Addresses a legal hold keeps: never handed to a removal again, nor rewritten.
    deferred: set[str] = field(default_factory=set)
    # Channels whose legs end this turn: on a Slack error, or with their members not read
    # (`_member_lists`).
    unreadable: set[str] = field(default_factory=set)
    # Followed channels this turn's lookups found the app left (`_look_up_missing`): their
    # copies admit nobody at once, as a channel item's the app left.
    left: set[str] = field(default_factory=set)
    # Channels recorded failing this turn (`_unreadable`), and the first one's error: the
    # turn's own when every readable channel failed.
    failing: set[str] = field(default_factory=set)
    failed_with: str = ""
    # The follow or propose item's resolution failed or did not read the app's whole
    # listing: the turn did not learn every channel either item reads (`_note_channels`).
    unresolved: bool = False
    removals: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    # Addresses this turn handed to removal or retired: never asked about again.
    gone: set[str] = field(default_factory=set)
    # Addresses whose live copy an archive import wrote (`import_job`), read at turn start:
    # an absence answer never removes them, and no per-item leg reads them again.
    archived: set[str] = field(default_factory=set)
    # The absence answers about archived addresses this turn dropped.
    archive_kept: int = 0
    # Per channel, what the probes for older history found; the copies whose absence they
    # left undecided because Slack returns nothing older (kept).
    windows: dict[str, _Window] = field(default_factory=dict)
    beyond: set[str] = field(default_factory=set)
    stopped: bool = False
    # A member-access source: where its member reads stand across turns, the access list
    # of each channel whose members this turn read, those of them whose read identified
    # every member, and the start the listing row may carry once its lists are written
    # (`_member_lists`), None when it may not. `publication_owed` says a publication was
    # owed when the copies were read: that head was not among them and kept its list.
    cycle: source_sync_mirror.ListsCycle = source_sync_mirror.ListsCycle("", "")
    acls: dict[str, access_list.AccessList] = field(default_factory=dict)
    identified: set[str] = field(default_factory=set)
    vouched: datetime | None = None
    publication_owed: bool = False

    @property
    def ns(self) -> str:
        return home(self.src)[0]

    @property
    def private(self) -> bool:
        """Whether the source reads private channels."""
        return private_slack(self.src)

    def uri(self, address: str) -> str:
        """`address` as this source's copy of it is stored: a mirrored copy's with its
        source's suffix."""
        return sync.bound_source_uri(self.src, address)

    def lists(self, cid: str) -> _Permissions:
        """The access list a mirrored copy of `cid` is written with, as a write's
        `permissions`: its members' this turn, unread when they were not read. A
        namespace-access source's copies take none."""
        if not slack_mirrored(self.src):
            return {}
        return {"permissions": self.acls.get(cid, access_list.UNREAD)}

    def name(self, cid: str) -> str:
        return str(self.entries.get(cid, {}).get("name") or cid)

    def channel_name(self, cid: str) -> str:
        """The channel's name as its entry holds it, which the turn's channel lookup sets
        before any leg reads the channel; '' when no lookup read one, never the id
        `name` falls back to, so the bot thread rule's prefixes match no unknown name."""
        return str(self.entries.get(cid, {}).get("name") or "")

    def floor(self, cid: str) -> datetime:
        read_from = str(self.items.get(cid, {}).get("read_from") or "")
        return slack_domain.read_floor(read_from, int(self.config["backfill_days"])) or self.now

    def remove(self, uri: str, *, cause: str, rule_id: str = "", shown: bool = False) -> None:
        """Hand `uri` to removal. `shown`: Slack showed the message deleted (a tombstone, or
        a thread it returned with nothing left to write), not only stopped returning it."""
        if cause == "store_deleted" and uri in self.archived and not shown:
            # The API no longer returning old messages is no evidence about archived history.
            self.archive_kept += 1
            return
        if uri not in self.deferred and uri not in self.gone:
            self.removals.setdefault((cause, rule_id), []).append(uri)
            self.gone.add(uri)

    def oldest_day(self, cid: str) -> date | None:
        return min((d for c, d in self.by_day if c == cid), default=None)

    def copies_of(self, cid: str) -> Iterator[tuple[slack_domain.SlackAddress, dict[str, str]]]:
        """The channel's copies stored at turn start, each as this turn last wrote it."""
        for a, file_id in self.by_channel.get(cid, ()):
            if (copy := self.stored.get(file_id)) is not None:
                yield a, copy

    def cutoff(self) -> datetime | None:
        """Item times before it are past the source's retention; None without retention."""
        return self.gate.controls.cutoff(self.now)


@dataclass(slots=True)
class _Listed:
    done: bool
    # Why a listing stopped short: `pages` (its page bound), `bound` (the phase spent),
    # `stop` (the document bound or a turn-wide stop) or `channel` (a Slack error).
    why: str = ""
    # The start of the oldest UTC day whose items were all handled.
    committed_before: str = ""


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """One turn: the token and channels checked, then the legs; each channel's entry
    written as the sync state keeps it (`_kept`). A member-access source's runs in its
    namespace's mirror (`_mirrored_turn`)."""
    if slack_mirrored(src):
        return await _mirrored_turn(src, state, run)
    detail = json_object(state.get("detail", ""))
    result, _ = await _turn(src, detail, run)
    return _kept(result, src, detail)


def _kept(result: sync.TurnResult, src: KnowledgeSource, detail: dict[str, Any]) -> sync.TurnResult:
    """`result` with each channel's entry as the sync state keeps it
    (`slack_domain.stored_entry`), a read channel's mining notice settled from whether
    the source mines, a per-item source by the switch in the controls its turn read
    (`slack_sources.notice_mines`), and the mining confirmations `detail` holds
    (`slack_domain.settled_mining_notice`)."""
    entries = result.kind_state.get("slack_channels")
    if isinstance(entries, dict):
        gate = source_gate.current()
        mining = slack_sources.notice_mines(src, gate.controls if gate is not None else None)
        confirmed = slack_follow.confirmations(detail.get(slack_domain.MINING_CONFIRMED))
        stored = {}
        for cid, entry in entries.items():
            at = c.at if (c := confirmed.get(cid)) is not None else ""
            settled = slack_domain.settled_mining_notice(
                entry, source_mines=mining, confirmed_at=at
            )
            stored[cid] = slack_domain.stored_entry(settled)
        result.kind_state["slack_channels"] = stored
    return result


async def _mirrored_turn(
    src: KnowledgeSource, state: dict[str, str], run: sync.Pass
) -> sync.TurnResult:
    """A member-access source's turn in its namespace's mirror, where its copies and its
    own state live; `state` is the namespace row, which holds only its request. The
    listing row that `source_access.ReadPlan` requires of every copy is written with the
    start `_member_lists` vouches for, and only with no publication owed."""
    async with source_sync_mirror.in_mirror(src, state) as (src, detail, _stamp):
        # A head whose row ClickHouse does not have yet is not among the copies the turn
        # reads, so one owed then leaves the listing vouching for nothing, and no members
        # read stamped as identifying every member.
        suffix = mirror_uri_suffix(src.source_id)
        owed = await documents.publications_owed(src.org, src.mirror, suffix)
        result, t = await _turn(src, detail, run, owed=bool(owed))
        result.mirror = src.mirror
        if t is not None:
            await source_sync_mirror.write_listing(
                t.src, t.cycle, result, owed=owed, vouched=t.vouched
            )
    return _kept(result, src, detail)


async def _turn(
    src: KnowledgeSource, detail: dict[str, Any], run: sync.Pass, *, owed: bool = False
) -> tuple[sync.TurnResult, _Turn | None]:
    result = sync.TurnResult()
    sync.start_waits(result, detail)
    entries = _entries(detail, src)
    result.kind_state["slack_channels"] = entries
    config = slack_sources.config_of(src, detail)
    result.kind_state["slack_config"] = slack_sources.config_copy(config)
    now = utc_now()
    # The upstream budget holds a paused token back; a pause an earlier build recorded
    # here stops showing.
    result.kind_state["next_due_at"] = ""
    result.kind_state[RENDERED_RICH] = 0
    result.kind_state[SKIPPED_BLOCK_TYPES] = {}
    result.kind_state[BOT_THREADS_LEFT_OUT] = 0
    result.kind_state[BOT_THREADS_FORGOTTEN] = 0
    gate = source_gate.current()
    if gate is None:
        # `_sync_turn` binds one for every served source: never read ungoverned.
        result.fail("failed", "gate_missing")
        return result, None
    credential = source_ops.credential_of(src)
    if not credential:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result, None
    try:
        token = slack.parse_credential(credential)
        auth = await slack.auth_test(token, private=private_slack(src))
        team = str(config.get("team_id") or "") or await _team_of_documents(src)
    except slack.Throttled:
        _limited(result)
        return result, None
    except slack.CredentialRefused as e:
        await _refused(src, detail, result, e, now=now, run=run, held=gate.held)
        return result, None
    except slack.VendorError as e:
        result.fail("failed", sync.client_error(e))
        return result, None
    result.kind_state.update(source_revocation.note_turn(detail, refused_code=None, now=now))
    if team and team != auth.team_id:
        result.fail("credential_invalid", "the token belongs to another workspace; rotate it")
        return result, None
    if _reaction_unreadable(gate, auth):
        result.fail("credential_invalid", REACTIONS_LOST)
        return result, None
    config = {**config, "team_id": auth.team_id}
    result.kind_state["slack_config"] = slack_sources.config_copy(config)
    excluded = await _excluded_authors(gate)
    bot_threads = await _bot_threads(gate)
    # The handle a person invites the app by, which a confirmed offer's next step names.
    result.kind_state["bot_name"] = auth.bot_name
    t = _turn_of(src, run, result, token, auth, detail, config, now, gate, excluded, bot_threads)
    t.publication_owed = owed
    await _legs(t)
    if t.archive_kept:
        log.info(
            "slack source %s/%s: kept %d archived copies the API no longer returns",
            src.namespace,
            src.name,
            t.archive_kept,
        )
    if t.beyond:
        log.info(
            "slack source %s/%s: kept %d copies beyond the API's history",
            src.namespace,
            src.name,
            len(t.beyond),
        )
    _end_legs(t)
    return result, t


def _end_legs(t: _Turn) -> None:
    """How the turn's legs end it: failed, with the first channel's error, when every
    readable channel failed. A turn not stopped short settles the request it served,
    though a channel failed: the others were read. The failed channel still holds the
    stamp and retirements. A turn in which every readable channel failed serves nothing."""
    result = t.result
    readable = [c for c in t.items if t.entries[c]["status"] == "ok"]
    every_failed = bool(readable) and t.failing.issuperset(readable)
    if every_failed:
        result.fail("failed", t.failed_with)
    result.unserved = every_failed or _stop_now(t) or not _request_served(t)
    result.complete = not result.unserved and sync.TurnMark.CONTAINER_FAILED not in result.marks


async def _refused(
    src: KnowledgeSource,
    detail: dict[str, Any],
    result: sync.TurnResult,
    e: slack.CredentialRefused,
    *,
    now: datetime,
    run: sync.Pass,
    held: HeldSet,
) -> None:
    """End the turn on a refused token: the revoked-token clock noted, the status it
    gives, and once that is `credential_revoked`, the purge that is due."""
    code = e.code if isinstance(e, slack.TokenRefused) else ""
    keys = source_revocation.note_turn(detail, refused_code=code, now=now)
    result.kind_state.update(keys)
    status = source_revocation.status_of(keys, now)
    result.fail(status, sync.client_error(e))
    if status != CREDENTIAL_REVOKED:
        return
    days = settings.knowledge_source_revoked_purge_days
    await source_revocation.purge_if_due(
        src, {**detail, **keys}, result, code=code, days=days, now=now, run=run, held=held
    )


def _reaction_unreadable(gate: source_gate.Gate, auth: slack.SlackAuth) -> bool:
    """Whether an opt-out reaction is set and the token can no longer read reactions:
    nothing is read rather than a thread written against its first message's opt-out."""
    optout = slack_domain.optout_name(gate.controls.optout_reaction)
    return bool(optout) and "reactions:read" not in auth.scopes


REACTIONS_LOST = (
    "the token lost reactions:read, which the opt-out reaction needs; rotate it or clear "
    "the reaction"
)


async def _excluded_authors(gate: source_gate.Gate) -> tuple[str, ...]:
    """The authors the source leaves out of its copies (`Controls.exclude_authors`): none
    until every live process runs the provenance migration, so a build that copies their
    messages and one that leaves them out never rewrite each other's copies of a thread."""
    if not await fleet_at_cached(ifc.PROVENANCE_MIGRATION):
        return ()
    return gate.controls.exclude_authors


async def _bot_threads(gate: source_gate.Gate) -> BotThreads:
    """The source's rule for threads no person wrote in (`Controls.bot_threads`): off
    until every live process runs the migration that stores it, and without its channel
    name prefixes until every one runs theirs, so a build that copies such threads and one
    that leaves them out never take turns removing and writing them."""
    rule = gate.controls.bot_threads
    if not rule.exclude or not await fleet_at_cached(BOT_THREADS_MIGRATION):
        return BotThreads()
    if rule.keep_channel_prefixes and not await fleet_at_cached(BOT_THREAD_PREFIXES_MIGRATION):
        return replace(rule, keep_channel_prefixes=())
    return rule


def _lists_key(rule: BotThreads, exclude_authors: Sequence[str], retention_days: int) -> str:
    """What decides whether a thread's messages leave it out, beside the messages: the
    rule's lists, the excluded authors and the retention that cuts a thread's older
    messages, as one digest (`BOT_THREADS_LISTS`). The channel name prefixes are not in
    it: a rename changes which channels they keep with no change to the rule, so a
    listing checks the channel each time (`_left_out_unchanged`)."""
    lists = (rule.keep_channels, rule.keep_authors, exclude_authors, (str(retention_days),))
    return sha256_text("\n".join(",".join(ids) for ids in lists))


def _left_out_before(
    detail: Mapping[str, Any], rule: BotThreads, lists: str
) -> dict[str, _LeftOut]:
    """The threads earlier turns left out with no copy (`BOT_THREADS_SEEN`): none while
    the rule is off, or when other lists decided them (`BOT_THREADS_LISTS`)."""
    stored = detail.get(BOT_THREADS_SEEN)
    if not rule.exclude or not isinstance(stored, dict) or detail.get(BOT_THREADS_LISTS) != lists:
        return {}
    return {str(k): e for k, v in stored.items() if (e := _LeftOut.of(v)) is not None}


def _left_out_state(t: _Turn) -> dict[str, str | dict[str, Any]]:
    """`BOT_THREADS_SEEN` as the turn leaves it: the threads of the channels the turn
    resolved (its items) that start at or above the channel's walk floor, which a listing
    still reaches, and those of the source's other channels as they were, since a turn
    whose follow listing failed knows no floor of a followed channel. At most
    `knowledge_source_max_documents` of them, the latest started kept, the others counted
    (`BOT_THREADS_FORGOTTEN`)."""
    if not t.bot_threads.exclude:
        return {}
    floors = {cid: _walk_floor(t, cid) for cid in t.items}
    # Item ids are unique, so the bound never orders two entries by their `_LeftOut`.
    kept: list[tuple[tuple[int, int], str, _LeftOut]] = []
    for item, entry in t.bot_left_out.items():
        cid, _, ts = item.partition("/")
        at = slack_domain.parse_ts(ts)
        if at is None or cid not in t.entries or (cid in floors and at < floors[cid]):
            continue
        kept.append((slack_domain.ts_key(ts), item, entry))
    bound = int(settings.knowledge_source_max_documents)
    if len(kept) > bound:
        t.result.kind_state[BOT_THREADS_FORGOTTEN] = len(kept) - bound
        kept = heapq.nlargest(bound, kept)
    return {item: entry.stored_form() for _, item, entry in kept}


def _turn_of(
    src: KnowledgeSource,
    run: sync.Pass,
    result: sync.TurnResult,
    token: str,
    auth: slack.SlackAuth,
    detail: dict[str, Any],
    config: dict[str, Any],
    now: datetime,
    gate: source_gate.Gate,
    exclude_authors: tuple[str, ...],
    bot_threads: BotThreads,
) -> _Turn:
    return _Turn(
        src=src,
        run=run,
        result=result,
        token=token,
        auth=auth,
        now=now,
        gate=gate,
        held=gate.held,
        optout=slack_domain.optout_name(gate.controls.optout_reaction),
        exclude_authors=exclude_authors,
        bot_threads=bot_threads,
        bot_left_out=_left_out_before(
            detail,
            bot_threads,
            _lists_key(bot_threads, exclude_authors, gate.controls.retention_days),
        ),
        config=config,
        budget=_turn_budget(run),
        entries=result.kind_state["slack_channels"],
        purge_below=_queue(detail.get("slack_purge_below"), int),
        purge_whole=_queue(detail.get("slack_purge_whole"), str),
        full_asked=parse_iso_aware(detail.get("requested_at")) if detail.get("full") else None,
        channel_cursor=str(detail.get("slack_channel_cursor") or ""),
        walk_cursor=str(detail.get("slack_walk_cursor") or ""),
        rounds={
            **{k: _round_state(detail.get(k)) for k in (RECENT, OLDER)},
            RETURNS: _returns_state(detail.get(RETURNS)),
        },
        gap_s=_turn_gap(detail, now),
        users=_Users(auth.team_id, auth.scopes, token),
        confirmed=slack_follow.confirmations(detail.get("follow_confirmed")),
        lookup_cursor=str(detail.get("follow_lookup_cursor") or ""),
        propose_tried_at=parse_iso_aware(detail.get("propose_tried_at")),
        asked_at=parse_iso_aware(detail.get("requested_at")),
        items={i["id"]: i for i in channel_items(src.items)},
        cycle=source_sync_mirror.ListsCycle.of(detail),
    )


def _queue(stored: Any, kind: type) -> dict[str, list[Any]]:
    """A stored purge queue's well-formed entries: [revision or doc id, queued_at]."""
    raw = stored if isinstance(stored, dict) else {}
    return {
        uri: [entry[0], entry[1]]
        for uri, entry in raw.items()
        if isinstance(entry, list)
        and len(entry) == 2
        and isinstance(entry[0], kind)
        and parse_iso_aware(entry[1]) is not None
    }


async def _legs(t: _Turn) -> None:
    """The legs in order, the turn's state written however they end."""
    try:
        await _read_channels(t)
        await _remove_stopped(t)
        if slack_mirrored(t.src):
            await _member_lists(t)
        await _recent_legs(t)
        await _flush_removals(t)
        await _recheck(t)
        await _walks(t)
        await _flush_removals(t)
        await _retire_dropped(t)
        await _purge_queued(t)
        await _archive_leg(t)
    except ExclusionsUnreadable:
        t.result.fail("failed", EXCLUSIONS_UNREADABLE)
        t.stopped = True
    except slack.Throttled:
        _limited(t.result)
        t.stopped = True
    except slack.CredentialRefused as e:
        t.result.fail("credential_invalid", sync.client_error(e))
        t.stopped = True
    except slack.VendorError as e:
        t.result.fail("failed", sync.client_error(e))
        t.stopped = True
    except (sync.SourceGone, leases.LeaseLost):
        raise
    except Exception as e:  # noqa: BLE001 — the turn's state (cursors, walk positions, rounds, purge queue) must outlive one failure
        log.warning(
            "slack source %s/%s: turn failed: %s", t.src.namespace, t.src.name, type(e).__name__
        )
        t.result.fail("failed", type(e).__name__)
        t.stopped = True
    finally:
        _record_follow(t)
    if t.removals:
        try:
            await _flush_removals(t)
        except Exception as e:  # noqa: BLE001 — the next walk finds these again; the turn's state must still be written
            log.warning(
                "slack source %s/%s: removals failed: %s",
                t.src.namespace,
                t.src.name,
                type(e).__name__,
            )


async def _read_channels(t: _Turn) -> None:
    """The exclusion list (before any channel call), each channel's status, and the
    source's stored copies, each one only a fetch makes whole marked for it
    (`sync.mark_refetch`)."""
    # Imported here: source_exclusions imports source_sync.
    from server.knowledge.app import source_exclusions

    t.excluded = {e.source_uri for e in await source_exclusions.held(t.src)}
    await _probe_channels(t, await _resolve_follow(t))
    _note_unread_channels(t)
    # Postgres first: a copy it no longer names is in ClickHouse by the read below.
    t.owed = await _owed_stopped(t)
    with sequential_reads():  # a replica behind the last turn would hide a copy
        t.all = await store.every_copy(t.src.org, *home(t.src))
    await sync.mark_refetch(t.src, t.all)
    t.archived = {c["source_uri"] for c in t.all if c.get("import_job")}
    t.stored = sync.index_with_room(t.result, t.all)
    # Archived copies stay out of the day map: the walk floor never drops to their days, and
    # no listing reads their days again to rewrite or retire them from a partial answer.
    # They stay in `stored`, so a live listing that reaches one rewrites it.
    t.by_day = _by_day(c for c in t.stored.values() if c["source_uri"] not in t.archived)
    t.by_channel = _by_channel(t.stored)
    if not t.held.empty():
        t.deferred = await document_removals.deferred_uris(t.src.org, t.ns, source_name=t.src.name)


def _note_unread_channels(t: _Turn) -> None:
    """Each channel the turn holds an entry of and does not read, with its reason
    (`channel_reason`), for its listing's unread record."""
    for cid, entry in t.entries.items():
        if reason := channel_reason(entry):
            address = slack_domain.channel_prefix(t.auth.team_id, cid)
            source_unread.note(reason, address, item_key=f"channel:{cid}")


def _limited(result: sync.TurnResult) -> None:
    """End the turn rate-limited; the turn records when the upstream budget lets the
    token ask again (`paused_until`)."""
    result.fail("rate_limited", "rate_limited")


def _entries(detail: dict[str, Any], src: KnowledgeSource) -> dict[str, dict[str, Any]]:
    """Each channel item's entry for this turn, in item order, then the follow and propose
    items'. A channel item's entry made for another `read_from` (the channel was read
    again), or for the follow or propose item, starts over, keeping its name and when it
    was last seen stopped. The follow entries are kept while the source holds a follow
    item, and the entries a propose item offered while it holds one. Any other entry is
    dropped, unless it is stopped and its documents are not all handed to removal yet."""
    raw = detail.get("slack_channels")
    stored = raw if isinstance(raw, dict) else {}
    entries: dict[str, dict[str, Any]] = {}
    for item in channel_items(src.items):
        channel, read_from = item["id"], str(item.get("read_from") or "")
        prev = stored.get(channel)
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        if entry["read_from"] != read_from or entry["follow"]:
            entry = slack_domain.channel_entry(
                read_from=read_from, name=entry["name"], stopped_at=entry["stopped_at"]
            )
        entries[channel] = entry
    rules = slack_follow.rules_by_origin(src.items)
    for channel, prev in stored.items():
        if channel in entries or not isinstance(prev, dict):
            continue
        if prev.get("follow") in slack_domain.FOLLOW_STATES and (prev.get("origin") or "") in rules:
            entries[channel] = slack_domain.channel_entry(prev)
        elif prev.get("status") in slack_domain.STOPPED and prev.get("removal") != "done":
            entries[channel] = slack_domain.channel_entry(prev, follow="", origin="")
    return entries


async def _team_of_documents(src: KnowledgeSource) -> str:
    """The workspace of the source's stored documents, '' when it holds none. Asked only
    when neither the row nor the sync state names one: a token of another workspace must
    not be recorded as the source's while documents of the first are stored."""
    for copy in await store.every_copy(src.org, *home(src)):
        found = slack_domain.parse_address(str(copy.get("source_uri") or ""))
        if found is not None:
            return found.team_id
    return ""


def _turn_budget(run: sync.Pass) -> PassBudget:
    """The turn's share of the pass's start window, from now, never past its end."""
    start = time.monotonic()
    stop = min(run.budget.stop_after, start + SLACK_TURN_SHARE * run.budget.seconds)
    return PassBudget(start, stop)


def _turn_gap(detail: dict[str, Any], now: datetime) -> float:
    """The measured spacing of the source's turns: seconds since the last one, within
    the sync interval and the recent round."""
    least = float(settings.knowledge_source_sync_interval_seconds)
    last = parse_iso_aware(detail.get("last_synced_at"))
    gap = (now - last).total_seconds() if last is not None else least
    return min(max(gap, least), float(RECHECK_ROUND_S))


def _round_state(stored: Any) -> dict[str, Any]:
    """A stored reply round with every key, a value of the wrong shape defaulted."""
    raw = stored if isinstance(stored, dict) else {}
    out: dict[str, Any] = {}
    for key, default in _ROUND_KEYS.items():
        value = raw.get(key, default)
        out[key] = value if isinstance(value, type(default)) else type(default)()
    out["marks"] = [m for m in out["marks"] if isinstance(m, list) and len(m) == 2]
    out["prev_marks"] = [m for m in out["prev_marks"] if isinstance(m, list) and len(m) == 2]
    return out


def _stop_now(t: _Turn) -> bool:
    """Whether the turn's legs stop: a failure stopped it, its exclusion list cannot be
    read, or a dependency it found down stops it (`TurnResult.hold_stops`)."""
    r = t.result
    return t.stopped or r.error == EXCLUSIONS_UNREADABLE or r.hold_stops


def _request_served(t: _Turn) -> bool:
    """A full request is served once every readable channel's walk started after it. A
    channel that failed this turn is left out, as a plain request leaves it, so one that
    keeps failing holds no request: its walk then waits for its own schedule."""
    if t.full_asked is None:
        return True
    ok = [
        e
        for cid, e in t.entries.items()
        if cid in t.items and e["status"] == "ok" and cid not in t.failing
    ]
    asked = t.full_asked
    return all((at := parse_iso_aware(e["walked_at"])) is not None and at >= asked for e in ok)


def _by_day(stored: Any) -> dict[tuple[str, date], list[dict[str, str]]]:
    """The stored copies by (channel, UTC day): a thread by its parent's day."""
    found: dict[tuple[str, date], list[dict[str, str]]] = {}
    for copy in stored:
        a = slack_domain.parse_address(copy["source_uri"])
        if a is None:
            continue
        at = slack_domain.parse_ts(a.thread_ts) if a.thread_ts else None
        day = slack_domain.utc_day(at) if at is not None else a.day
        if day is not None:
            found.setdefault((a.channel_id, day), []).append(copy)
    return found


def _by_channel(
    stored: Mapping[str, dict[str, str]],
) -> dict[str, list[tuple[slack_domain.SlackAddress, str]]]:
    """Each stored copy's address and file id by channel, parsed once a turn."""
    found: dict[str, list[tuple[slack_domain.SlackAddress, str]]] = {}
    for file_id, copy in stored.items():
        if (a := slack_domain.parse_address(copy["source_uri"])) is not None:
            found.setdefault(a.channel_id, []).append((a, file_id))
    return found


def _rotation(t: _Turn, cursor: str) -> list[str]:
    """The readable channels in item order from `cursor`'s place among the items,
    wrapping: a cursor naming a channel that stopped or failed this turn starts at the
    next readable one, never back at the first, so a channel that spends every phase
    cannot keep the ones after it waiting."""
    order = list(t.items)
    i = order.index(cursor) if cursor in order else 0
    return [
        c for c in order[i:] + order[:i] if t.entries[c]["status"] == "ok" and c not in t.unreadable
    ]


def _next_channel(t: _Turn, cid: str) -> str:
    order = list(t.items)
    return order[(order.index(cid) + 1) % len(order)] if cid in order else ""


def _channel_error(e: BaseException) -> bool:
    """Whether a Slack error is the channel's: gone, the app removed, or turned private."""
    if isinstance(e, slack.MissingScope):
        return e.needed.startswith("groups:")
    return isinstance(e, (slack.ChannelNotFound, slack.NotInChannel))


def _channel_failed(t: _Turn, cid: str, e: BaseException) -> None:
    """One channel's Slack error: its legs end this turn, the others go on; the channel is
    recorded failing and keeps the position and synced-through time it had before the leg
    that failed, so a recent leg that reached the present earlier in the turn stands."""
    error = sync.client_error(e)
    # Its code alone, as a Linear project's: the client's error after the method's name.
    _unreadable(t, cid, error.rpartition(": ")[2], error)


def _unreadable(t: _Turn, cid: str, code: str, error: str) -> None:
    """A channel this turn cannot read: recorded failing with the fixed `code`, its `error`
    the turn's when it is the first."""
    t.result.container(cid, name=t.name(cid), health="failing", error=code)
    t.unreadable.add(cid)
    t.failing.add(cid)
    t.failed_with = t.failed_with or error


def _raise_unless_channel(e: slack.VendorError) -> None:
    """A rate limit and a refused token are the turn's; every other error is one
    channel's or one item's."""
    if isinstance(e, slack.Throttled) or (
        isinstance(e, slack.CredentialRefused) and not _channel_error(e)
    ):
        raise e


# ---- channels ---------------------------------------------------------------------------


async def _app_channels(
    token: str, *, pages: int = APP_CHANNEL_PAGES, private: bool = False
) -> tuple[dict[str, slack.ChannelInfo], bool]:
    """The public channels the app is in (the private ones with `private`), by id, from
    at most `pages` pages, and whether the last page was reached."""
    found: dict[str, slack.ChannelInfo] = {}
    cursor = ""
    for _ in range(pages):
        page, cursor = await slack.app_channels(token, cursor=cursor, private=private)
        found.update((c.id, c) for c in page)
        if not cursor:
            return found, True
    return found, False


async def _probe_channels(t: _Turn, known: dict[str, slack.ChannelInfo] | None) -> None:
    """Each held channel's status, into its entry, from the listing the follow resolution
    read (`known`), else from its own; a channel the listing misses is looked up alone. A
    failed list of the app's channels raises (nothing is read); one channel's other
    failure keeps it out of this turn."""
    result = t.result
    looked_up = [c for c in t.items if t.entries[c]["status"] not in slack_domain.STOPPED]
    if not looked_up:
        listed = {}
    elif known is not None:
        listed = known
    else:
        listed, _ = await _app_channels(t.token, private=t.private)
    stopped_at = slack_domain.iso_second(t.now)
    for channel in t.items:
        entry = t.entries[channel]
        if entry["status"] in slack_domain.STOPPED:
            if entry["status"] == "not_in_channel":
                result.fail("failed", f"not_in_channel: #{entry['name'] or channel}")
            continue
        try:
            status, name = await _status_of(t, channel, listed.get(channel))
        except slack.VendorError as e:
            _raise_unless_channel(e)
            _channel_failed(t, channel, e)
            continue
        if status is None:
            # Slack's answers did not settle it: the channel waits a turn, failing.
            name = entry["name"] or channel
            _unreadable(t, channel, _NOT_SHOWN, f"#{name}: Slack no longer shows it")
            continue
        entry = t.entries[channel] = slack_domain.checked_entry(entry, status, name, stopped_at)
        if status == "not_in_channel":
            result.fail("failed", f"not_in_channel: #{entry['name'] or channel}")


async def _status_of(
    t: _Turn, channel: str, info: slack.ChannelInfo | None
) -> tuple[str | None, str]:
    """A channel's status and name; None when Slack's answers do not settle it."""
    try:
        if info is None:
            info = await slack.channel_info(t.token, channel)
    except slack.ChannelNotFound:
        return await _channel_gone(t, channel), ""
    except slack.MissingScope as e:
        if t.private or not e.needed.startswith("groups:"):
            raise
        return "channel_private", ""
    status = slack_domain.channel_status(
        private=info.is_private,
        external=info.is_external,
        archived=info.is_archived,
        member=info.is_member,
        private_source=t.private,
        mpim=info.is_mpim,
    )
    return status, info.name


async def _channel_gone(t: _Turn, channel: str) -> str | None:
    """Whether a channel Slack's lookup did not find is deleted (`channel_not_found`)
    or turned private, by one history read; None for any other answer. Slack hides a
    private channel from an app that is not in it as if it were deleted, so a source of
    private channels takes that answer as the app removed (`not_in_channel`), which
    removes no copy."""
    oldest = slack_domain.ts_of(t.floor(channel))
    try:
        await slack.history(t.token, channel, oldest=oldest, limit=1)
    except slack.ChannelNotFound:
        return "not_in_channel" if t.private else "channel_not_found"
    except slack.MissingScope as e:
        if t.private or not e.needed.startswith("groups:"):
            raise
        return "channel_private"
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError:
        return None
    # The history answers: the lookup's answer was not the channel's state.
    return None


# ---- member lists -----------------------------------------------------------------------


async def _member_lists(t: _Turn) -> None:
    """Each reading channel's access list, from its members read now (`_member_list`),
    in the cycle's order (`_Turn.cycle`) until `source_sync_mirror.MEMBERS_SHARE_LEFT` of
    the turn's share is left, then every stored copy's list brought to its channel's
    (`_rewrite_lists`). A channel whose change this turn is not known keeps its copies'
    lists while it holds the listing back (`_holds_listing`) and is unread otherwise; one
    the reads did not reach keeps them too. No history of either is read this turn, and
    the cycle goes on from the first of them. The listing may vouch for the cycle's start
    once every changed list is written (`_Turn.vouched`), and for nothing while a failed
    members read holds it back."""
    # Whether these changed is not known: their check failed, or no listing showed them
    # and no lookup found the app left them.
    unchecked = t.unreadable | {
        cid
        for cid, e in t.entries.items()
        if e["follow"] == "reading" and cid not in t.items and cid not in t.left
    }
    reading = sorted(
        cid
        for cid in t.items.keys() | unchecked
        if t.entries[cid]["status"] not in slack_domain.STOPPED
    )
    phase = t.budget.phase(source_sync_mirror.MEMBERS_SHARE_LEFT)
    stopped_at: str | None = None
    held = False
    for cid in t.cycle.rotated(reading, str):
        if cid in unchecked:
            if _holds_listing(t, cid):
                stopped_at = stopped_at or cid
            else:
                t.acls[cid] = access_list.UNREAD
                t.entries[cid]["acl_state"] = "unread"
        elif phase.exhausted():
            stopped_at = stopped_at or cid
        elif await _member_list(t, cid, phase) == "unread":
            held = _holds_listing(t, cid) or held
    unreached = set(reading) - t.acls.keys()
    written = await _rewrite_lists(t, kept=unreached)
    t.unreadable |= unreached
    if written:
        if not t.publication_owed:
            # Every copy holds its channel's list of this read: a binding may trust it.
            for cid in t.identified:
                t.entries[cid]["members_identified_at"] = t.entries[cid]["members_read_at"]
        vouched = t.cycle.advance(t.now, stopped_at, t.result)
        t.vouched = None if held else vouched


def _holds_listing(t: _Turn, cid: str) -> bool:
    """Whether `cid`, unchecked this turn or whose members read failed, holds the
    listing back: only while its last members read is under half of
    knowledge_source_acl_stale_seconds old and found it within
    knowledge_source_acl_max_entries, so the listing it holds back stays within that
    bound. Otherwise its copies are left admitting nobody, which the listing vouches for."""
    entry = t.entries[cid]
    read_at = parse_iso_aware(entry["members_read_at"])
    hold = timedelta(seconds=settings.knowledge_source_acl_stale_seconds / 2)
    count = entry["members_count"]
    listed = count.isdecimal() and int(count) <= settings.knowledge_source_acl_max_entries
    return listed and read_at is not None and t.now - read_at < hold


async def _member_list(t: _Turn, cid: str, phase: PassBudget) -> str:
    """One channel's access list (`_member_lists`), into `t.acls` and its entry; its
    list state (`slack_domain.ACL_STATES`). A channel whose members are unread or past
    knowledge_source_acl_max_entries is recorded failing with that state (`_unreadable`),
    as a channel whose read failed is. A read that identified every member joins
    `t.identified`; its entry says so (`members_identified_at`), which a binding of the
    channel needs, only once every copy holds the list (`_member_lists`)."""
    members = await _channel_members(t, cid)
    if members is None:
        acl, state = access_list.UNREAD, "unread"
    elif len(members) > settings.knowledge_source_acl_max_entries:
        acl, state = access_list.UNREAD, "members_over_limit"
    else:
        ids = await _identities(t, members, phase)
        acl, state = slack_domain.member_access(members, ids), "ok"
        if slack_domain.identified(members, ids):
            t.identified.add(cid)
        if len(ids) < len(members):
            source_sync_mirror.note(t.result, IDENTITIES_PENDING)
    t.acls[cid] = acl
    entry = t.entries[cid]
    entry["acl_state"] = state
    if members is not None:
        entry["members_read_at"] = slack_domain.iso_second(t.now)
        entry["members_count"] = str(len(members))
        entry["members_identified_at"] = ""
    log.info(
        "knowledge_source_sync: %s channel %s members=%d acl=%s",
        t.src.source_id,
        cid,
        len(members or ()),
        state,
    )
    if state != "ok":
        # No history is read under a list that admits nobody, and the channel says why.
        _unreadable(t, cid, state, f"{state}: #{cid}")
    return state


async def _rewrite_lists(t: _Turn, *, kept: set[str]) -> bool:
    """Bring each stored copy's list, searchable or not, to its channel's this turn:
    the list `_member_list` made of a channel whose members it read, unread for any
    other channel (stopped, past the follow limit, or no longer read), except the
    channels in `kept`, whose copies keep theirs, and the copies this turn handed to
    removal. A dropped channel's copies are rewritten too: the pass's document bound may
    leave them for later turns to retire. A list is compared with the one the storage
    authority holds (`source_sync_mirror.refresh_lists`); whether every changed list was
    written."""

    def list_of(copy: dict[str, str]) -> access_list.AccessList | None:
        uri = copy["source_uri"]
        a = slack_domain.parse_address(uri)
        cid = a.channel_id if a is not None else ""
        if cid in kept or uri in t.gone:
            return None
        return t.acls.get(cid, access_list.UNREAD)

    if unwritten := await source_sync_mirror.refresh_lists(t.src, t.all, list_of):
        # The listing must not vouch for a list it could not write: read again next turn.
        source_sync_mirror.note(t.result, source_sync_mirror.unwritten_note(unwritten))
    return not unwritten


async def _channel_members(t: _Turn, cid: str) -> list[str] | None:
    """Every member id of `cid`, from all its pages; None when a page failed. A rate
    limit and a refused token end the turn."""
    members: list[str] = []
    cursor = ""
    try:
        while True:
            page, cursor = await slack.channel_members(t.token, cid, cursor=cursor)
            members.extend(page)
            if not cursor:
                return list(dict.fromkeys(members))
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError as e:
        log.warning(
            "knowledge_source_sync: %s channel %s members unread: %s",
            t.src.source_id,
            cid,
            type(e).__name__,
        )
        return None


async def _identities(
    t: _Turn, members: list[str], phase: PassBudget
) -> dict[str, slack_domain.MemberIdentity]:
    """The identity of each member that the process keeps or reads before `phase` ends
    (`_IDENTITIES`). Those due a read are read one `users.info` each. With more due than
    one turn reads one by one (IDENTITY_LOOKUPS), the workspace's directory is read first
    (`_read_directory`) unless it is known to cost more (`_directory_first`). A member
    whose identity is not read in time, or whose read failed, is left out, which narrows
    the list; a later turn reads it."""
    team = t.auth.team_id
    found, due = _kept_identities(team, members)
    at = _DIRECTORIES.get(team) or _Directory()
    if len(due) > IDENTITY_LOOKUPS and _directory_first(at, len(due)):
        await _read_directory(t, phase)
        found, due = _kept_identities(team, members)
    for member in due:
        if phase.exhausted():
            break
        try:
            user = await slack.user_info(t.token, member)
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.VendorError:
            continue
        found[member] = _keep_identity(team, user, time.monotonic())
    return found


def _directory_first(at: _Directory, due: int) -> bool:
    """Whether `due` identities, more than one turn reads one by one, are read from the
    workspace's directory first: while a read of it is under way, when its size is not
    known yet (the read learns it, and stops past the identity cache's bound), or when
    reading it whole costs less than they do (DIRECTORY_COST) by its size at its last
    read; never a directory past that bound (`_IDENTITIES.maxsize`)."""
    if at.cursor or not at.size:
        return True
    return at.size <= _IDENTITIES.maxsize and due > at.size // DIRECTORY_COST


def _kept_identities(
    team: str, members: list[str]
) -> tuple[dict[str, slack_domain.MemberIdentity], list[str]]:
    """The members' identities the process keeps, and the members due a read: those it
    keeps none for, then those read half of knowledge_source_acl_stale_seconds ago or
    more, the oldest read first: reads one by one that stop before the end add the
    members a list leaves out before they read again the ones it holds."""
    due_s = settings.knowledge_source_acl_stale_seconds / 2
    now = time.monotonic()
    found: dict[str, slack_domain.MemberIdentity] = {}
    missing: list[str] = []
    aging: list[tuple[float, str]] = []
    for member in members:
        hit = _IDENTITIES.get((team, member))
        if hit is None:
            missing.append(member)
            continue
        found[member] = hit[0]
        if now - hit[1] >= due_s:
            aging.append((hit[1], member))
    return found, missing + [member for _, member in sorted(aging)]


def _keep_identity(team: str, user: slack.SlackUser, read_at: float) -> slack_domain.MemberIdentity:
    """`user`'s identity for an access list, kept as read at `read_at`: its email only
    when Slack says it is confirmed, and human unless a bot, an app's user or
    deactivated."""
    who = slack_domain.MemberIdentity(
        email=user.email if user.email_confirmed else "",
        human=not (user.is_bot or user.is_app_user or user.deleted),
    )
    _IDENTITIES.put((team, user.id), (who, read_at))
    return who


async def _read_directory(t: _Turn, phase: PassBudget) -> None:
    """Read the workspace's member directory (`users.list`) on from where this process
    stopped, a page at a time while `phase` lasts, keeping each member's identity. The
    read stops at the directory's end, and the next one starts over, as it does after a
    page Slack failed; it also stops once past the identity cache's bound
    (`_IDENTITIES.maxsize`), a size that keeps the directory from being read again for
    DIRECTORY_TTL_S (`_directory_first`)."""
    team = t.auth.team_id
    at = _DIRECTORIES.get(team) or _Directory()
    while not phase.exhausted():
        try:
            users, cursor = await slack.workspace_members(t.token, cursor=at.cursor)
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.VendorError as e:
            log.warning(
                "knowledge_source_sync: %s member directory unread: %s",
                t.src.source_id,
                type(e).__name__,
            )
            _DIRECTORIES.put(team, _Directory(size=at.size))
            return
        read_at = time.monotonic()
        for user in users:
            _keep_identity(team, user, read_at)
        read = at.read + len(users)
        more = bool(cursor) and read <= _IDENTITIES.maxsize
        at = _Directory(cursor, read, at.size) if more else _Directory(size=read)
        _DIRECTORIES.put(team, at)
        if not more:
            return


# ---- the follow item --------------------------------------------------------------------


async def _resolve_follow(t: _Turn) -> dict[str, slack.ChannelInfo] | None:
    """Resolve the source's follow item into the turn's entries, then its propose item's
    offers (`_propose`), and the channels either reads this turn into its items; the
    listing they read, complete or cut at FOLLOW_CHANNEL_PAGES, which the channel check
    reuses, or None without either item or a listing. A rate limit and a refused token end
    the turn as the check's would; any other Slack error, a listing past
    FOLLOW_CHANNEL_PAGES, an unread list of the older sources or a notice that could not
    be built is a failed read, which follows or offers no new channel, retires nothing,
    and reads only the channels already read that the listing shows (`still_read`). The
    channels whose copies are kept that a listing read misses are looked up either way
    (`_look_up_missing`), so one gone private or deleted starts its privacy removal on a
    turn whose resolution fails too. One channel holds one entry: the follow item never
    takes a channel an offer holds, and the propose item never offers one another
    holder holds. Each listed channel the follow item's patterns refuse is noted for the
    listing's unread record; a follow listing that failed or was cut leaves some unknown,
    so it notes `excluded` uncounted."""
    item, offer = follow_item(t.src.items), propose_item(t.src.items)
    if item is None and offer is None:
        return None
    where = (t.src.namespace, t.src.name)
    try:
        listed, complete = await _app_channels(
            t.token, pages=FOLLOW_CHANNEL_PAGES, private=t.private
        )
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError as e:
        log.warning("slack source %s/%s: follow listing failed: %s", *where, type(e).__name__)
        t.unresolved = True
        if item is not None:
            t.result.kind_state["follow_read"] = "failed"
            source_unread.note_uncounted("excluded")
        if offer is not None and _listing_due(t):
            t.result.kind_state["propose_read"] = "failed"
        return None
    if not complete:
        log.warning(
            "slack source %s/%s: follow listing past %d pages", *where, FOLLOW_CHANNEL_PAGES
        )
        if item is not None:
            source_unread.note_uncounted("excluded")
    looked_up = await _look_up_missing(t, listed)
    claimed = await _claimed_by_older(t) if complete else None  # it logs its own failure
    digest = await _notice_sha256(t) if claimed is not None else ""
    if claimed is not None and not digest:
        log.warning("slack source %s/%s: follow notice not built", *where)
    listing = [
        slack_follow.Candidate(c.id, c.name, c.is_private, c.is_external, c.is_archived)
        for c in listed.values()
    ]
    cap = settings.knowledge_source_follow_max_channels
    # Read after the lookups, so a failed resolution keeps the statuses they set.
    offered = {cid: e for cid, e in t.entries.items() if e["origin"] == slack_follow.PROPOSE}
    if item is not None:
        follow = slack_follow.FollowItem.of(item)
        explicit = frozenset(t.items) | slack_follow.holding(offered)
        for c in listing:
            if c.channel_id not in explicit and not slack_follow.matches(c.name, follow):
                source_unread.note(
                    "excluded",
                    slack_domain.channel_prefix(t.auth.team_id, c.channel_id),
                    item_key=f"channel:{c.channel_id}",
                    rule_id="follow_exclude",
                )
        held = {
            cid: e
            for cid, e in t.entries.items()
            if e["follow"] in slack_domain.FOLLOW_STATES and e["origin"] != slack_follow.PROPOSE
        }
        # The follow item's reads keep their places, a lower limit included; the reads of
        # offers, those a lower limit left out included, take theirs from the rest before
        # the follow item's waiting channels, and `propose` leaves out those it has none for.
        reads = sum(e["follow"] == "reading" for e in held.values())
        offer_reads = slack_follow.read_offer_places(offered, listing, t.confirmed, digest)
        res = slack_follow.resolve(
            listing if digest else None,
            held,
            follow=follow,
            explicit=explicit,
            claimed=claimed or frozenset(),
            cap=max(cap - offer_reads, min(cap, reads)),
            notice_sha256=digest,
            private_allowed=t.private,
            looked_up=looked_up,
            confirmed=t.confirmed,
            now=slack_domain.iso_second(t.now),
        )
        for cid in held.keys() - res.entries.keys():
            del t.entries[cid]
        t.entries.update((cid, dict(e)) for cid, e in res.entries.items())
        reading = res.reading if res.read else slack_follow.still_read(held, listing, follow)
        t.unresolved = t.unresolved or not res.read
        _read_from_entries(t, reading)
        _record_resolution(t, res, follow, digest)
    if offer is not None:
        members = listing if digest else None
        await _propose(t, offer, listing, members, claimed or frozenset(), looked_up, cap, digest)
    return listed


def _read_from_entries(t: _Turn, channels: Iterable[str]) -> None:
    """Read `channels` this turn, each from its entry's `read_from`."""
    for cid in channels:
        t.items[cid] = {"type": "channel", "id": cid, "read_from": t.entries[cid]["read_from"]}


async def _propose(
    t: _Turn,
    offer: dict[str, Any],
    listing: Sequence[slack_follow.Candidate],
    members: Sequence[slack_follow.Candidate] | None,
    claimed: frozenset[str],
    looked_up: Mapping[str, str],
    cap: int,
    notice_sha256: str,
) -> None:
    """Offer the public channels the propose item's patterns match (`slack_follow.propose`)
    and move its offers, into the turn's entries; the offered channels read this turn into
    its items. The workspace's public channels are listed only when the app's own listing
    is complete (`members`), at most every PROPOSE_LIST_EVERY and on a turn a person asked
    for since the last listing; a failed listing offers and drops nothing. How the last
    try went (`propose_read`) is kept until the next try, a due listing that the app's own
    listing kept from running counted as failed. An offer another holder takes (a channel
    item, a followed channel, an older source's channel, offered there or not) is
    dropped, and the copies of a channel read from an offer that an older source takes
    are retired. The follow limit's places go to the follow item's read channels first,
    then to the channels read from offers, those a lower limit left out included, then to
    the follow item's waiting ones; offers and the reads their confirmations start take
    what is left, and a lower limit leaves read offers out (`follow_capped`) before the
    follow item's."""
    state = t.result.kind_state
    rules = slack_follow.FollowItem.of(offer)
    public: list[slack_follow.Candidate] | None = None
    due = _listing_due(t)
    if due and members is None:
        state["propose_read"] = "failed"  # left unstamped: the next turn tries again
    elif due:
        # Full precision, as a person's request is stamped: a request made within the
        # same second as the turn began asks for no second listing.
        state["propose_tried_at"] = t.now.isoformat(timespec="microseconds")
        public = await _public_listing(t)
        state["propose_read"] = "ok" if public is not None else "failed"
    offered = {cid: e for cid, e in t.entries.items() if e["origin"] == slack_follow.PROPOSE}
    others = {cid: e for cid, e in t.entries.items() if e["origin"] != slack_follow.PROPOSE}
    held = claimed | frozenset(t.items) | slack_follow.holding(others)
    places = sum(e["follow"] in ("reading", "pending_notice") for e in others.values())
    prop = slack_follow.propose(
        public,
        members,
        offered,
        rules=rules,
        held=held,
        room=cap - places,
        notice_sha256=notice_sha256,
        looked_up=looked_up,
        confirmed=t.confirmed,
        now=slack_domain.iso_second(t.now),
    )
    for cid in offered.keys() - prop.entries.keys():
        del t.entries[cid]
    t.entries.update((cid, dict(e)) for cid, e in prop.entries.items())
    _read_from_entries(
        t, prop.reading if prop.read else slack_follow.still_read(offered, listing, rules)
    )
    if not prop.read:
        t.unresolved = True
        return
    if public is not None:
        state["propose_listed_at"] = slack_domain.iso_second(t.now)
        state["propose_skipped_count"] = prop.capped_count
    counts = Counter(
        "awaiting_place" if slack_follow.waits_for_a_place(e) else e["follow"]
        for e in prop.entries.values()
    )
    state["propose_count"] = counts["proposed"]
    log.info(
        "slack source %s/%s: proposals: %d proposed (%d new), %d awaiting the app, "
        "%d awaiting a place, %d reading, %d read and past the limit, %d capped, %d retired",
        t.src.namespace,
        t.src.name,
        counts["proposed"],
        len(prop.proposed),
        counts["awaiting_member"],
        counts["awaiting_place"],
        counts["reading"],
        counts["follow_capped"],
        prop.capped_count,
        len(prop.retire),
    )


def _listing_due(t: _Turn) -> bool:
    """Whether the propose item lists the workspace's public channels this turn: none was
    tried yet, the last try, complete or not, is PROPOSE_LIST_EVERY old, or a person asked
    for a turn since it. A listing that failed or ran past its pages is not tried again
    on every turn."""
    last = t.propose_tried_at
    if last is None or t.now - last >= slack_follow.PROPOSE_LIST_EVERY:
        return True
    return t.asked_at is not None and t.asked_at > last


async def _public_listing(t: _Turn) -> list[slack_follow.Candidate] | None:
    """The workspace's public channels, archived ones left out, from at most
    PROPOSE_CHANNEL_PAGES pages; None when the listing failed or did not end there. A
    rate limit and a refused token end the turn as the channel check's would."""
    found: list[slack_follow.Candidate] = []
    cursor = ""
    try:
        for _ in range(slack_follow.PROPOSE_CHANNEL_PAGES):
            page, cursor = await slack.public_channels(t.token, cursor=cursor)
            found += (
                slack_follow.Candidate(c.id, c.name, c.is_private, c.is_external, c.is_archived)
                for c in page
            )
            if not cursor:
                return found
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError as e:
        log.warning(
            "slack source %s/%s: public channel listing failed: %s",
            t.src.namespace,
            t.src.name,
            type(e).__name__,
        )
        return None
    log.warning(
        "slack source %s/%s: public channel listing past %d pages",
        t.src.namespace,
        t.src.name,
        slack_follow.PROPOSE_CHANNEL_PAGES,
    )
    return None


def _record_resolution(
    t: _Turn, res: slack_follow.Resolution, follow: slack_follow.FollowItem, notice_sha256: str
) -> None:
    """The follow item's state keys: how the listing ended, and after a complete one when
    it was resolved, the names past the follow limit, and how many channels wait for their
    notice with the one waiting longest (`slack_follow.pending_summary`, by its waiting
    time alone for a source of private channels), for a reader of the sync state alone;
    `confirm_channels` writes the last two again. A failed read keeps the ones stored. The
    answers, which build the notice, count the waiting channels themselves
    (`slack_sources.follow_answer`), so a notice changed since shows at once."""
    state = t.result.kind_state
    state["follow_read"] = "ok" if res.read else "failed"
    if not res.read:
        return  # `_resolve_follow` logged why
    waiting, oldest = slack_follow.pending_summary(
        res.entries, t.confirmed, follow, notice_sha256, named=not t.private
    )
    state["follow_resolved_at"] = slack_domain.iso_second(t.now)
    state["follow_skipped"] = list(res.capped)
    state["follow_skipped_count"] = res.capped_count
    state["follow_pending_count"] = waiting
    state["follow_pending_oldest"] = oldest
    log.info(
        "slack source %s/%s: follow resolved: %d reading (%d read again), %d pending (%d new), "
        "%d capped, %d overlap, %d retired, %d renamed",
        t.src.namespace,
        t.src.name,
        len(res.reading),
        len(res.restore),
        waiting,
        len(res.pending),
        res.capped_count,
        len(res.overlap),
        len(res.retire),
        len(res.renamed),
    )


async def _look_up_missing(t: _Turn, listed: Mapping[str, slack.ChannelInfo]) -> dict[str, str]:
    """Each followed channel whose copies the source holds (`holds_copies`) that the
    listing, complete or cut short, missed: the app left it (`_Turn.left`), it turned
    private, shared or was deleted (its entry's status set as the channel check sets it,
    so the privacy removal takes its copies), or nothing settled it. One a lookup already
    stopped answers as it did. At most FOLLOW_LOOKUPS others are asked, in id order from
    after the last one asked, so a listing that keeps missing more of them than that
    cannot keep the later ones from ever being asked; the rest are unsettled. A channel
    whose copies are not held is counted missing by a complete listing alone, with no
    lookup."""
    answers: dict[str, str] = {}
    missing = []
    for cid, entry in t.entries.items():
        if not slack_follow.holds_copies(entry) or cid in listed:
            continue
        if entry["status"] in slack_domain.STOPPED:
            gone = entry["status"] in slack_domain.REMOVAL_CAUSE
            answers[cid] = slack_follow.GONE if gone else slack_follow.NOT_IN_CHANNEL
        else:
            missing.append(cid)
    missing.sort()
    after = bisect.bisect_right(missing, t.lookup_cursor)
    asked = (missing[after:] + missing[:after])[:FOLLOW_LOOKUPS]
    at = slack_domain.iso_second(t.now)
    for cid in asked:
        try:
            status, name = await _status_of(t, cid, None)
        except slack.VendorError as e:
            _raise_unless_channel(e)
            status, name = None, ""
        if status == "not_in_channel":
            answers[cid] = slack_follow.NOT_IN_CHANNEL
            t.left.add(cid)
        elif status in slack_domain.REMOVAL_CAUSE:
            t.entries[cid] = slack_domain.checked_entry(t.entries[cid], status, name, at)
            answers[cid] = slack_follow.GONE
        else:
            answers[cid] = slack_follow.UNREAD
    if asked:
        t.result.kind_state["follow_lookup_cursor"] = asked[-1]
    return answers


async def _claimed_by_older(t: _Turn) -> frozenset[str] | None:
    """The channels the namespace's other active Slack sources of the workspace, added
    before this one, hold: their channel items, the channels their follow items follow and
    the ones their propose items offer, read or not, so one channel is offered once. None
    when they could not be read, so no channel is followed or offered on a guess."""
    try:
        with sequential_reads():
            older = [
                s for s in await store.list_sources(t.src.org, t.src.namespace) if _older(s, t.src)
            ]
            states = (
                await store.read_states(
                    t.src.org, t.src.namespace, {s.name: s.source_id for s in older}
                )
                if older
                else {}
            )
    except Exception as e:  # noqa: BLE001 — an unread source list follows no new channel this turn
        log.warning(
            "slack source %s/%s: older sources unread: %s",
            t.src.namespace,
            t.src.name,
            type(e).__name__,
        )
        return None
    held: set[str] = set()
    for s in older:
        detail = json_object((states.get(s.name) or {}).get("detail", ""))
        if slack_sources.config_of(s, detail).get("team_id") != t.auth.team_id:
            continue
        held.update(i["id"] for i in channel_items(s.items))
        raw = detail.get("slack_channels")
        entries = raw if isinstance(raw, dict) else {}
        held.update(
            cid
            for cid, e in entries.items()
            if isinstance(e, dict) and e.get("follow") in slack_follow.CLAIMED_STATES
        )
    return frozenset(held)


def _older(other: KnowledgeSource, src: KnowledgeSource) -> bool:
    """Whether `other` is another Slack source added before `src` (then by name)."""
    if other.kind != "slack" or other.source_id == src.source_id:
        return False
    first = datetime.min.replace(tzinfo=UTC)
    added = as_aware_utc(other.created_at) or first, as_aware_utc(src.created_at) or first
    return (added[0], other.name) < (added[1], src.name)


async def _notice_sha256(t: _Turn) -> str:
    """The SHA-256 of the notice a followed channel's confirmation must name, as
    `confirm_channels` hashes it; '' when the notice could not be built."""
    notice = await slack_sources.follow_notice(
        t.src, t.gate.controls, int(t.config["backfill_days"])
    )
    return source_notices.notice_sha256(notice)


# ---- stopped and dropped channels -------------------------------------------------------


def _pending_removal(entry: Mapping[str, Any]) -> str:
    """The cause a stopped channel's documents are removed for, '' when none is owed."""
    cause = slack_domain.REMOVAL_CAUSE.get(entry["status"], "")
    return cause if entry["removal"] != "done" else ""


async def _owed_stopped(t: _Turn) -> dict[str, list[str] | None]:
    """Per stopped channel whose removal is pending, the sync's copies whose publication
    to ClickHouse is owed under the Postgres authority; None for one not read."""
    owed: dict[str, list[str] | None] = {}
    for cid, entry in t.entries.items():
        if not _pending_removal(entry):
            continue
        prefix = slack_domain.channel_prefix(t.auth.team_id, cid)
        try:
            owed[cid] = await documents.copies_owed(
                t.src.org, t.ns, prefix, SYNC_WORKER_ACTOR, "", CHANNEL_REMOVALS_PER_TURN
            )
        except Exception as e:  # noqa: BLE001 — an unread list decides nothing; the channel's removal stays pending
            log.warning(
                "slack source %s/%s: unpublished copies of %s unread: %s",
                t.src.namespace,
                t.src.name,
                cid,
                type(e).__name__,
            )
            owed[cid] = None
    return owed


async def _remove_stopped(t: _Turn) -> None:
    """Hand each stopped channel's live documents to removal, unheld first, 500 a turn;
    `removal` is `done` only on a turn that finds none left with the owed list read."""
    for cid, entry in t.entries.items():
        cause = _pending_removal(entry)
        if not cause:
            continue
        prefix = slack_domain.channel_prefix(t.auth.team_id, cid)
        owed = t.owed.get(cid)
        listed = [c["source_uri"] for c in t.all if c["source_uri"].startswith(prefix)]
        listed = [u for u in dict.fromkeys(listed + (owed or [])) if u not in t.deferred]
        uris = await _live(t, cid, listed)
        if uris is None:
            continue
        if uris:
            await _privacy_remove(t, uris[:CHANNEL_REMOVALS_PER_TURN], cause=cause)
        elif owed is not None:
            entry["removal"] = "done"


async def _live(t: _Turn, cid: str, listed: list[str]) -> list[str] | None:
    """Which of `listed` have a live head, unheld first; None when the heads are unread."""
    if not listed:
        return []
    try:
        heads = await document_state.head_facts(t.src.org, t.ns, listed)
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the channel is handed next turn
        log.warning(
            "slack source %s/%s: heads of %s unread: %s",
            t.src.namespace,
            t.src.name,
            cid,
            type(e).__name__,
        )
        return None
    uris = [u for u in listed if (h := heads.get(u)) is not None and not h.deleted]
    uris.sort(key=lambda u: t.held.covers(t.src.name, u))
    return uris


async def _privacy_remove(t: _Turn, uris: list[str], *, cause: str, rule_id: str = "") -> None:
    """Remove `uris` for privacy, each record naming how its cause was decided: a
    message or thread Slack showed deleted by that lookup, a channel's change by the
    scope change, a rule, retention or the opt-out reaction by itself."""
    res = await document_removals.privacy_remove(
        t.src.org,
        t.ns,
        uris,
        cause=cause,
        rule_id=rule_id,
        source=t.src,
        pass_id=t.run.pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=t.held,
        decided=document_removals.decided_for(t.src, MECHANISM_OF_CAUSE[cause]),
    )
    t.result.removed += len(res.removed)
    t.result.deferred += len(res.deferred)
    t.gone.update(res.removed)


async def _flush_removals(t: _Turn) -> None:
    """Hand the turn's found deletions to `privacy_remove`, held ones deferred."""
    pending, t.removals = t.removals, {}
    for (cause, rule_id), uris in pending.items():
        wanted = list(dict.fromkeys(uris))
        for i in range(0, len(wanted), REMOVAL_SLICE):
            await _privacy_remove(t, wanted[i : i + REMOVAL_SLICE], cause=cause, rule_id=rule_id)


def _holds(t: _Turn, cid: str) -> bool:
    """Whether the source still holds a channel's copies: a channel it reads this turn, a
    stopped channel item's, one whose copies wait for the privacy removal, or one its follow
    item reads or left past the follow limit after it was read. A followed channel that
    waits for its notice, stopped, or is an older source's holds none."""
    entry = t.entries.get(cid)
    if cid in t.items:
        return True
    if entry is None:
        return False
    return (
        entry["follow"] == "" or slack_follow.holds_copies(entry) or bool(_pending_removal(entry))
    )


async def _retire_dropped(t: _Turn) -> None:
    """Retire the documents of channels the source no longer holds (restorable, each
    record naming the scope change), held ones left for after the hold's release."""
    if _stop_now(t):
        return
    fresh: KnowledgeSource | None = None
    retiring: list[str] = []
    for copy in t.all:
        uri = copy["source_uri"]
        a = slack_domain.parse_address(uri)
        if a is None or _holds(t, a.channel_id):
            continue
        if t.held.covers(t.src.name, uri):
            continue
        fresh = fresh or await sync.require_current(t.src)
        if any(i["id"] == a.channel_id for i in channel_items(fresh.items)):
            continue
        retiring.append(uri)
    if not retiring:
        return
    retired, bound = await sync.retire_within(
        t.src,
        retiring,
        cause="store_retired",
        decided=document_removals.decided_for(t.src, "scope_change"),
        run=t.run,
    )
    t.result.removed += retired
    if bound:
        t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)


# ---- leg 1 and the walk -----------------------------------------------------------------


def _day_start_at(at: datetime) -> datetime:
    return slack_domain.day_start(slack_domain.utc_day(at))


def _day_end(d: date) -> datetime:
    return slack_domain.day_start(d + timedelta(days=1)) - timedelta(microseconds=1)


def _walk_floor(t: _Turn, cid: str) -> datetime:
    """Where a channel's listings stop: its read floor, or its oldest stored day's start
    after a Read again moved the floor up, so stored copies below it are still followed;
    with retention never below the cut-off's UTC day, the stored threads started before
    it read one parent each (`_live_below`)."""
    oldest = t.oldest_day(cid)
    floor = t.floor(cid)
    lo = min(floor, slack_domain.day_start(oldest)) if oldest is not None else floor
    cutoff = t.cutoff()
    return max(lo, _day_start_at(cutoff)) if cutoff is not None else lo


async def _recent_legs(t: _Turn) -> None:
    """Leg 1 of each readable channel, from the channel cursor, under its phase."""
    phase = t.budget.phase(RECENT_SHARE_LEFT)
    for cid in _rotation(t, t.channel_cursor):
        if _stop_now(t) or phase.exhausted():
            return
        got = await _list_recent(t, cid, phase)
        if got == "stop":
            t.channel_cursor = cid
            return
        t.channel_cursor = _next_channel(t, cid)


async def _list_recent(t: _Turn, cid: str, phase: PassBudget) -> str:
    """List today and the two UTC days before (from the day of `since` less two days):
    `done`, `bound` or `stop`. Days a cut left unlisted go to the walk; `since` moves
    whatever was found, unless the channel failed: it keeps its position, so its next
    turn lists from the same place."""
    entry = t.entries[cid]
    start = utc_now()
    relist = timedelta(seconds=slack_domain.RELIST_S)
    anchor = slack_domain.parse_ts(entry["since"]) or start
    lo = max(_walk_floor(t, cid), _day_start_at(anchor - relist))
    nxt = _day_start_at(start - _SKEW - relist)
    got = await _list_range(t, cid, lo, latest="", phase=phase, defer_from=nxt)
    if got.why == "channel":
        return "bound"
    if not got.done and lo < nxt:
        _hand_to_walk(t, cid, top=nxt)
        if anchor < nxt:
            # The days handed down hold messages newer than `since`: the walk owes them.
            entry["walk_owed"] = entry["walk_owed"] or entry["since"]
    entry["since"] = slack_domain.ts_of(start - _SKEW)
    if got.done:
        _settle_walk_owed(entry)
    # The channel read without its error; its time moves only with a leg that reached the
    # present, since a cut one moved `since` all the same, and not while the walk owes
    # newer messages a cut leg handed it.
    synced = slack_domain.iso_second(start - _SKEW) if got.done and not entry["walk_owed"] else None
    t.result.container(cid, name=t.name(cid), health="ok", synced_through=synced)
    if got.done:
        return "done"
    return "stop" if got.why == "stop" else "bound"


def _settle_walk_owed(entry: dict[str, Any]) -> None:
    """Clear `walk_owed`, the `since` a cut leg 1 handed the walk newer days from, once the
    pending walk went below it or ended: those days are listed."""
    owed, before = entry["walk_owed"], entry["before"]
    if not (owed and before and slack_domain.ts_key(before) > slack_domain.ts_key(owed)):
        entry["walk_owed"] = ""


def _hand_to_walk(t: _Turn, cid: str, *, top: datetime) -> None:
    entry, ts = t.entries[cid], slack_domain.ts_of(top)
    if not entry["before"]:
        _begin_walk(t, cid, ts)
    for key in ("before", "walk_top"):
        entry[key] = max(entry[key], ts, key=slack_domain.ts_key)


def _begin_walk(t: _Turn, cid: str, top: str) -> None:
    """Start a channel's walk down from `top` (a ts), counting its documents afresh; each
    of its given-up items gets one more try."""
    t.entries[cid].update(
        before=top,
        walk_top=top,
        walk_started_at=slack_domain.iso_second(t.now),
        walk_oldest="",
        walk_documents="0",
    )
    t.result.walk_began = True
    sync.grant_retries(
        t.result, lambda file_id, reason: file_id.startswith(f"{cid}/") and reason != "too_large"
    )


def _walk_due(t: _Turn, entry: dict[str, Any]) -> bool:
    walked = parse_iso_aware(entry["walked_at"])
    if walked is None or (t.full_asked is not None and walked < t.full_asked):
        return True
    full_s = float(settings.knowledge_source_sync_full_interval_seconds)
    return (t.now - walked).total_seconds() >= full_s


def _start_walk_if_due(t: _Turn, cid: str) -> None:
    """A walk starts once a day, and again for a full request newer than the pending one;
    it lists every day before today down to the walk floor."""
    entry = t.entries[cid]
    if entry["before"]:
        started = parse_iso_aware(entry["walk_started_at"])
        if t.full_asked is None or (started is not None and started >= t.full_asked):
            return
    elif not _walk_due(t, entry):
        return
    _begin_walk(t, cid, slack_domain.ts_of(_day_start_at(t.now)))


async def _walks(t: _Turn) -> None:
    """The walks due, from the walk cursor, with what is left of the share."""
    order = _rotation(t, t.walk_cursor)
    for cid in order:
        _start_walk_if_due(t, cid)
    for cid in order:
        if not t.entries[cid]["before"] or cid in t.unreadable:
            continue
        if _stop_now(t) or t.budget.exhausted():
            return
        got = await _walk(t, cid)
        t.walk_cursor = _next_channel(t, cid)
        if got == "stop":
            return


async def _walk(t: _Turn, cid: str) -> str:
    """Go on with a channel's walk: `done`, `bound` or `stop`; committed day by day. A
    completed walk records the oldest message Slack returned and counts the stored copies
    below it that it kept."""
    entry = t.entries[cid]
    lo = _walk_floor(t, cid)
    bound = slack_domain.ts_of(lo)
    while slack_domain.ts_key(entry["before"]) > slack_domain.ts_key(bound):
        got = await _list_range(t, cid, lo, latest=entry["before"], phase=t.budget, walk=True)
        if got.done:
            entry["before"] = bound
            break
        if got.why != "pages":
            if got.committed_before:
                entry["before"] = got.committed_before
            return "stop" if got.why == "stop" else "bound"
        # The page bound: go on below the days it completed, or past one day whose
        # messages alone fill every page.
        entry["before"] = got.committed_before or _give_up_day(t, cid, entry["before"], lo)
    if (below := await _live_below(t, cid)) != "done":
        return below
    oldest = entry["walk_oldest"]
    # With nothing returned, every copy of the days the walk listed is below Slack's
    # history; leg 1 lists the days above its top.
    top = slack_domain.parse_ts(oldest or entry["walk_top"])
    entry.update(
        before="",
        walked_at=entry["walk_started_at"] or slack_domain.iso_second(t.now),
        walk_started_at="",
        walk_oldest="",
        walk_top="",
        oldest_seen=oldest,
        beyond_api_window=str(_beyond_count(t, cid, lo, top) if top is not None else 0),
    )
    return "done"


def _beyond_count(t: _Turn, cid: str, lo: datetime, top: datetime) -> int:
    """The channel's stored copies a completed walk kept below the oldest message Slack
    returned (`top`): first message at or after `lo` and before `top`, not handed to
    removal."""
    n = 0
    for a, copy in t.copies_of(cid):
        first = _first_at(copy, a)
        if first is not None and lo <= first < top and copy["source_uri"] not in t.gone:
            n += 1
    return n


async def _live_below(t: _Turn, cid: str) -> str:
    """With retention, the walk's last stage: each stored thread of the channel started
    below the walk's position whose last message is inside retention, newest first, its
    parent read alone (`_check_thread`); the position moves past each, so a cut walk
    resumes below the last. `done`, `bound`, `stop` or `channel`."""
    cutoff = t.cutoff()
    if cutoff is None:
        return "done"
    entry, counted = t.entries[cid], t.result.documents_seen
    for ts, copy in _threads_below(t, cid, entry["before"], cutoff):
        if _stop_now(t):
            return "stop"
        if t.budget.exhausted():
            return "bound"
        if why := await _check_thread(t, cid, ts, copy):
            return why
        entry["before"] = ts
        counted = _walked(t, cid, counted)
    return "done"


def _walked(t: _Turn, cid: str, counted: int) -> int:
    """Count as walked, by the turn and by channel `cid`'s walk (`walk_documents`), what the
    turn saw since its `documents_seen` read `counted`, once the walk's position moved below
    it: no later turn of the walk reads it again, while the next walk lists a day this one
    was cut inside whole. The count to go on from."""
    walked = t.result.documents_seen - counted
    t.result.documents_walked += walked
    raw = t.entries[cid]["walk_documents"]
    t.entries[cid]["walk_documents"] = str((int(raw) if raw.isdecimal() else 0) + walked)
    return t.result.documents_seen


def _threads_below(
    t: _Turn, cid: str, before: str, cutoff: datetime
) -> list[tuple[str, dict[str, str]]]:
    """The channel's stored threads started before `before` whose last message is at or
    after `cutoff`, newest first; one past retention is governance's to remove."""
    found, top = [], slack_domain.ts_key(before)
    for a, copy in t.copies_of(cid):
        if not a.thread_ts or slack_domain.ts_key(a.thread_ts) >= top:
            continue
        uri = copy["source_uri"]
        if (_revision_time(copy) or t.now) < cutoff or copy["file_id"] in t.handled:
            continue
        if uri in t.excluded or uri in t.deferred or uri in t.gone or uri in t.archived:
            continue
        found.append((a.thread_ts, copy))
    return sorted(found, key=lambda p: slack_domain.ts_key(p[0]), reverse=True)


async def _check_thread(t: _Turn, cid: str, ts: str, copy: dict[str, str]) -> str:
    """A stored thread started before the walk's floor: its parent read alone. One gone
    is asked about as any missing thread; one present is handled as listed (an edit, a
    reply added or deleted, the opt-out reaction). '' to go on, else why the walk stops."""
    try:
        page = await slack.history(t.token, cid, oldest=ts, latest=ts, inclusive=True, limit=1)
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
        t.result.fail("failed", sync.client_error(e))
        return ""  # read again at the next walk
    same = [m for m in page.messages if m.get("ts") == ts]
    if not same:
        return await _missing_thread(t, cid, ts, copy["source_uri"])
    if not await _thread(t, cid, same[0]):
        return "stop"
    return "channel" if cid in t.unreadable else ""


def _give_up_day(t: _Turn, cid: str, before: str, lo: datetime) -> str:
    """Give up the day just below `before`, whose messages fill more pages than one
    listing reads (its channel-day would pass MAX_ITEM_MESSAGES too), so the walk goes
    on below it and finishes; answers the walk's position past it."""
    top = slack_domain.parse_ts(before) or lo
    d = slack_domain.utc_day(top - timedelta(microseconds=1))
    sync.give_up({"id": f"{cid}/day/{d.isoformat()}", "modifiedTime": ""}, t.result, "too_large")
    return slack_domain.ts_of(max(slack_domain.day_start(d), lo))


def _parent(m: Mapping[str, Any]) -> bool:
    return bool(m.get("thread_ts")) and m.get("thread_ts") == m.get("ts")


def _unthreaded(m: Mapping[str, Any]) -> bool:
    return not m.get("thread_ts") and slack_domain.readable(m)


@dataclass(slots=True)
class _Range:
    """One listing of a channel's days, newest first, each day completed (written and its
    missing copies asked about) once the listing passed below it."""

    t: _Turn
    cid: str
    lo: datetime
    phase: PassBudget
    defer_from: datetime | None
    # The newest day not yet completed.
    day: date
    seen: set[str] = field(default_factory=set)
    days: dict[date, list[dict[str, Any]]] = field(default_factory=dict)
    # Per day, the ts of the readable thread parents listed.
    parents: dict[date, set[str]] = field(default_factory=dict)
    committed: str = ""
    # A walk's listing: each message, readable or not, may be the oldest Slack returned,
    # and the documents of each day it completes count as walked (`_walked`).
    walk: bool = False
    # What the turn learned of the channel's history, which each listed message adds to.
    window: _Window = field(init=False)
    # The turn's `documents_seen` when the walk last completed a day.
    counted: int = field(init=False)

    def __post_init__(self) -> None:
        self.window = _window(self.t, self.cid)
        self.counted = self.t.result.documents_seen

    def cut(self, why: str) -> _Listed:
        return _Listed(False, why, self.committed)

    async def message(self, m: dict[str, Any]) -> str:
        """Take one listed message: '' to go on, else why the listing stops."""
        ts = str(m.get("ts") or "")
        at = slack_domain.parse_ts(ts)
        if at is None:
            return ""
        self.window.returned(ts)
        if self.walk:
            entry = self.t.entries[self.cid]
            entry["walk_oldest"] = min(entry["walk_oldest"] or ts, ts, key=slack_domain.ts_key)
        d = slack_domain.utc_day(at)
        if d < self.day and (why := await self.complete(d + timedelta(days=1))):
            return why
        if _parent(m):
            self.seen.add(f"{self.cid}/{m['ts']}")
            if m.get("subtype") != "tombstone":
                self.parents.setdefault(d, set()).add(str(m["ts"]))
            if self.phase.exhausted() or _stop_now(self.t):
                return "bound"
            ok = await _thread(self.t, self.cid, m, defer_from=self.defer_from)
            if self.cid in self.t.unreadable:
                return "channel"
            if not ok:
                return "stop"
        elif _unthreaded(m):
            self.days.setdefault(d, []).append(m)
        return ""

    async def complete(self, down_to: date) -> str:
        """Complete every day from the newest open one down to `down_to`."""
        while self.day >= down_to:
            d = self.day
            why = await _complete_day(self, d, self.days.pop(d, []))
            if why:
                return why
            self.committed = slack_domain.ts_of(max(slack_domain.day_start(d), self.lo))
            if self.walk:
                self.counted = _walked(self.t, self.cid, self.counted)
            self.day = d - timedelta(days=1)
        return ""


async def _list_range(
    t: _Turn,
    cid: str,
    lo: datetime,
    *,
    latest: str,
    phase: PassBudget,
    defer_from: datetime | None = None,
    walk: bool = False,
) -> _Listed:
    """List a channel's messages from `lo` to `latest` (now when ''), newest first, at
    most HISTORY_PAGES_PER_CHANNEL pages; each UTC day is completed once the listing
    passed below it. A Slack error other than a rate limit or a refused token ends only
    this channel's legs. `walk`: the walk's listing, which notes the oldest message."""
    top = slack_domain.parse_ts(latest) if latest else None
    head = top - timedelta(microseconds=1) if top is not None else utc_now()
    listing = _Range(t, cid, lo, phase, defer_from, slack_domain.utc_day(head), walk=walk)
    cursor, cursors = "", set()
    for _ in range(HISTORY_PAGES_PER_CHANNEL):
        if phase.exhausted() or _stop_now(t):
            return listing.cut("bound")
        try:
            page = await slack.history(
                t.token, cid, oldest=slack_domain.ts_of(lo), latest=latest, cursor=cursor
            )
        except slack.VendorError as e:
            _raise_unless_channel(e)
            _channel_failed(t, cid, e)
            return listing.cut("channel")
        for m in page.messages:
            if why := await listing.message(m):
                return listing.cut(why)
        cursor = page.next_cursor
        if not cursor:
            if why := await listing.complete(slack_domain.utc_day(lo)):
                return listing.cut(why)
            return _Listed(True, "", slack_domain.ts_of(lo))
        if cursor in cursors:
            return listing.cut("pages")
        cursors.add(cursor)
    return listing.cut("pages")


def _in_span(prior: dict[str, str], at: datetime) -> bool:
    """Whether a message time falls inside a stored day's span of messages."""
    first = parse_iso_aware(prior.get("first_message_at"))
    last = slack_domain.parse_ts(prior.get("last_message_ts") or "")
    return first is not None and last is not None and first <= at <= last


def _day_messages(
    t: _Turn, cid: str, messages: list[dict[str, Any]], prior: dict[str, str] | None
) -> list[dict[str, Any]]:
    """A day's messages a write may hold, oldest first: those at or after the read floor,
    and below it those inside a stored day's span (below the floor a stored copy is
    followed, nothing is added)."""
    floor = t.floor(cid)
    kept = []
    for m in messages:
        at = slack_domain.parse_ts(str(m.get("ts") or ""))
        if at is not None and (at >= floor or (prior is not None and _in_span(prior, at))):
            kept.append(m)
    return sorted(kept, key=lambda m: slack_domain.ts_key(str(m["ts"])))


async def _complete_day(listing: _Range, d: date, messages: list[dict[str, Any]]) -> str:
    """Write a day's channel-day item, then ask about its stored copies the listing did
    not show. '' when done, else why the listing stops."""
    t, cid = listing.t, listing.cid
    fid = f"{cid}/day/{d.isoformat()}"
    prior = t.stored.get(fid)
    kept = _day_messages(t, cid, messages, prior)
    if kept:
        listing.seen.add(fid)
        parents = listing.parents.get(d, set())
        ok = await _day_item(t, cid, d, kept, prior, listing.defer_from, parents)
        if cid in t.unreadable:
            return "channel"
        if not ok:
            return "stop"
    return await _missing(t, cid, d, listing)


# ---- threads ----------------------------------------------------------------------------


def _edited_after(message: Mapping[str, Any], prior: Mapping[str, str] | None) -> bool:
    """Whether a message was edited after the stored copy was read."""
    edited = message.get("edited")
    raw = str(edited.get("ts") or "") if isinstance(edited, Mapping) else ""
    at = slack_domain.parse_ts(raw)
    read = parse_iso_aware(prior.get("read_at", "")) if prior else None
    return at is not None and (read is None or at > read)


def _written_lately(t: _Turn, prior: dict[str, str]) -> bool:
    read = parse_iso_aware(prior.get("read_at", ""))
    return read is not None and (t.now - read).total_seconds() < REWRITE_MIN_S


def _count(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def stored_of(metadata: Mapping[str, Any]) -> dict[str, str]:
    """What `thread_behind` compares of a copy, from the metadata its write stored, as
    `store.every_copy` reads it back: a count the metadata lacks reads "0"."""
    return {
        "read_at": str(metadata.get("read_at") or ""),
        "reply_count": str(metadata.get("source_reply_count") or 0),
        "message_count": str(metadata.get("source_message_count") or 0),
    }


def thread_behind(
    parent: Mapping[str, Any], prior: Mapping[str, str]
) -> Literal["", "grew", "changed"]:
    """How the stored copy `prior` (its `reply_count`, `message_count` and `read_at`)
    trails the thread its live `parent` heads: `changed` when the parent was edited after
    the copy was read, became a tombstone the copy still holds, or the thread lost
    replies; `grew` when it only gained replies; '' when neither. A count the copy lacks
    reads 0, and a copy without `read_at` reads every edit as later. A turn fetches the
    thread again on either (`_thread`), and a fresh read reads either as changed."""
    replies = _count(parent.get("reply_count"))
    stored = _count(prior.get("reply_count"))
    tomb = parent.get("subtype") == "tombstone" and _count(prior.get("message_count")) > replies
    if _edited_after(parent, prior) or tomb:
        return "changed"
    if replies > stored:
        return "grew"
    return "changed" if replies != stored else ""


def _thread_item(t: _Turn, cid: str, ts: str, last: str) -> dict[str, Any]:
    """A thread's listing item: its revision is its newest reply's time."""
    at = slack_domain.parse_ts(ts) or t.now
    return {
        "id": f"{cid}/{ts}",
        "name": slack_domain.thread_title(t.name(cid), at),
        "modifiedTime": sync.stamp_of(slack_domain.parse_ts(last) or at),
        "webViewLink": slack_domain.permalink(t.auth.url, cid, ts),
    }


async def _thread(
    t: _Turn, cid: str, parent: Mapping[str, Any], *, defer_from: datetime | None = None
) -> bool:
    """A listed thread parent: removed when its first message carries the opt-out
    reaction; else fetched and written when new, its replies changed, it was edited
    after the copy was read, or it became a tombstone, unless the gate keeps it out on
    its listing (`sync_item(meta=…)`); False when the turn must stop listing."""
    ts = str(parent["ts"])
    at = slack_domain.parse_ts(ts)
    uri = t.uri(slack_domain.thread_address(t.auth.team_id, cid, ts))
    prior = t.stored.get(f"{cid}/{ts}")
    if at is None or uri in t.deferred or (at < t.floor(cid) and prior is None):
        return True
    f = _thread_item(
        t, cid, ts, max(ts, str(parent.get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    if f["id"] in t.handled:
        return True
    t.handled.add(f["id"])
    t.result.documents_seen += 1
    if t.optout and t.optout in slack_domain.reaction_names(parent):
        if prior is not None:
            t.remove(uri, cause="optout")  # a person's request: at once, never coalesced
        t.result.skipped += 1
        return True
    if _left_out_unchanged(t, f, uri, prior, at):
        _count_bot_thread(t)  # left out at this revision before: no person replied since
        return True
    behind = thread_behind(parent, prior) if prior is not None else ""
    if (
        behind == "grew"
        and defer_from is not None
        and at >= defer_from
        and _written_lately(t, prior or {})
    ):
        t.result.skipped += 1  # it only grew, and was written within the hour
        t.waiting.add(f["id"])
        return True
    refetch = bool(behind)
    # Only a thread `sync_item` fetches is worth a name lookup.
    fetching = not _skipped_unchanged(prior, f, uri, refetch=refetch)
    try:
        got = await _listing_meta(t, cid, parent, f, uri, fetching=fetching)
    except ParticipantsUnreadable:
        sync.wait(
            f, t.result, "participants_unreadable", "users.info or conversations.replies failed"
        )
        return True
    if got is None:
        return True  # the channel's error: its listing stops on `t.unreadable`
    meta, read = got
    fetch = functools.partial(
        _fetch_thread, t, cid, f, uri, prior, reactions=meta.reactions, read=read
    )
    return await sync.sync_item(
        t.src,
        f,
        uri,
        prior,
        t.run,
        t.result,
        fetch,
        refetch=refetch,
        address_prefix=ADDRESS_PREFIX,
        meta=meta,
    )


def _skipped_unchanged(
    prior: dict[str, str] | None, f: dict[str, Any], uri: str, *, refetch: bool
) -> bool:
    """`sync_item`'s own unchanged test: a copy at this revision and address, not fetched
    again, is skipped with nothing written."""
    return sync.unchanged_copy(prior, f["modifiedTime"], uri, refetch=refetch)


# A thread's replies as one read of them answered, and when.
_Read = tuple[list[dict[str, Any]], datetime]


async def _listing_meta(
    t: _Turn, cid: str, parent: Mapping[str, Any], f: dict[str, Any], uri: str, *, fetching: bool
) -> tuple[ItemMeta, _Read | None] | None:
    """What the gate judges a listed thread by: its listing, with the names of the
    members it names for a thread `sync_item` will fetch (a failed lookup raises only
    when a rule compares names), and every author once its replies are read when a rule
    needs repliers the listing left out. ParticipantsUnreadable when either read fails;
    None when the replies read failed on the channel itself (its legs end)."""
    strict = _rules_need_names(t)
    people = (
        await t.users.resolve(slack_domain.listed_ids(parent), strict=strict) if fetching else {}
    )
    meta = slack_domain.listing_meta(
        parent,
        item_id=str(f["id"]),
        address=uri,
        title=str(f["name"]),
        channel_id=cid,
        channel_name=t.name(cid),
        people=people,
    )
    if not fetching or not _needs_participants(t, meta):
        return meta, None
    read_at = utc_now()
    try:
        messages = await _all_replies(t, cid, meta.thread_ts)
    except (slack.ThreadNotFound, slack.TooLarge):
        return meta, None  # the fetch answers it as any thread gone or too large
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return None
        raise ParticipantsUnreadable(sync.client_error(e)) from e
    t.fetched.add(str(f["id"]))
    people = await t.users.resolve(slack_domain.mentioned(messages), strict=strict)
    return slack_domain.with_authors(meta, messages, people), (messages, read_at)


def _rules_need_names(t: _Turn) -> bool:
    """Whether a rule compares what a failed name lookup would leave out: a title rule
    (a mention in the first line reads as the member's name) or a participant rule by
    email or name."""
    rules = t.gate.rules
    if rules is None:
        return False
    return any(r.kind == "title_contains" for r in rules.rules) or bool(
        slack_domain.rule_scopes(rules.rules)
    )


def _needs_participants(t: _Turn, meta: ItemMeta) -> bool:
    """Whether a rule cannot judge a thread on its listing alone: some replier is not
    listed, no rule matches as it is, and one needs the full list."""
    rules = t.gate.rules
    return (
        rules is not None
        and not meta.participants_known
        and not rules.excludes(meta)
        and bool(rules.unchecked(meta))
    )


async def _all_replies(t: _Turn, cid: str, ts: str) -> list[dict[str, Any]]:
    """A thread's parent and replies, every page; TooLarge past MAX_ITEM_MESSAGES."""
    found: list[dict[str, Any]] = []
    cursor = ""
    while True:
        page = await slack.replies(t.token, cid, ts, cursor=cursor)
        found += page.messages
        if len(found) > MAX_ITEM_MESSAGES:
            raise slack.TooLarge(f"conversations.replies: over {MAX_ITEM_MESSAGES} messages")
        cursor = page.next_cursor
        if not cursor:
            return found


async def _thread_gone(token: str, cid: str, ts: str) -> Literal["absent", "tombstone"] | None:
    """The second answer a deletion needs: `absent` when the parent is not in its channel's
    history (or the channel is gone), `tombstone` when Slack shows it deleted; None when
    Slack does not say so. A rate limit and a refused token raise."""
    try:
        page = await slack.history(token, cid, oldest=ts, latest=ts, inclusive=True, limit=1)
    except slack.ChannelNotFound:
        return "absent"
    except slack.VendorError as e:
        _raise_unless_channel(e)
        return None
    same = [m for m in page.messages if m.get("ts") == ts]
    if not same:
        return "absent"
    return "tombstone" if same[0].get("subtype") == "tombstone" else None


async def thread_removed(token: str, cid: str, ts: str) -> bool:
    """Whether a thread Slack answers as not found is removed on the evidence a turn
    removes its copy on: Slack shows its parent deleted, or its channel's history lacks the
    parent and returns an older message (`_remove_absent`). False for a thread that may be
    below the oldest history Slack returns, and for a channel's error. A rate limit and a
    refused token raise."""
    gone = await _thread_gone(token, cid, ts)
    if gone != "absent":
        return gone == "tombstone"
    try:
        older = await _older_history(token, cid, ts)
    except slack.VendorError as e:
        _raise_unless_channel(e)
        return False
    k = slack_domain.ts_key(ts)
    return any((-1, -1) < slack_domain.ts_key(str(m.get("ts") or "")) < k for m in older)


async def _fetch_thread(
    t: _Turn,
    cid: str,
    f: dict[str, Any],
    uri: str,
    prior: dict[str, str] | None,
    *,
    reactions: tuple[str, ...] = (),
    read: _Read | None = None,
) -> str:
    """Read and write one thread, as `sync.sync_item` expects; `read` the replies a rule
    check already read."""
    if read is not None:
        messages, read_at = read
        return await _write_thread(t, cid, f, uri, prior, messages, read_at, reactions)
    ts = str(f["id"]).split("/", 1)[1]
    read_at = utc_now()
    try:
        messages = await _all_replies(t, cid, ts)
    except slack.ThreadNotFound:
        if prior is not None and (gone := await _thread_gone(t.token, cid, ts)):
            t.remove(uri, cause="store_deleted", shown=gone == "tombstone")
            return "unchanged"
        return "skipped"
    except slack.TooLarge:
        return sync.give_up(f, t.result, "too_large")
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "skipped"
        return sync.wait(f, t.result, sync.vendor_reason(e), sync.client_error(e))
    t.fetched.add(str(f["id"]))
    return await _write_thread(t, cid, f, uri, prior, messages, read_at, reactions)


async def _write_thread(
    t: _Turn,
    cid: str,
    f: dict[str, Any],
    uri: str,
    prior: dict[str, str] | None,
    messages: list[dict[str, Any]],
    read_at: datetime,
    reactions: tuple[str, ...],
) -> str:
    ts = str(f["id"]).split("/", 1)[1]
    cutoff = await _rewrite_cutoff(t, uri)
    rendered = await _render(t, cid, messages, "slack_thread", ts, cutoff=cutoff)
    if rendered is None:
        if prior is not None:
            cause, rule_id = _empty_cause(t, messages, cutoff)
            t.remove(uri, cause=cause, rule_id=rule_id, shown=True)
        return "unchanged"
    if _bot_only(t, cid, messages, rendered):
        _leave_out_bot_thread(t, f, uri, stored=prior is not None, cutoff=cutoff)
        return "unchanged"
    replies = _reply_count(messages)
    return await _write(
        t,
        f,
        uri,
        rendered,
        prior,
        read_at=read_at,
        reply_count=replies,
        reactions=reactions,
        cutoff=cutoff,
    )


def _bot_only(
    t: _Turn, cid: str, messages: Sequence[Mapping[str, Any]], rendered: Rendered
) -> bool:
    """Whether the source's bot thread rule leaves a thread of channel `cid` out: every
    turn of its render, the messages its copy would hold, is a bot's
    (`slack_domain.bot_written`), and the rule keeps neither the channel, by its id or its
    current name (`_Turn.channel_name`), nor an author of its `messages`
    (`BotThreads.keeps`)."""
    keeps = t.bot_threads.keeps(cid, t.channel_name(cid), messages)
    return not keeps and slack_domain.bot_written(rendered)


def _leave_out_bot_thread(
    t: _Turn, f: Mapping[str, Any], uri: str, *, stored: bool, cutoff: datetime | None
) -> None:
    """Leave the thread `f` out under the bot thread rule: counted (`_count_bot_thread`),
    kept at its revision (`BOT_THREADS_SEEN`), `uncut` when it started before the retention
    cut-off and its render cut nothing (`cutoff` None: a legal hold keeps it as it is), and
    a `stored` copy removed as one the excluded authors emptied (`excluded_author`, with
    `slack_domain.BOT_THREAD_MARK`)."""
    _count_bot_thread(t)
    item = str(f["id"])
    at = slack_domain.parse_ts(item.partition("/")[2])
    uncut = cutoff is None and at is not None and _before_cut(t, at)
    t.bot_left_out[item] = _LeftOut(str(f["modifiedTime"]), uncut=uncut)
    if stored:
        t.remove(uri, cause="excluded_author", rule_id=slack_domain.BOT_THREAD_MARK)


def _left_out_unchanged(
    t: _Turn, f: Mapping[str, Any], uri: str, prior: Mapping[str, str] | None, at: datetime
) -> bool:
    """Whether the listed thread `f`, started at `at`, with no copy stored, was left out at
    this revision before (`BOT_THREADS_SEEN`), so no person wrote in it since. A thread
    started before the retention cut-off that a legal hold covers is read again, since the
    hold keeps its older messages from the cut, unless the rule judged it with them
    (`_LeftOut.uncut`); a listing at another revision, of a stored copy, of such a held
    thread judged with the cut, or of a thread whose channel the rule now keeps (a channel
    renamed to a kept prefix) drops the entry."""
    item = str(f["id"])
    entry = t.bot_left_out.get(item)
    if entry is None:
        return False
    cid = item.partition("/")[0]
    hold_lifts_cut = _before_cut(t, at) and bool(t.held.covers(t.src.name, uri))
    if (
        prior is None
        and entry.revision == f["modifiedTime"]
        and (entry.uncut or not hold_lifts_cut)
        and not t.bot_threads.keeps_channel(cid, t.channel_name(cid))
    ):
        return True
    del t.bot_left_out[item]
    return False


def _before_cut(t: _Turn, at: datetime) -> bool:
    """Whether a thread started at `at` began before the retention cut-off, so the cut
    leaves its first messages out of its copy unless a legal hold keeps them."""
    cut = t.cutoff()
    return cut is not None and at < cut


def _count_bot_thread(t: _Turn) -> None:
    """A thread the bot thread rule left out: skipped, and in `BOT_THREADS_LEFT_OUT`."""
    t.result.skipped += 1
    t.result.kind_state[BOT_THREADS_LEFT_OUT] += 1


def _reply_count(messages: Sequence[Mapping[str, Any]]) -> int:
    return _count(messages[0].get("reply_count")) or max(len(messages) - 1, 0)


async def _rewrite_cutoff(t: _Turn, uri: str) -> datetime | None:
    """The retention cut-off a thread's write leaves its older messages out by; None
    without retention, or while a legal hold keeps the thread as it is: by the turn's own
    set with no read, else, for a thread that started before the cut-off, by a read of
    the holds by address beside the write of a sync turn and beside the judgement of an
    archive import (`legal_holds.held_now`: its address, this source, or a source name of
    its head), as the governance pass tests it. An address whose start does not parse is
    read for. HoldsUnreadable when that read fails."""
    if not t.gate.controls.rewrites_threads(t.src.kind) or t.held.covers(t.src.name, uri):
        return None
    cut = t.cutoff()
    a = slack_domain.parse_address(uri)
    at = slack_domain.parse_ts(a.thread_ts) if a is not None and a.thread_ts else None
    if cut is None or (at is not None and at >= cut):
        return cut  # no message of the thread is older than the cut-off
    # Read here, beside a sync turn's write or an archive import's judgement: the turn's
    # own set was read at its gate.
    now, covered = await legal_holds.held_now(t.src.org, t.ns, [uri])
    if covered or now.covers(t.src.name, uri):
        return None
    return cut


def _within[M: Mapping[str, Any]](messages: Sequence[M], cutoff: datetime | None) -> Sequence[M]:
    """A thread's messages at or after `cutoff`, all of them without one; one whose time
    does not parse stays for the render to judge."""
    if cutoff is None:
        return messages
    return [
        m
        for m in messages
        if (at := slack_domain.parse_ts(str(m.get("ts") or ""))) is None or at >= cutoff
    ]


def _empty_cause(
    t: _Turn, messages: list[dict[str, Any]], cutoff: datetime | None
) -> tuple[str, str]:
    """Why a thread with no message left to write is removed, and the removal's rule id:
    deleted at the store when none is written; an author the source leaves out wrote every
    message retention keeps (`excluded_author`, with the entries that left them out,
    `slack_domain.excluded_by`); else every message is past retention, the opt-out
    reaction on its first message ahead of retention."""
    if not slack_domain.shape(messages)[0]:
        return "store_deleted", ""
    kept = _within(messages, cutoff)
    if slack_domain.shape(kept)[0]:  # `_render` left out every message it kept
        return "excluded_author", slack_domain.excluded_by(kept, t.exclude_authors)
    if t.optout and t.optout in slack_domain.reaction_names(messages[0]):
        return "optout", ""
    return "retention", ""


async def _render(
    t: _Turn,
    cid: str,
    messages: Sequence[Mapping[str, Any]],
    item_type: str,
    thread_ts: str,
    *,
    cutoff: datetime | None = None,
    strict: bool = False,
) -> Rendered | None:
    """`messages` from the retention `cutoff` on as a document, without those of the
    authors the source excludes (`slack_domain.excluded_author`); a thread's author is the
    writer of its parent, `messages[0]`, whether the cut kept it or not, and a thread an
    excluded author started keeps the replies others wrote. With `strict` a failed lookup
    of a member the document shows raises ParticipantsUnreadable instead of showing an id."""
    kept = _within(messages, cutoff)
    excluded = t.exclude_authors
    drop = functools.partial(slack_domain.excluded_author, entries=excluded) if excluded else None
    ids = slack_domain.mentioned(kept)
    if strict and drop is not None:
        # An excluded author's words are never written, so their lookup may fail.
        shown = slack_domain.mentioned([m for m in kept if not drop(m)])
        people = await t.users.resolve(shown, strict=True) | await t.users.resolve(ids - shown)
    else:
        people = await t.users.resolve(ids, strict=strict)
    rendered = slack_domain.render(
        kept,
        item_type=item_type,
        channel_id=cid,
        channel_name=t.name(cid),
        team_url=t.auth.url,
        thread_ts=thread_ts,
        people=people,
        drop=drop,
        starter=messages[0] if thread_ts and messages else None,
    )
    if rendered is not None:
        _count_rendered(t.result.kind_state, rendered)
    return rendered


def _count_rendered(state: dict[str, Any], rendered: Rendered) -> None:
    """Add a render's rich messages and skipped block types to the turn's figures, at
    most `SKIPPED_TYPES_KEPT` types."""
    state[RENDERED_RICH] += rendered.rich_messages
    skipped: dict[str, int] = state[SKIPPED_BLOCK_TYPES]
    for kind, n in rendered.skipped_block_types.items():
        if kind in skipped or len(skipped) < SKIPPED_TYPES_KEPT:
            skipped[kind] = skipped.get(kind, 0) + n


# ---- channel-days -----------------------------------------------------------------------


def _lost(
    prior: dict[str, str], messages: list[dict[str, Any]], moved: frozenset[str] = frozenset()
) -> bool:
    """Whether writing `messages` over the stored copy drops what it held."""
    message_ts, newest_edit = slack_domain.shape(messages)
    return slack_domain.lost_content(
        prior_count=_count(prior["message_count"]),
        prior_last_ts=prior["last_message_ts"],
        prior_read_at=prior["read_at"],
        message_ts=message_ts,
        newest_edit=newest_edit,
        moved=moved,
    )


def _shrunk(prior: dict[str, str], messages: list[dict[str, Any]]) -> bool:
    """Whether fewer stored messages are listed than the copy holds."""
    last = slack_domain.parse_ts(prior["last_message_ts"])
    if last is None:
        return False
    listed = [slack_domain.parse_ts(ts) for ts in slack_domain.shape(messages)[0]]
    kept = sum(1 for at in listed if at is not None and at <= last)
    return kept < _count(prior["message_count"])


def _hash(f: dict[str, Any], rendered: Rendered) -> str:
    return slack_domain.text_sha256(str(f["name"]), rendered.text)


async def _day_item(
    t: _Turn,
    cid: str,
    d: date,
    messages: list[dict[str, Any]],
    prior: dict[str, str] | None,
    defer_from: datetime | None,
    parents: set[str],
) -> bool:
    """A day's unthreaded messages as its channel-day document, less each message the
    opt-out reaction or a rule drops; a stored copy whose first message is older than all
    Slack returned is written again only to leave out a later message, or on Slack's word
    that older history exists (`_day_held`). False when the turn must stop listing."""
    uri = t.uri(slack_domain.day_address(t.auth.team_id, cid, d))
    fid = f"{cid}/day/{d.isoformat()}"
    if uri in t.deferred or fid in t.handled:
        return True
    t.handled.add(fid)
    t.result.documents_seen += 1
    f = _day_file(t, cid, d, messages)
    if len(messages) > MAX_ITEM_MESSAGES:
        sync.give_up(f, t.result, "too_large")
        return True
    got = await _kept_messages(t, cid, f, uri, messages, prior)
    if got is None:
        return True
    day, kept, drops = got
    f = _day_file(t, cid, d, kept)
    key = slack_domain.listing_sha256(f["name"], kept)
    if (
        prior is not None
        and prior["listing_sha256"] == key
        and not prior.get("boilerplate_refetch")
    ):
        return True  # the same messages: no name lookup, no render
    if prior is not None and await _day_held(t, cid, uri, _day_first_ts(prior, d), kept, parents):
        return True  # its older messages may be past Slack's history: written on none
    if prior is not None and await _waits(t, uri, d, kept, prior, defer_from, parents):
        t.result.skipped += 1
        return True
    rendered = await _render(t, cid, kept, "slack_channel_day", "")
    if rendered is None:
        if prior is not None and slack_domain.shape(kept)[0]:  # it left out every one it kept
            excluded = slack_domain.excluded_by(kept, t.exclude_authors)
            t.remove(uri, cause="excluded_author", rule_id=excluded)
        return True
    listing = "" if slack_domain.mentioned(kept) & t.users.failed else key
    write = functools.partial(
        _write, t, f, uri, rendered, prior, read_at=t.now, listing_sha256=listing
    )
    # The key differs from the stored one here: an unchanged text is written again to
    # store it, or every listing would look up the day's names and render it again.
    refetch = prior is not None and (bool(listing) or prior["text_sha256"] != _hash(f, rendered))
    if not _skipped_unchanged(prior, f, uri, refetch=refetch):
        drops.count_unchecked()
    return await sync.sync_item(
        t.src,
        f,
        uri,
        prior,
        t.run,
        t.result,
        write,
        refetch=refetch,
        address_prefix=ADDRESS_PREFIX,
        meta=day,
    )


def _day_file(t: _Turn, cid: str, d: date, messages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """A channel-day's listing item over the messages it writes."""
    message_ts, _ = slack_domain.shape(messages)
    return {
        "id": f"{cid}/day/{d.isoformat()}",
        "name": slack_domain.day_title(t.name(cid), d),
        "modifiedTime": sync.stamp_of(slack_domain.parse_ts(message_ts[-1]) or t.now),
        "webViewLink": slack_domain.permalink(t.auth.url, cid, message_ts[0]),
    }


async def _kept_messages(
    t: _Turn,
    cid: str,
    f: dict[str, Any],
    uri: str,
    messages: list[dict[str, Any]],
    prior: dict[str, str] | None,
) -> tuple[ItemMeta, list[dict[str, Any]], _Drops] | None:
    """The day as the gate judges it, the messages it keeps and how they were judged;
    None when nothing is written: the day kept out whole (retention or a `document` rule:
    a stored copy is governance's), a name a rule compares unread, a drop of a message
    the copy may hold waiting for its rule's hour, or every message dropped (the stored
    copy removed)."""
    message_ts, _ = slack_domain.shape(messages)
    day = slack_domain.day_meta(
        item_id=str(f["id"]),
        address=uri,
        title=str(f["name"]),
        channel_id=cid,
        channel_name=t.name(cid),
        item_time=slack_domain.parse_ts(message_ts[-1]),
    )
    if reason := t.gate.check(day):
        moved = prior is not None and prior["source_revision"] != f["modifiedTime"]
        t.gate.kept(reason, day, prior=prior if moved else None)
        return None
    try:
        strict = _rules_need_names(t)
        people = (
            await t.users.resolve(slack_domain.mentioned(messages), strict=True) if strict else {}
        )
    except ParticipantsUnreadable:
        sync.wait(f, t.result, "participants_unreadable", "users.info failed")
        return None
    drops = _Drops(t, cid, day.item_time, people, prior)
    kept = [m for m in messages if not drops(m)]
    if drops.pending:
        t.result.skipped += 1
        return None
    if not kept:
        if prior is not None:
            t.remove(uri, cause=drops.cause, rule_id=drops.rule_id if drops.cause == "rule" else "")
        t.result.skipped += 1
        return None
    return day, kept, drops


@dataclass(slots=True)
class _Drops:
    """Whether a channel-day's message is left out: it carries the opt-out reaction (at
    once: a person's request), or a rule keeps it out (a message the stored copy may hold
    only once the rule is an hour old, `pending` until then). `cause` and `rule_id`: the
    first drop's, what removes the stored copy when every message is dropped. A message
    kept is checked as not final, since the day may be skipped unchanged; `kept` holds
    its meta until `count_unchecked`. `counts`: the messages dropped per reason. Without
    `record` (an archive import's judge) no drop is recorded in the gate's state."""

    t: _Turn
    cid: str
    item_time: datetime | None
    people: Mapping[str, Person]
    prior: dict[str, str] | None
    cause: str = ""
    rule_id: str = ""
    pending: bool = False
    kept: list[ItemMeta] = field(default_factory=list)
    record: bool = True
    counts: dict[SkipReason, int] = field(default_factory=dict)

    def __call__(self, m: Mapping[str, Any]) -> bool:
        t = self.t
        one = slack_domain.message_meta(
            m,
            channel_id=self.cid,
            channel_name=t.name(self.cid),
            team_id=t.auth.team_id,
            people=self.people,
            item_time=self.item_time,
        )
        if t.optout and t.optout in one.reactions:
            self.cause = self.cause or "optout"
            self._count("opted_out")
            return True
        reason = t.gate.check(one, final=False)
        if not reason:
            self.kept.append(one)
            return False
        if self._may_be_stored(m) and _young(t, reason):
            self.pending = True
            return False
        if self.record:
            t.gate.kept(reason, one)
        self.cause = self.cause or "rule"
        self.rule_id = self.rule_id or reason
        self._count(_gate_reason(reason))
        return True

    def _count(self, reason: SkipReason) -> None:
        self.counts[reason] = self.counts.get(reason, 0) + 1

    def count_unchecked(self) -> None:
        """The rules each kept message leaves undecided, counted once the day is to be
        written (as `sync_item` counts an item it does not skip unchanged)."""
        for one in self.kept:
            self.t.gate.check(one)

    def _may_be_stored(self, m: Mapping[str, Any]) -> bool:
        if self.prior is None:
            return False
        ts = str(m.get("ts") or "")
        return slack_domain.ts_key(ts) <= slack_domain.ts_key(self.prior["last_message_ts"])


def _gate_reason(reason: str) -> SkipReason:
    """A gate's reason as an archive import counts it: retention, or one of the rules."""
    return "retention" if reason == source_gate.RETENTION else "rule"


def _young(t: _Turn, rule_id: str) -> bool:
    """Whether a rule other than "Delete for good now" (`document`) was saved less than
    the hour ago in which its writer may still cancel it."""
    rules = t.gate.rules
    rule = next((r for r in rules.rules if r.rule_id == rule_id), None) if rules else None
    return rule is not None and rule.kind != "document" and t.now - rule.created_at < PENDING_DELAY


async def _waits(
    t: _Turn,
    uri: str,
    d: date,
    messages: list[dict[str, Any]],
    prior: dict[str, str],
    defer_from: datetime | None,
    parents: set[str],
) -> bool:
    """Whether leg 1 leaves a channel-day written within the hour for a later turn: it
    only grew, or shrank only because messages became thread parents (read from the
    stored turn map, never from the listing alone)."""
    if defer_from is None or slack_domain.day_start(d) < defer_from:
        return False
    if not _written_lately(t, prior):
        return False
    if not _lost(prior, messages):
        return True
    in_span = {ts for ts in parents if (at := slack_domain.parse_ts(ts)) and _in_span(prior, at)}
    if not in_span or not _shrunk(prior, messages):
        return False
    got = await _stored_ts(t, uri)
    return got is not None and not _lost(prior, messages, got[0] & in_span)


async def _missing(t: _Turn, cid: str, d: date, listing: _Range) -> str:
    """Ask about each stored copy of a day the listing did not show (on a day entered
    inside, those from `lo` on): '' when done, else why the listing stops."""
    for copy in t.by_day.get((cid, d), []):
        uri = copy["source_uri"]
        if copy["file_id"] in listing.seen or uri in t.excluded or uri in t.deferred:
            continue
        if uri in t.gone:
            continue
        a = slack_domain.parse_address(uri)
        if a is None or not _from(copy, a, listing.lo):
            continue
        if listing.phase.exhausted() or _stop_now(t):
            return "bound"
        if a.thread_ts:
            why = await _missing_thread(t, cid, a.thread_ts, uri)
        else:
            why = await _missing_day(t, cid, d, copy)
        if why:
            return why
    return ""


def _first_at(copy: dict[str, str], a: slack_domain.SlackAddress) -> datetime | None:
    """A stored copy's first message time: its thread's, else its day's first message;
    None when unreadable."""
    first = slack_domain.parse_ts(a.thread_ts) if a.thread_ts else None
    return first or parse_iso_aware(copy.get("first_message_at"))


def _from(copy: dict[str, str], a: slack_domain.SlackAddress, lo: datetime) -> bool:
    """Whether a stored copy's first message is at or after `lo`."""
    first = _first_at(copy, a)
    return first is None or first >= lo


def _window(t: _Turn, cid: str) -> _Window:
    """What this turn's listings and probes learned of a channel's history."""
    if (w := t.windows.get(cid)) is None:
        w = t.windows[cid] = _Window()
    return w


def _history_below(t: _Turn, cid: str, first_ts: str) -> bool | None:
    """What this turn's listings and probes already say of whether Slack returns a
    message of the channel older than `first_ts`; None while they do not say."""
    w, k = _window(t, cid), slack_domain.ts_key(first_ts)
    if w.some_below and k > slack_domain.ts_key(w.some_below):
        return True
    if w.none_below and k <= slack_domain.ts_key(w.none_below):
        return False
    return None


async def _older_history(token: str, cid: str, ts: str) -> list[dict[str, Any]]:
    """The probe for history below `ts`: the newest message of the channel older than it,
    if Slack returns one. A Slack error raises."""
    # `latest` is exclusive.
    page = await slack.history(token, cid, oldest=_EARLIEST_TS, latest=ts, limit=1)
    return page.messages


async def _absence_is_evidence(t: _Turn, cid: str, first_ts: str) -> bool | None:
    """Whether Slack returns any message of the channel older than `first_ts`: True (a
    copy missing above that history is gone), False (the copy is below the oldest history
    Slack returns, beyond its window), None (the probe failed: nothing is decided). One
    probe answers every older copy of the channel in a turn."""
    if (known := _history_below(t, cid, first_ts)) is not None:
        return known
    w = _window(t, cid)
    if w.failed:
        return None
    try:
        older = await _older_history(t.token, cid, first_ts)
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
        w.failed = True
        return None
    for m in older:
        w.returned(str(m.get("ts") or ""))
    if _history_below(t, cid, first_ts):
        return True
    w.none_below = max(first_ts, w.none_below or first_ts, key=slack_domain.ts_key)
    return False


async def _beyond_history(t: _Turn, cid: str, first_ts: str) -> bool | None:
    """Whether a stored copy whose first message is `first_ts` may hold messages older
    than every message Slack returns of the channel: False when it starts at or after a
    message Slack returned this turn, or Slack returns an older one; True when Slack
    returns none older; None when the probe failed (nothing is decided this turn)."""
    some = _window(t, cid).some_below
    if some and slack_domain.ts_key(first_ts) >= slack_domain.ts_key(some):
        return False
    known = await _absence_is_evidence(t, cid, first_ts)
    return None if known is None else not known


async def _remove_absent(t: _Turn, cid: str, uri: str, first_ts: str) -> bool:
    """Hand a copy Slack stopped returning to removal, unless it may hold messages older
    than every message Slack returns (`_beyond_history`; counted beyond Slack's history)
    or the probe failed: it stays until an exclusion, retention, a privacy removal or a
    re-import takes it. Whether it was handed on."""
    match await _beyond_history(t, cid, first_ts):
        case False:
            t.remove(uri, cause="store_deleted")
            return True
        case True:
            t.beyond.add(uri)
    return False


async def _day_held(
    t: _Turn,
    cid: str,
    uri: str,
    first_ts: str,
    kept: list[dict[str, Any]],
    parents: set[str],
) -> bool:
    """Whether a stored channel-day Slack returned in part stays as stored, its listing
    `kept` and its thread `parents` aside: it may hold messages older than every message
    Slack returns (`_beyond_history`; counted beyond Slack's history, or the probe
    failed), and Slack still shows each stored message from the oldest message it
    returned on, kept or as a thread's first message. A stored message gone above that
    point was deleted in Slack or dropped by the reaction or a rule, so the day is written
    again on what Slack shows, its earlier messages with it; so it is when the stored
    day's turn map cannot be read, since a drop must not wait on it."""
    beyond = await _beyond_history(t, cid, first_ts)
    if beyond is False:
        return False
    got = await _stored_ts(t, uri)
    if got is None or _gone_above(t, cid, got[0], {str(m["ts"]) for m in kept} | parents):
        return False
    if beyond:
        t.beyond.add(uri)
    return True


def _gone_above(t: _Turn, cid: str, stored: frozenset[str], shown: set[str]) -> bool:
    """Whether a stored message at or after the oldest message Slack returned of the
    channel this turn is not in `shown`, the messages Slack shows of the stored day."""
    oldest = _window(t, cid).some_below
    if not oldest:
        return False
    k = slack_domain.ts_key(oldest)
    return any(ts not in shown and slack_domain.ts_key(ts) >= k for ts in stored)


async def _settled_unasked(t: _Turn, cid: str, uri: str, first_ts: str, last_ts: str) -> bool:
    """Whether a stored copy the listing did not show is settled without a call of its
    own: kept below Slack's history, or left after a failed probe. For a copy that ends
    (`last_ts`) below the oldest message the last completed walk saw, the history probe
    goes first: one probe answers every such copy of the channel, where a call per copy
    learns nothing. After a failed probe nothing is asked: no answer could remove the copy
    this turn."""
    known = _history_below(t, cid, first_ts)
    seen = t.entries[cid]["oldest_seen"]
    below = bool(seen) and slack_domain.ts_key(last_ts) < slack_domain.ts_key(seen)
    if known is None and (below or _window(t, cid).failed):
        if (known := await _absence_is_evidence(t, cid, first_ts)) is None:
            return True  # nothing is decided this turn
    if known is False:
        t.beyond.add(uri)  # older than all Slack returns
        return True
    return False


async def _missing_thread(t: _Turn, cid: str, ts: str, uri: str) -> str:
    """A stored thread whose parent the listing did not show: removed when Slack has no
    such thread and returns older history of its channel."""
    if await _settled_unasked(t, cid, uri, ts, ts):
        return "channel" if cid in t.unreadable else ""
    try:
        await slack.replies(t.token, cid, ts, limit=1)
    except slack.ThreadNotFound:
        await _remove_absent(t, cid, uri, ts)
        return "channel" if cid in t.unreadable else ""
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
    return ""


async def _day_listing(
    t: _Turn, cid: str, d: date, *, floor: datetime
) -> list[dict[str, Any]] | None:
    """One day's messages from `floor` on, read again; None when they do not fit the page
    bound."""
    oldest = slack_domain.ts_of(max(slack_domain.day_start(d), floor))
    latest = slack_domain.ts_of(_day_end(d))
    found: list[dict[str, Any]] = []
    cursor, window = "", _window(t, cid)
    for _ in range(HISTORY_PAGES_PER_CHANNEL):
        page = await slack.history(
            t.token, cid, oldest=oldest, latest=latest, inclusive=True, cursor=cursor
        )
        found += page.messages
        for m in page.messages:
            window.returned(str(m.get("ts") or ""))
        cursor = page.next_cursor
        if not cursor:
            return found
    return None


def _parents_in_span(messages: list[dict[str, Any]], copy: dict[str, str]) -> set[str]:
    """The ts of the readable thread parents inside a stored day's span."""
    found = set()
    for m in messages:
        at = slack_domain.parse_ts(str(m.get("ts") or ""))
        if _parent(m) and m.get("subtype") != "tombstone" and at and _in_span(copy, at):
            found.add(str(m["ts"]))
    return found


async def _missing_day(t: _Turn, cid: str, d: date, copy: dict[str, str]) -> str:
    """A stored channel-day the listing did not show: written again on what is left,
    retired when every stored message became a thread parent, else removed when a stored
    message is gone, unless every gone one is older than all Slack returns and Slack
    returns no older message (`_remove_absent`). One below Slack's history is kept with
    no listing of its own."""
    uri = copy["source_uri"]
    first_ts = _day_first_ts(copy, d)
    last_ts = copy.get("last_message_ts") or first_ts
    if await _settled_unasked(t, cid, uri, first_ts, last_ts):
        return "channel" if cid in t.unreadable else ""
    try:
        messages = await _day_listing(t, cid, d, floor=_walk_floor(t, cid))
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
        return ""
    if messages is None:
        return ""
    kept = _day_messages(t, cid, [m for m in messages if _unthreaded(m)], copy)
    parents = _parents_in_span(messages, copy)
    if kept:
        ok = await _day_item(t, cid, d, kept, copy, None, parents)
        return "" if ok else "stop"
    if parents:
        got = await _stored_ts(t, uri)
        if got is None:
            return ""  # unsure: asked again at the day's next listing
        stored, doc_id = got
        if stored <= parents:
            await _retire_moved(t, uri, doc_id)
            return ""
        if _gone_above(t, cid, stored, parents):
            t.remove(uri, cause="store_deleted")  # deleted after a message Slack shows
            return ""
    await _remove_absent(t, cid, uri, first_ts)
    return "channel" if cid in t.unreadable else ""


def _day_first_ts(copy: dict[str, str], d: date) -> str:
    """A stored channel-day's first message ts; its day's start when unreadable."""
    first = parse_iso_aware(copy.get("first_message_at")) or slack_domain.day_start(d)
    return slack_domain.ts_of(first)


async def _stored_ts(t: _Turn, uri: str) -> tuple[frozenset[str], str] | None:
    """The message ts a stored copy holds, from its turn map, and its head's doc id; None
    when the head, its map or a permalink in it cannot be read."""
    try:
        facts = (await document_state.head_facts(t.src.org, t.ns, [uri])).get(uri)
        if facts is None or facts.deleted:
            return None
        maps = await discussion_turns.turn_maps(t.src.org, t.ns, [(uri, facts.revision)])
    except Exception as e:  # noqa: BLE001 — an unread map decides nothing; the day is asked again at its next listing
        log.warning("slack turn map of %s unread: %s", address_sha256(uri), type(e).__name__)
        return None
    found = maps.get((uri, facts.revision))
    stored = slack_domain.stored_ts(found) if found is not None else None
    return (stored, facts.doc_id) if stored is not None else None


async def _retire_moved(t: _Turn, uri: str, doc_id: str) -> None:
    """Retire a channel-day whose every message moved into a thread, and queue its whole
    purge: a restorable record that names the lookup, never a privacy one, since the text
    lives on in the threads."""
    if t.held.covers(t.src.name, uri):
        return  # retired at a listing after the release
    if len(t.purge_whole) >= PURGE_QUEUE_MAX or t.run.cut_by():
        return  # the day stays live and is asked about again at its next listing
    t.run.left -= 1
    t.gone.add(uri)
    decided = document_removals.decided_for(t.src, "lookup")
    if await sync.retire_page(
        t.src, [uri], cause="store_retired", decided=decided, pass_id=t.run.pass_id
    ):
        t.result.removed += 1
        # After the retire: a whole purge deletes the rows written before this time.
        t.purge_whole[uri] = [doc_id, utc_now().isoformat()]


# ---- the one write ----------------------------------------------------------------------


def _metadata(
    t: _Turn,
    a: slack_domain.SlackAddress,
    rendered: Rendered,
    *,
    h: str,
    read_at: datetime,
    reply_count: int,
    listing_sha256: str,
    import_job: str,
) -> dict[str, Any]:
    """A written item's metadata: ids, counts and keys, never text. The write adds the
    thread starter's display name (`source_author`) from `f`."""
    where = {"source_thread_ts": a.thread_ts} if a.thread_ts else {"source_day": str(a.day)}
    return {
        "source_item_type": rendered.turn_map.item_type,
        "source_team_id": a.team_id,
        "source_channel_id": a.channel_id,
        "source_channel_name": t.name(a.channel_id),
        **where,
        "source_first_message_at": rendered.first_at.isoformat(),
        "source_message_count": rendered.message_count,
        "source_last_message_ts": rendered.message_ts[-1],
        "source_reply_count": reply_count,
        "source_listing_sha256": listing_sha256,
        "read_at": sync.stamp_of(read_at),
        "text_sha256": h,
        # A live write leaves it out, so the address is live sync's from then on.
        **({"source_import_job": import_job} if import_job else {}),
    }


async def _write(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    rendered: Rendered,
    prior: dict[str, str] | None,
    *,
    read_at: datetime,
    reply_count: int = 0,
    listing_sha256: str = "",
    reactions: tuple[str, ...] = (),
    cutoff: datetime | None = None,
) -> str:
    """Write one thread or channel-day with its turn map, as `sync.sync_item` expects; a
    rewrite that lost what the stored version held queues its older versions' purge, and
    one that leaves out the stored version's messages before the retention `cutoff` owes
    it in the governance row before it writes (`_owe_purge`). `reactions` (the first
    message's, never stored) feed the write's own rule check. An unchanged text and reply
    count write nothing unless they carry a new `listing_sha256` to store, the copy lacks
    text a changed strip rule now keeps (`sync.mark_refetch`), or it is noted for
    governance (`Gate.noted`): the write's check then decides the note."""
    h = _hash(f, rendered)
    if (
        prior
        and not prior.get("boilerplate_refetch")
        and prior["text_sha256"] == h
        and prior["reply_count"] == str(reply_count)
        and listing_sha256 in ("", prior["listing_sha256"])
        and not t.gate.noted(uri)
    ):
        return "unchanged"
    await sync.require_current(t.src)
    out = _outgoing(
        t,
        f,
        uri,
        rendered,
        h=h,
        read_at=read_at,
        reply_count=reply_count,
        listing_sha256=listing_sha256,
        reactions=reactions,
    )
    cut = prior is not None and _holds_past(prior, cutoff)
    try:
        if cut:  # a purge that cannot be owed writes nothing: the thread waits
            await _owe_purge(t, uri)
        written = await _write_item(t, out)
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, t.result, e)
    except EmbeddingRouteHeld as e:
        return sync.route_held(t.result, e)
    except ValidationError as e:
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, t.result, f"write_refused:{code}")
    except (sync.SourceGone, leases.LeaseLost):
        raise
    except Exception as e:  # noqa: BLE001 — one item's write must not stop the others
        log.warning("slack write of %s failed: %s", address_sha256(uri), type(e).__name__)
        return sync.wait(f, t.result, failures.failed_reason("write_failed", e), type(e).__name__)
    if written and prior and not cut and _lost_by(prior, rendered):
        await _queue_purge(t, uri)
    return sync.counted(t.result, written)


@dataclass(frozen=True, slots=True)
class _Outgoing:
    """A thread or channel-day as its write sends it: the listing item it is written from,
    the document with its turn map and metadata, its description and a mirrored copy's
    access list."""

    f: dict[str, Any]
    item: DiscussionItem
    description: str
    lists: _Permissions


def _outgoing(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    rendered: Rendered,
    *,
    h: str,
    read_at: datetime,
    reply_count: int,
    listing_sha256: str,
    reactions: tuple[str, ...] = (),
    import_job: str = "",
) -> _Outgoing:
    """The write of a rendered thread or channel-day, composed with no I/O; `import_job`
    names the archive import it is written for, '' for a live write."""
    a = slack_domain.parse_address(uri)
    assert a is not None
    metadata = _metadata(
        t,
        a,
        rendered,
        h=h,
        read_at=read_at,
        reply_count=reply_count,
        listing_sha256=listing_sha256,
        import_job=import_job,
    )
    meta = slack_domain.rendered_meta(
        rendered,
        item_id=str(f["id"]),
        address=uri,
        title=str(f["name"]),
        channel_id=a.channel_id,
        channel_name=t.name(a.channel_id),
        thread_ts=a.thread_ts,
        reactions=reactions,
    )
    item = DiscussionItem(meta, str(f["name"]), rendered.text, rendered.turn_map, metadata)
    kind = "Slack thread" if a.thread_ts else "Slack messages"
    # A thread was created with its parent, which retention's cut may leave out.
    created = (slack_domain.parse_ts(a.thread_ts) if a.thread_ts else None) or rendered.first_at
    sent = {
        **f,
        "createdTime": created.isoformat(),
        "author": rendered.author,
        "channel_name": t.name(a.channel_id),
    }
    description = f"{kind} in #{t.name(a.channel_id)}"
    return _Outgoing(sent, item, description, t.lists(a.channel_id))


async def _write_item(t: _Turn, out: _Outgoing) -> bool:
    """One composed thread or channel-day written (`discussion_writes.write_item`), and
    noted in the turn's stored copies; False when the write stored nothing. Its refusals
    and failures go to the caller."""
    f, item, uri = out.f, out.item, out.item.meta.address
    written = await discussion_writes.write_item(
        t.src, f, item, ingested_format="slack", description=out.description, **out.lists
    )
    if written:
        # The turn's later legs (a walk over the days leg 1 listed) see this copy.
        row = _row_of(f, uri, item.metadata)
        t.stored[str(f["id"])] = row
        if row["import_job"]:
            t.archived.add(uri)
        else:
            t.archived.discard(uri)  # a live write owns the address from now on
    return written


def _row_of(f: Mapping[str, Any], uri: str, metadata: Mapping[str, Any]) -> dict[str, str]:
    """A written item as `store.every_copy` reads it back."""
    return {
        "source_uri": uri,
        "file_id": str(f["id"]),
        "source_revision": str(f["modifiedTime"]),
        **stored_of(metadata),
        "text_sha256": metadata["text_sha256"],
        "last_message_ts": metadata["source_last_message_ts"],
        "first_message_at": metadata["source_first_message_at"],
        "listing_sha256": metadata["source_listing_sha256"],
        "import_job": str(metadata.get("source_import_job") or ""),
        "searchable": "1",
    }


def _lost_by(prior: dict[str, str], rendered: Rendered) -> bool:
    """Whether a written version dropped what the stored one held; a message moved into a
    thread counts as dropped, so the version holding it is purged."""
    return slack_domain.lost_content(
        prior_count=_count(prior["message_count"]),
        prior_last_ts=prior["last_message_ts"],
        prior_read_at=prior["read_at"],
        message_ts=rendered.message_ts,
        newest_edit=rendered.newest_edit,
    )


def _holds_past(prior: dict[str, str], cutoff: datetime | None) -> bool:
    """Whether the stored copy holds a message before the retention `cutoff`: its first
    message is, or its time does not read."""
    if cutoff is None:
        return False
    first = parse_iso_aware(prior.get("first_message_at"))
    return first is None or first < cutoff


async def _queue_purge(t: _Turn, uri: str) -> None:
    """Queue the purge of the versions below the head a rewrite just wrote."""
    try:
        facts = (await document_state.head_facts(t.src.org, t.ns, [uri])).get(uri)
    except Exception as e:  # noqa: BLE001 — a landed write must not fail on the purge queue's read
        log.warning(
            "slack purge queue: head of %s unread: %s", address_sha256(uri), type(e).__name__
        )
        return
    if facts is None or facts.deleted:
        return
    prev = t.purge_below.get(uri)
    t.purge_below[uri] = [facts.revision, prev[1] if prev else slack_domain.iso_second(t.now)]


async def _owe_purge(t: _Turn, uri: str) -> None:
    """Owe, in the source's governance row and under the sources lease, the purge of the
    versions below the revision a retention cut is about to write, as the governance pass
    owes its own cuts: the pass keeps it through a hold or a pending delivery, where the
    turn's queue would drop it, and settles it with nothing purged when the write never
    commits (`source_governance._purge_owed`)."""
    facts = (await document_state.head_facts(t.src.org, t.ns, [uri])).get(uri)
    if facts is None or facts.deleted:
        return
    async with source_ops.sources_lease(t.src.org, t.src.namespace):
        await gov_store.update_state(
            t.src.org,
            t.src.namespace,
            t.src.name,
            source_id=t.src.source_id,
            delta=StateDelta(owed_add={uri: facts.revision + 1}),  # the write's revision
        )


# ---- the reply rotation -----------------------------------------------------------------


def _revision_time(d: dict[str, str]) -> datetime | None:
    return parse_iso_aware(d.get("source_revision", ""))


def _rechecked(t: _Turn) -> list[dict[str, str]]:
    """The stored threads with replies the rotation reads, in address order: none a
    completed walk found below Slack's history (`_below_history`)."""
    below = _below_history(t)
    out = []
    for copy in sorted(t.stored.values(), key=lambda c: c["source_uri"]):
        a = slack_domain.parse_address(copy["source_uri"])
        if a is None or not a.thread_ts or _count(copy["reply_count"]) <= 0:
            continue
        entry = t.entries.get(a.channel_id)
        if entry is None or a.channel_id not in t.items or entry["status"] != "ok":
            continue
        uri = copy["source_uri"]
        if a.channel_id in t.unreadable or uri in t.excluded or uri in t.deferred:
            continue
        if uri in t.gone or uri in t.archived or below(a):
            continue
        if copy["file_id"] not in t.fetched and copy["file_id"] not in t.waiting:
            out.append(copy)
    return out


def _below_history(t: _Turn) -> Callable[[slack_domain.SlackAddress], bool]:
    """Whether a thread started inside its channel's walk floor and below the oldest
    message the last completed walk returned: Slack cannot answer for it, so a re-read
    spends a call to learn nothing. A thread below the walk floor (past retention's
    cut-off) is not judged."""
    spans: dict[str, tuple[datetime, datetime] | None] = {}

    def below(a: slack_domain.SlackAddress) -> bool:
        if a.channel_id not in spans:
            seen = slack_domain.parse_ts(t.entries[a.channel_id]["oldest_seen"])
            spans[a.channel_id] = (_walk_floor(t, a.channel_id), seen) if seen else None
        span, at = spans[a.channel_id], slack_domain.parse_ts(a.thread_ts)
        return span is not None and at is not None and span[0] <= at < span[1]

    return below


async def _recheck(t: _Turn) -> None:
    """Re-read stored threads for reply edits: the older round's floor first, then the
    recent round, then the rest of the older round's quota."""
    if _stop_now(t):
        return
    phase = t.budget.phase(WALK_SHARE_LEFT)
    threads = _rechecked(t)
    cut = t.now - timedelta(seconds=RECENT_S)
    recent = [d for d in threads if (_revision_time(d) or t.now) >= cut]
    older = [d for d in threads if (_revision_time(d) or t.now) < cut]
    want_recent = _quota(t, RECENT, recent, target_s=RECHECK_ROUND_S)
    want_older = _quota(t, OLDER, older, target_s=RECHECK_OLD_ROUND_S, least=RECHECK_OLD_MIN)
    floor_older = min(want_older, RECHECK_OLD_MIN)
    take_recent = min(want_recent, RECHECK_PER_TURN - floor_older)
    done = await _round(t, older, floor_older, phase, OLDER)
    await _round(t, recent, take_recent, phase, RECENT)
    await _retention_returns(t, phase)
    await _round(t, older, min(want_older, RECHECK_PER_TURN - take_recent) - done, phase, OLDER)
    await _flush_removals(t)


def _quota(
    t: _Turn, key: str, queue: list[dict[str, str]], *, target_s: int, least: int = 0
) -> int:
    """What is left of the round over the turns left before its target, at the measured
    spacing."""
    r = t.rounds[key]
    rest = sum(1 for d in queue if d["source_uri"] > r["after"])
    started = parse_iso_aware(r["started"]) or t.now
    remaining = target_s - (t.now - started).total_seconds()
    return min(rest, max(least, math.ceil(rest * t.gap_s / max(remaining, t.gap_s))))


async def _round(t: _Turn, queue: list[dict[str, str]], n: int, phase: PassBudget, key: str) -> int:
    """Re-read up to `n` threads of a round from its cursor; answers how many."""
    r = t.rounds[key]
    if not queue:
        r.update(
            after="",
            started="",
            marks=[],
            prev_started=slack_domain.iso_second(t.now),
            prev_marks=[],
        )
        return 0
    if not r["after"] and not r["started"]:
        r["started"] = slack_domain.iso_second(t.now)
    rest = [d for d in queue if d["source_uri"] > r["after"]]
    done = 0
    for d in rest[: max(n, 0)]:
        if phase.exhausted() or _stop_now(t):
            break
        if await _recheck_thread(t, d) in ("stop", "channel"):
            break
        r["after"] = d["source_uri"]
        done += 1
    if done:
        _mark(r["marks"], r["after"], slack_domain.iso_second(t.now))
    if done == len(rest):
        prev = r["started"] or slack_domain.iso_second(t.now)
        r.update(prev_started=prev, prev_marks=r["marks"], after="", started="", marks=[])
    return done


def _returns_state(stored: Any) -> dict[str, str]:
    raw = stored if isinstance(stored, dict) else {}
    return {k: v if isinstance(v := raw.get(k), str) else "" for k in _RETURNS_KEYS}


async def _retention_returns(t: _Turn, phase: PassBudget) -> None:
    """With retention, read again the days whose documents were removed for it, about
    once a week each, so a thread with a reply newer than the cut-off is written as new
    content; only admits, never removes."""
    cutoff = t.cutoff()
    r = t.rounds[RETURNS]
    if cutoff is None or phase.exhausted() or _stop_now(t) or _returns_resting(t, r):
        return
    if not r["after"] and not r["started"]:
        r["started"] = slack_domain.iso_second(t.now)
    try:
        days = await slack_removals.retention_removed_days(
            t.src.org, t.ns, t.src.name, after=_returns_after(r["after"])
        )
    except Exception as e:  # noqa: BLE001 — an unread record list decides nothing; the round goes on next turn
        log.warning("slack retention returns: records unread: %s", type(e).__name__)
        return
    days = _probed_days(t, days, cutoff)
    read = 0
    for cid, d in days[: _returns_quota(t, r, len(days))]:
        if phase.exhausted() or _stop_now(t) or not await _probe_day(t, cid, d, cutoff):
            return
        r["after"] = f"{cid}/{d.isoformat()}"
        read += 1
    if read == len(days):
        r.update(prev_started=r["started"], after="", started="")


def _returns_resting(t: _Turn, r: dict[str, str]) -> bool:
    """No round in progress and the last one started less than a round ago."""
    if r["after"] or r["started"]:
        return False
    prev = parse_iso_aware(r["prev_started"])
    return prev is not None and (t.now - prev).total_seconds() < RETURNS_ROUND_S


def _returns_after(after: str) -> tuple[str, date]:
    """The (channel, day) a round's cursor names; before every day when unset or unread."""
    cid, _, day = after.partition("/")
    try:
        return cid, date.fromisoformat(day)
    except ValueError:
        return "", _NO_DAY


def _probed_days(
    t: _Turn, days: list[tuple[str, date]], cutoff: datetime
) -> list[tuple[str, date]]:
    """The days a round reads: of a readable channel, before the cut-off's day (the walk
    lists the later ones) and ending after the channel's read floor."""
    top = slack_domain.utc_day(cutoff)
    return [
        (cid, d)
        for cid, d in days
        if cid in t.items
        and t.entries.get(cid, {}).get("status") == "ok"
        and cid not in t.unreadable
        and d < top
        and _day_end(d) > t.floor(cid)
    ]


def _returns_quota(t: _Turn, r: dict[str, str], rest: int) -> int:
    """`_quota`'s measured-time rule over the round's days left, at most RETURNS_PER_TURN."""
    started = parse_iso_aware(r["started"]) or t.now
    remaining = RETURNS_ROUND_S - (t.now - started).total_seconds()
    want = max(1, math.ceil(rest * t.gap_s / max(remaining, t.gap_s)))
    return min(RETURNS_PER_TURN, rest, want)


async def _probe_day(t: _Turn, cid: str, d: date, cutoff: datetime) -> bool:
    """One retention-removed day read again: each thread parent with a reply at or after
    the cut-off and no copy is handed to `_thread`. False when the round stops here (its
    cursor stays on the day before)."""
    try:
        messages = await _day_listing(t, cid, d, floor=t.floor(cid))
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
        else:
            t.result.fail("failed", sync.client_error(e))
        return False
    for m in messages or []:
        if _returned(t, cid, m, cutoff) and not await _thread(t, cid, m):
            return False
        if cid in t.unreadable:
            return False  # the thread's read failed on the channel: the round stops
    return True


def _returned(t: _Turn, cid: str, m: Mapping[str, Any], cutoff: datetime) -> bool:
    """A readable thread parent with a reply inside retention that Loom holds no copy of."""
    if not _parent(m) or m.get("subtype") == "tombstone" or _count(m.get("reply_count")) <= 0:
        return False
    last = slack_domain.parse_ts(str(m.get("latest_reply") or ""))
    if last is None or last < cutoff:
        return False
    uri = t.uri(slack_domain.thread_address(t.auth.team_id, cid, str(m["ts"])))
    file_id = f"{cid}/{m['ts']}"
    if file_id in t.stored or file_id in t.fetched:
        return False
    return uri not in t.excluded and uri not in t.deferred


def _mark(marks: list[list[str]], uri: str, at: str) -> None:
    """One mark per reading turn: [the cursor after its reads, its start]."""
    if marks and marks[-1][1] == at:
        marks[-1][0] = uri
    else:
        marks.append([uri, at])
    if len(marks) > RECHECK_MARKS:
        marks[:] = marks[1::2]


def _checked_at(r: dict[str, Any]) -> str:
    """A time at or before the last read of every thread of the round: a thread after the
    cursor was read in the previous round after its last mark at or before the cursor."""
    if not r["prev_started"]:
        return ""
    at = str(r["prev_started"])
    for uri, when in r["prev_marks"]:  # address order
        if uri > r["after"]:
            break
        at = str(when)
    return at


async def _recheck_thread(t: _Turn, d: dict[str, str]) -> str:
    """Re-read one stored thread: `unchanged`, `written` (or a write's other outcome),
    `removed`, `skipped`, `channel` or `stop`. Costs none of the document bound unless
    it writes."""
    uri = d["source_uri"]
    a = slack_domain.parse_address(uri)
    assert a is not None
    cid, ts = a.channel_id, a.thread_ts
    # Not final: the full check after the re-read counts what this one cannot judge.
    if t.gate.check(slack_domain.recheck_meta(d, channel_name=t.name(cid)), final=False):
        return "kept"  # retention or a `document` rule: the stored copy is governance's
    read_at = utc_now()
    try:
        messages = await _all_replies(t, cid, ts)
    except slack.ThreadNotFound:
        gone = await _thread_gone(t.token, cid, ts)
        if gone == "tombstone":
            t.remove(uri, cause="store_deleted", shown=True)
            return "removed"
        if gone == "absent" and await _remove_absent(t, cid, uri, ts):
            return "removed"
        return "channel" if cid in t.unreadable else "unchanged"
    except slack.TooLarge:
        return "skipped"
    except slack.VendorError as e:
        _raise_unless_channel(e)
        if _channel_error(e):
            _channel_failed(t, cid, e)
            return "channel"
        t.result.fail("failed", sync.client_error(e))
        return "skipped"
    t.fetched.add(d["file_id"])
    cutoff = await _rewrite_cutoff(t, uri)
    rendered = await _render(t, cid, messages, "slack_thread", ts, cutoff=cutoff)
    if rendered is None:
        cause, rule_id = _empty_cause(t, messages, cutoff)
        t.remove(uri, cause=cause, rule_id=rule_id, shown=True)
        return "removed"
    f = _thread_item(
        t, cid, ts, max(ts, str(messages[0].get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    reactions = slack_domain.reaction_names(messages[0])
    if t.optout and t.optout in reactions:
        t.remove(uri, cause="optout")
        return "removed"
    if _bot_only(t, cid, messages, rendered):
        _leave_out_bot_thread(t, f, uri, stored=True, cutoff=cutoff)
        return "removed"
    replies = _reply_count(messages)
    # A copy noted for governance is written again: the write's check decides the note.
    # So is one that lacks text a changed strip rule now keeps.
    unchanged = (
        d["text_sha256"] == _hash(f, rendered)
        and d["reply_count"] == str(replies)
        and not t.gate.noted(uri)
        and not d.get("boilerplate_refetch")
    )
    if kept := _kept_on_reread(t, f, uri, rendered, d, reactions, final=not unchanged):
        return kept
    if unchanged:
        return "unchanged"
    if t.run.left <= 0:
        return "stop"
    t.run.left -= 1
    outcome = await _write(
        t,
        f,
        uri,
        rendered,
        d,
        read_at=read_at,
        reply_count=replies,
        reactions=reactions,
        cutoff=cutoff,
    )
    # Dependency failures in a row stop the writes for the check `sync_item` runs on its
    # own writes: the round goes on once each dependency answered.
    return await sync.streak_checked(t.src, t.result, outcome)


def _kept_on_reread(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    rendered: Rendered,
    d: dict[str, str],
    reactions: tuple[str, ...],
    *,
    final: bool,
) -> str:
    """'kept' when the gate keeps a re-read thread out (never written); the copy is
    handed on as stale only when the re-read moved its revision, else the stored sweep
    finds it. `final` False for a thread the re-read leaves unchanged: nothing is written,
    so no rule counts it unchecked."""
    a = slack_domain.parse_address(uri)
    assert a is not None
    meta = slack_domain.rendered_meta(
        rendered,
        item_id=str(f["id"]),
        address=uri,
        title=str(f["name"]),
        channel_id=a.channel_id,
        channel_name=t.name(a.channel_id),
        thread_ts=a.thread_ts,
        reactions=reactions,
    )
    reason = t.gate.check(meta, final=final)
    if not reason:
        return ""
    moved = d["source_revision"] != f["modifiedTime"]
    t.gate.kept(reason, meta, prior=d if moved else None)
    return "kept"


# ---- older versions and moved days ------------------------------------------------------


async def _purge_queued(t: _Turn) -> None:
    """Purge what the queues hold once their oldest entry is an hour old (or a batch is
    full): older versions below each head, then retired moved days whole. Each purge
    call reads the holds by address first (`legal_holds.held_documents`) and sends only
    the addresses no hold covers there: the older versions' call for its batch, the
    moved days' call for every queued day the turn's own set does not cover, of which it
    sends the PURGE_PER_TURN oldest no hold covers."""
    if _stop_now(t):
        return
    held = t.held
    for uri in [u for u in t.purge_below if held.covers(t.src.name, u)]:
        del t.purge_below[uri]  # holds win; the retired purge takes them once released
    await _purge_below(t)
    await _purge_whole(t, held)


def _due(t: _Turn, queue: dict[str, list[Any]], held: HeldSet | None = None) -> list[str]:
    """A queue's addresses by queued_at, oldest first, none `held` covers; [] while they
    are fewer than PURGE_PER_TURN and the oldest is younger than PURGE_MIN_AGE_S."""
    if not queue or t.run.budget.exhausted():
        return []
    order = sorted(
        (u for u in queue if held is None or not held.covers(t.src.name, u)),
        key=lambda u: parse_iso_aware(queue[u][1]) or t.now,
    )
    if not order:
        return []
    oldest = parse_iso_aware(queue[order[0]][1]) or t.now
    if len(order) < PURGE_PER_TURN and (t.now - oldest).total_seconds() < PURGE_MIN_AGE_S:
        return []
    return order


async def _purge_below(t: _Turn) -> None:
    uris = _due(t, t.purge_below)[:PURGE_PER_TURN]
    if not uris:
        return
    done: Sequence[str] = ()
    try:
        # Read here, beside the delete: the turn's own set was read at its gate.
        kept = await legal_holds.held_documents(t.src.org, t.ns, uris)
        if free := [u for u in uris if u not in kept]:
            with governance_journal.not_journalled("knowledge.rewrite_purge"):
                res = await document_purge.purge_documents(
                    t.src.org,
                    t.ns,
                    free,
                    below_revision={u: int(t.purge_below[u][0]) for u in free},
                    vectors="window",
                )
            done = res.done
    except Exception as e:  # noqa: BLE001 — a failed purge must not lose the turn's listing state; the queue stays
        log.warning("slack purge of older versions failed: %s", type(e).__name__)
        return
    for uri in (*kept, *done):  # holds win; the retired purge takes them once released
        t.purge_below.pop(uri, None)


async def _purge_whole(t: _Turn, held: HeldSet) -> None:
    queued = _due(t, t.purge_whole, held)
    if not queued:
        return
    # Naive UTC, as a ClickHouse time reads: the rows written before the retire go.
    removed_at = {
        u: (parse_iso_aware(t.purge_whole[u][1]) or t.now).astimezone(UTC).replace(tzinfo=None)
        for u in queued
    }
    try:
        # Read here, beside the delete, for every queued day the turn's own set does not cover.
        # The call takes the oldest days no hold covers there; a day one covers stays queued.
        kept = await legal_holds.held_documents(t.src.org, t.ns, queued)
        if not (free := [u for u in queued if u not in kept][:PURGE_PER_TURN]):
            return
        # Each day's retire (`_retire_moved`) recorded its removal.
        with governance_journal.not_journalled("knowledge.document_purge"):
            res = await document_purge.purge_documents(
                t.src.org,
                t.ns,
                free,
                removed_doc_ids={u: {str(t.purge_whole[u][0])} for u in free},
                removed_at={u: removed_at[u] for u in free},
                vectors="window",
            )
    except Exception as e:  # noqa: BLE001 — a failed purge must not lose the turn's listing state; the queue stays
        log.warning("slack purge of moved days failed: %s", type(e).__name__)
        return
    for uri in res.done:
        t.purge_whole.pop(uri, None)
    for uri in res.unremoved:
        # Restored before its purge: a live day again, which its next listing handles.
        t.purge_whole.pop(uri, None)
        log.info("slack moved day restored before its purge: %s", address_sha256(uri))


# ---- what the turn records --------------------------------------------------------------


def _changes_reflected(t: _Turn) -> str:
    """The oldest finished walk's start of the channels the walks read
    (`slack_domain.walks_read`); '' while one has none."""
    ok = [e for e in t.entries.values() if slack_domain.walks_read(e)]
    times = [(at, e["walked_at"]) for e in ok if (at := parse_iso_aware(e["walked_at"]))]
    if not ok or len(times) < len(ok):
        return ""
    return str(min(times)[1])


def _bounded(queue: dict[str, list[Any]], now: datetime) -> dict[str, list[Any]]:
    """At most PURGE_QUEUE_MAX entries, the newest kept."""
    if len(queue) <= PURGE_QUEUE_MAX:
        return queue
    newest = sorted(queue, key=lambda u: parse_iso_aware(queue[u][1]) or now, reverse=True)
    return {u: queue[u] for u in newest[:PURGE_QUEUE_MAX]}


# ---- the archive import leg -------------------------------------------------------------

# The channel statuses an archive import skips a channel for, each its own skip reason.
_STATUS_SKIPS: frozenset[str] = frozenset(slack_domain.CHANNEL_STATUSES) - {"ok"}


async def _archive_leg(t: _Turn) -> None:
    """The source's archive import, after the live legs: its channel statuses are this
    turn's own (`_probe_channels`), and live writes went first, so live wins."""
    if _stop_now(t):
        return
    # Imported here: the leg imports source_sync, which imports this module.
    from server.knowledge.app import archive_leg

    if not await archive_leg.leg_open():
        return
    with query_tag("knowledge.archive_import.leg"):
        side = _ArchiveSide(t, t.src, t.auth.team_id, archive_leg.ARCHIVE_DOCUMENTS_PER_TURN)
        await archive_leg.run_leg(side)


@contextlib.contextmanager
def _paused_unread() -> Iterator[None]:
    """A name lookup that must answer and fails (ParticipantsUnreadable) pauses the archive
    leg (`participants_unreadable`): nothing is judged or written on part of the names."""
    try:
        yield
    except ParticipantsUnreadable:
        raise ArchivePaused("participants_unreadable") from None


@dataclass(slots=True)
class _ArchiveSide:
    """An archive import's view of one turn (`archive_leg.ArchiveTurn`): the statuses the
    turn probed, the copies it read at its start, live sync's rules with no side effect,
    its write of a thread or channel-day, and an undo's removal of a copy at the revision
    it read. It asks the upstream nothing but the author names a rule compares or a
    document shows. What it builds or reads for a job (the copies by address, the org's
    room) waits for the leg to take one on, so a turn with no job pays for none."""

    t: _Turn
    src: KnowledgeSource
    team_id: str
    # The writes or removals the leg may still try this turn; never the pass's document bound
    left: int
    copies: dict[str, str] | None = None  # address -> the import job of its copy, '' live
    # The org's documents room, read when the leg first asks for room; None: no limit.
    org_room: int | None | sync._Unread = sync._Unread.UNREAD
    budget: PassBudget = field(init=False)  # set by start_leg, under the leg slot

    def admission(self, channel_id: str) -> SkipReason | None:
        """From this turn's probe alone: a channel it could not settle is unreadable; one
        the source does not read now (not held, or followed and not yet read) is
        `not_read_live`; a stopped one gives its status. A status this build does not know
        reads unreadable."""
        t = self.t
        if channel_id in t.unreadable:
            return "state_unreadable"
        entry = t.entries.get(channel_id)
        if channel_id not in t.items or entry is None:
            return "not_read_live"
        status = str(entry["status"])
        if status == "ok":
            return None
        return cast(SkipReason, status) if status in _STATUS_SKIPS else "state_unreadable"

    def live_status(self, channel_id: str) -> str:
        """`not_held` for a channel the source holds no entry for (or one it keeps only to
        finish removing), else the follow status the entry holds."""
        entry = self.t.entries.get(channel_id)
        return str(entry.get("follow") or "not_held") if entry is not None else "not_held"

    def floor(self, channel_id: str) -> datetime:
        return self.t.floor(channel_id)

    def uri(self, address: str) -> str:
        return self.t.uri(address)

    def held(self, uri: str) -> tuple[Literal["", "live", "imported"], str]:
        if self.copies is None:
            self.copies = {c["source_uri"]: c.get("import_job", "") for c in self.t.all}
        job = self.copies.get(uri)
        if job is None:
            return "", ""
        return ("imported", job) if job else ("live", "")

    async def full(self, planned: int) -> Full | None:
        room = self.t.result.room
        assert isinstance(room, int), "_read_channels reads the source's room before the leg"
        if room - planned <= 0:
            return "source_full"
        if self.org_room is sync._Unread.UNREAD:
            # Read whether or not this process saw the org at its limit: a preview writes
            # nothing, so no refused write would tell it. Once a leg, after the live legs.
            self.org_room = await org_quota.room(self.src.org, org_quota.DOCUMENTS, read=True)
        return None if self.org_room is None or self.org_room - planned > 0 else "org_full"

    def start_leg(self) -> bool:
        """The leg's clock, from the pass's leg time left and its own end: False, with
        nothing read, when either is spent."""
        left = self.t.run.leg_time.left  # what the pass's earlier legs left: read under the slot
        now, end = time.monotonic(), self.t.run.budget.stop_after
        if left <= 0 or now >= end:
            return False
        self.budget = PassBudget(now, min(now + left, end))
        return True

    def end_leg(self) -> None:
        self.t.run.leg_time.left -= self.budget.elapsed()

    def stopping(self) -> bool:
        """The pass's leg time or its own end, or the leg's own writes spent; the pass's
        document bound is the live legs'."""
        return self.left <= 0 or self.budget.exhausted()

    def seed_users(self, users: Mapping[str, ArchiveUser]) -> None:
        """The export's names, in the order and bound a member lookup shows them."""
        if self.t.users.names:
            self.t.users.seed(
                {
                    u: Person(u, slack.member_name(a.display_name) or u, non_human=a.is_bot)
                    for u, a in users.items()
                }
            )

    async def judge(self, channel_id: str, item: ArchiveItem) -> Judged:
        """What live sync would write of an item at an address with no copy: the exclusion
        list, the message bound, the opt-out reaction, retention, the source's rules, the
        authors it excludes and its bot thread rule, then the messages the namespace's
        keep-out entries remove and the secret screen on the text the write would store.
        Nothing is written and nothing recorded in the gate's state. It reads the legal
        holds by address for a thread its cut-off would leave a part of and that started
        before it (`_cut`)."""
        t = self.t
        if item.uri in t.excluded:
            return Judged("excluded")
        if len(item.messages) > MAX_ITEM_MESSAGES:
            return Judged("too_large")  # live sync gives such an item up whole
        people = await self._named(item.messages) if _rules_need_names(t) else {}
        if item.kind == "thread":
            judged = await self._thread(channel_id, item, people)
        else:
            judged = self._day(channel_id, item, people)
        if judged.reason is not None:
            return judged
        policy = _turn_policy()
        refuse = policy.policy == "refuse"  # a masked or held value is still written
        if await discussion_writes.keeps_out(self.src):
            stored = await self._stored(channel_id, item, judged.kept, people)
            if stored is None:  # an entry erased the document at this address whole
                return Judged("excluded: person", dropped=judged.dropped)
            text, judged.kept_out = stored
            # An empty text holds no value: nothing rendered (the write refuses it), or the
            # strip rules left nothing.
            refused = (
                refuse and bool(text) and await asyncio.to_thread(_screen_refuses, policy, text)
            )
        else:
            refused = refuse and await self._render_refused(
                policy, channel_id, item, judged.kept, people
            )
        if refused:
            return Judged("secret_refused", dropped=judged.dropped, kept_out=judged.kept_out)
        return judged

    async def _thread(self, cid: str, item: ArchiveItem, people: Mapping[str, Person]) -> Judged:
        """A thread, decided by its root: the opt-out reaction on it keeps the thread out;
        a thread written past retention loses its messages before the cut-off `_cut`
        answers, and then those of the authors the source excludes, as a live write does;
        after the source's rules, one no person wrote in is kept out under the bot thread
        rule (`_bot_thread`)."""
        t, root = self.t, item.messages[0]
        if t.optout and root.get("ts") == item.thread_ts:
            if t.optout in slack_domain.reaction_names(root):
                return Judged("opted_out")
        cutoff = await self._cut(item)
        kept = tuple(_within(item.messages, cutoff))
        dropped: dict[SkipReason, int] = {}
        if lost := len(item.messages) - len(kept):
            dropped["retention"] = lost
        kept = self._without_excluded(kept, dropped)
        if not kept:
            return Judged(_first(dropped), dropped=dropped)
        listed = slack_domain.listing_meta(
            root,
            item_id=f"{cid}/{item.thread_ts}",
            address=item.uri,
            title=slack_domain.thread_title(
                t.name(cid), slack_domain.parse_ts(item.thread_ts) or t.now
            ),
            channel_id=cid,
            channel_name=t.name(cid),
            people=people,
        )
        # Its item time the last message's, as live retention reads a thread's.
        last = slack_domain.parse_ts(str(item.messages[-1]["ts"]))
        meta = replace(
            slack_domain.with_authors(listed, list(item.messages), people), item_time=last
        )
        if reason := t.gate.check(meta, final=False):
            return Judged(_gate_reason(reason), dropped=dropped)
        if await self._bot_thread(cid, item, kept, people):
            return Judged("bot_thread", dropped=dropped)
        return Judged(None, kept=kept, dropped=dropped, cutoff=cutoff)

    async def _cut(self, item: ArchiveItem) -> datetime | None:
        """The one retention cut-off a thread is judged, counted and written by: the turn's
        own, by its own held set and with no read, where it leaves the thread whole or
        leaves nothing of it; where it would leave a part, the cut-off a thread's write
        takes (`_rewrite_cutoff`): for a thread that started before the cut-off, from one
        read of the holds by address here, None while a hold keeps the thread as it is,
        and, for one that started at or after it, the turn's own with no read.
        HoldsUnreadable when that read fails."""
        t = self.t
        rewrites = t.gate.controls.rewrites_threads(t.src.kind)
        cutoff = t.cutoff() if rewrites and not t.held.covers(t.src.name, item.uri) else None
        left = len(_within(item.messages, cutoff))
        if 0 < left < len(item.messages):
            return await _rewrite_cutoff(t, item.uri)
        return cutoff

    def _day(self, cid: str, item: ArchiveItem, people: Mapping[str, Person]) -> Judged:
        """A channel-day: retention and a document rule judge it whole, the opt-out
        reaction and the rules each message, and then the authors the source excludes
        lose theirs, as a live write leaves them out."""
        t = self.t
        meta = slack_domain.day_meta(
            item_id=f"{cid}/day/{item.day.isoformat()}",
            address=item.uri,
            title=slack_domain.day_title(t.name(cid), item.day),
            channel_id=cid,
            channel_name=t.name(cid),
            item_time=slack_domain.parse_ts(str(item.messages[-1]["ts"])),
        )
        if reason := t.gate.check(meta, final=False):
            return Judged(_gate_reason(reason))
        drops = _Drops(t, cid, meta.item_time, people, None, record=False)
        dropped = drops.counts
        kept = self._without_excluded(tuple(m for m in item.messages if not drops(m)), dropped)
        if not kept:
            return Judged(_first(dropped), dropped=dropped)
        return Judged(None, kept=kept, dropped=dropped)

    async def _bot_thread(
        self,
        cid: str,
        item: ArchiveItem,
        kept: tuple[Mapping[str, Any], ...],
        people: Mapping[str, Person],
    ) -> bool:
        """Whether live sync's bot thread rule leaves the thread out (`_bot_only`): `kept`
        rendered as the write renders it, each member looked up as its render looks them
        up."""
        if self.t.bot_threads.keeps(cid, self.t.channel_name(cid), item.messages):
            return False
        people = people or await self.t.users.resolve(slack_domain.mentioned(kept))
        rendered = await asyncio.to_thread(self._rendered, cid, item, kept, people)
        return rendered is not None and slack_domain.bot_written(rendered)

    def _without_excluded(
        self, messages: tuple[Mapping[str, Any], ...], dropped: dict[SkipReason, int]
    ) -> tuple[Mapping[str, Any], ...]:
        """`messages` without those of the authors the source excludes, as `_render` leaves
        them out of a live write (a thread such an author started keeps the replies others
        wrote), each counted under `answer_app_post`."""
        entries = self.t.exclude_authors
        if not entries:
            return messages
        kept = tuple(m for m in messages if not slack_domain.excluded_author(m, entries))
        if lost := len(messages) - len(kept):
            dropped["answer_app_post"] = lost
        return kept

    async def _stored(
        self,
        cid: str,
        item: ArchiveItem,
        kept: tuple[Mapping[str, Any], ...],
        people: Mapping[str, Person],
    ) -> tuple[str, int] | None:
        """Under a keep-out entry, the text the write would store of `kept` and the turns
        the entries remove from it (`discussion_writes.as_stored`), with no write, audit
        row or wait row. None when an entry erased the document at the address whole,
        which keeps it out; '' for the text when nothing renders, which the write refuses
        with no one kept out. Members are named as the write names them: from `people`,
        the judge's lookup for the rules, else `_named`."""
        t = self.t
        people = people or await self._named(kept)
        rendered = await asyncio.to_thread(self._rendered, cid, item, kept, people)
        if rendered is None:
            return "", 0
        f = self._listing_item(cid, item, kept)
        # `as_stored` reads the item's text, turn map, title and meta, never its keys.
        out = _outgoing(
            t, f, item.uri, rendered, h="", read_at=t.now, reply_count=0, listing_sha256=""
        )
        text, kept_out = await discussion_writes.as_stored(t.src, out.item)
        return None if text is None else (text, kept_out)

    def _listing_item(
        self, cid: str, item: ArchiveItem, kept: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        """The item's listing item, as the write composes it from the messages it keeps."""
        if item.kind == "thread":
            return _thread_item(self.t, cid, item.thread_ts, str(kept[-1]["ts"]))
        return _day_file(self.t, cid, item.day, kept)

    async def _named(self, messages: Sequence[Mapping[str, Any]]) -> Mapping[str, Person]:
        """The people `messages` show, every lookup answered: a rule compares names, and a
        keep-out entry may match a name or an email alone, so a member shown by id could
        keep their words in."""
        with _paused_unread():
            return await self.t.users.resolve(slack_domain.mentioned(messages), strict=True)

    def _rendered(
        self,
        cid: str,
        item: ArchiveItem,
        kept: tuple[Mapping[str, Any], ...],
        people: Mapping[str, Person],
    ) -> Rendered | None:
        """`kept` rendered as the write renders the item, uncounted in the turn's figures.
        `kept` holds no message of an excluded author (`_without_excluded`), so the render
        leaves out what `_render` does."""
        return slack_domain.render(
            kept,
            item_type="slack_thread" if item.kind == "thread" else "slack_channel_day",
            channel_id=cid,
            channel_name=self.t.name(cid),
            team_url=self.t.auth.url,
            thread_ts=item.thread_ts,
            people=people,
            starter=item.messages[0] if item.kind == "thread" else None,
        )

    async def _render_refused(
        self,
        policy: screening.ScreenPolicy,
        cid: str,
        item: ArchiveItem,
        kept: tuple[Mapping[str, Any], ...],
        people: Mapping[str, Person],
    ) -> bool:
        """Whether `policy` refuses the text the write would store of `kept` under no
        keep-out entry: rendered, stripped of the boilerplate the source's profile strips
        (`source_profile.strip_for`, as `source_sync.write_document` strips it) and
        scanned, in one worker thread. With no strip rule a member the rules did not look
        up is shown by id: no name holds a credential, so the verdict is the one the write
        reaches. A strip rule may match the name a turn shows, so under one each member is
        named as the write names them, a failed lookup showing the id."""
        strip = await source_profile.strip_for(self.src)
        if strip is not None and not people:
            people = await self.t.users.resolve(slack_domain.mentioned(kept))

        def refused() -> bool:
            rendered = self._rendered(cid, item, kept, people)
            if rendered is None:
                return False
            text = rendered.text if strip is None else strip(rendered.text).text
            return bool(text) and _screen_refuses(policy, text)

        return await asyncio.to_thread(refused)

    async def write(
        self, channel_id: str, item: ArchiveItem, judged: Judged, *, job_id: str
    ) -> WriteOutcome:
        """`judged.kept` written at the item's address as live sync composes the address's
        document, by the same write, marked with `job_id` in `source_import_job`. The head
        is read first, as the write itself reads it: a copy this job wrote counts as
        written with no second write (a resumed day file), any other copy holds the
        address, and another writer's refuses it. Under a keep-out entry a name that cannot
        be read pauses the leg before the write, which removes the person's messages. A
        write the store or the source's rules refuse is counted by its reason, and the
        turn's errors go on."""
        t = self.t
        # not served: whose copy the address holds and which import wrote it
        with sequential_reads():  # a replica behind this job's last write would say free
            head = await documents.get_one(t.src.org, t.ns, item.uri)
        if head is not None:
            if not sync.ours(t.src, head):
                return "write_refused"
            held = str(json_object(head.metadata).get("source_import_job") or "")
            if held == job_id:
                return "written"
            return "already_imported" if held else "exists_live"
        f, rendered, replies, listing = await self._composed(channel_id, item, judged)
        if rendered is None:
            return "write_refused"
        await sync.require_current(t.src)
        out = _outgoing(
            t,
            f,
            item.uri,
            rendered,
            h=_hash(f, rendered),
            read_at=t.now,
            reply_count=replies,
            listing_sha256=listing,
            import_job=job_id,
        )
        self.left -= 1
        try:
            written = await _write_item(t, out)
        except SecretRefusedError:
            return "secret_refused"
        except QuotaExceededError:
            self.org_room = 0  # the org reached its limit since the leg read it
            return "org_full"
        except (ChecksRequiredError, ValidationError):
            return "write_refused"
        if not written:
            return "write_refused"
        if self.copies is not None:  # read by `held` before any write
            self.copies[item.uri] = job_id
        t.result.changed += 1
        if isinstance(t.result.room, int):
            t.result.room -= 1
        return "written"

    async def _composed(
        self, cid: str, item: ArchiveItem, judged: Judged
    ) -> tuple[dict[str, Any], Rendered | None, int, str]:
        """The item as live sync composes it: its listing item, its render, its reply
        count and its listing key. A thread renders its messages from the cut-off its
        judgement took (`judged.cutoff`), with no read of the legal holds, its root's
        writer its author, as a thread's write does; a channel-day renders the messages
        the judge kept. Under a keep-out entry every name the document shows is read, as
        the judge read them, and one that cannot be read pauses the leg."""
        t, strict = self.t, await discussion_writes.keeps_out(self.src)
        f = self._listing_item(cid, item, judged.kept)
        if item.kind == "thread":
            with _paused_unread():
                rendered = await _render(
                    t,
                    cid,
                    item.messages,
                    "slack_thread",
                    item.thread_ts,
                    cutoff=judged.cutoff,
                    strict=strict,
                )
            return f, rendered, _reply_count(item.messages), ""
        kept = judged.kept
        with _paused_unread():
            rendered = await _render(t, cid, kept, "slack_channel_day", "", strict=strict)
        # A name not read is looked up again by a later listing, as a live day's is.
        failed = slack_domain.mentioned(kept) & t.users.failed
        return f, rendered, 0, "" if failed else slack_domain.listing_sha256(f["name"], kept)

    async def request_turn(self) -> None:
        # Imported here: push setups import the source ops this module's callers import.
        from server.knowledge.app import source_push

        await source_push.ask_sync(self.src)

    def progressed(self) -> None:
        self.t.result.continues = True

    def on_hold(self, uri: str) -> bool:
        """Whether a legal hold keeps the address: one the turn found deferred, or one the
        turn's held set covers."""
        t = self.t
        return uri in t.deferred or bool(t.held.covers(t.src.name, uri))

    def spend_removal(self) -> bool:
        """One of the leg's own allowance for an undo's removal; False once it is spent.
        The pass's document bound is the live legs'."""
        if self.left <= 0:
            return False
        self.left -= 1
        return True

    async def retire(self, uri: str, *, revision: int) -> bool:
        """The copy at `uri` retired at `revision`, restorable as any retired copy is:
        False when a live write moved it past that revision, a hold keeps it, or it is no
        longer the source's. The undo's decision is on the job, so no removal record is
        written. The leg is the turn's last and runs one job, so no later read of the
        turn's copies needs the retired one taken out."""
        t = self.t
        if not await sync.retire(t.src, uri, decided=None, expected_revision=revision):
            return False
        t.result.removed += 1
        return True


def _turn_policy() -> screening.ScreenPolicy:
    """The policy this turn's writes screen under (`_kind_turn` binds it). Outside a bound
    turn no item is judged, as no write is screened there."""
    policy = screening.turn_policy()
    if policy is None:
        raise RuntimeError("the archive judge runs outside a sync turn's screen")
    return policy


def _screen_refuses(policy: screening.ScreenPolicy, text: str) -> bool:
    """Whether `policy` refuses `text`, in a worker thread. A detector failure holds a
    write's text (`screening`), never refuses it, so the item stays planned."""
    try:
        found = screen.scan(
            text, policy=policy.policy, allow=policy.allow, hidden_reasons=False, hold_key=None
        )
    except Exception as e:  # noqa: BLE001 — a detector failure holds the text, as a write's screen does
        log.warning(
            "archive import: the detector failed (%s); the text would be held", type(e).__name__
        )
        return False
    return bool(found.refused)


def _first(counts: Mapping[SkipReason, int]) -> SkipReason:
    """The reason that dropped the most messages, the first by name on a tie."""
    return min(counts, key=lambda r: (-counts[r], r))


def _record_follow(t: _Turn) -> None:
    """The turn's cursors, rounds, follow times, purge queues and the copies it kept beyond
    Slack's history, into its state."""
    state = t.result.kind_state
    state["slack_channel_cursor"] = t.channel_cursor
    state["slack_walk_cursor"] = t.walk_cursor
    for key, r in t.rounds.items():
        state[key] = r
    for key, name in CHECKED_KEY.items():
        state[name] = _checked_at(t.rounds[key])
    walked = _changes_reflected(t)
    state["slack_changes_reflected_at"] = walked
    state["full_listed_at"] = walked
    state["slack_purge_below"] = _bounded(t.purge_below, t.now)
    state["slack_purge_whole"] = t.purge_whole
    state[BEYOND_KEPT] = len(t.beyond)
    state[BOT_THREADS_SEEN] = _left_out_state(t)
    state[BOT_THREADS_LISTS] = (
        _lists_key(t.bot_threads, t.exclude_authors, t.gate.controls.retention_days)
        if t.bot_threads.exclude
        else ""
    )
    _note_channels(t)


def _note_channels(t: _Turn) -> None:
    """The channels as the source's containers (`source_sync.TurnResult.container`), beyond
    the ones its legs read or failed on: the channel of each waiting thread or day, from
    its file id, one whose failure the turn's end has yet to charge (`waited`) included,
    and each channel whose status stops its reading, `stopped`, unless its lookup failed
    this turn: that one stays `failing`. A readable channel the legs did not reach keeps
    its stored entry. The source's channels are its channel items and the ones
    its follow and propose items read, as the last resolution left them when this turn's
    failed or did not read the app's whole listing (`unresolved`); a turn stopped short
    did not learn them all, so it drops no entry."""
    result = t.result
    result.listed_in = {
        fid: cid
        for fid in (*result.waits, *result.waited)
        if (cid := fid.split("/", 1)[0]) in t.items
    }
    current = set(t.items)
    if t.unresolved:
        current.update(cid for cid, e in t.entries.items() if e["follow"] == "reading")
    for cid in current - t.failing:
        if (status := t.entries[cid]["status"]) != "ok":
            result.container(cid, name=t.name(cid), health="stopped", error=status)
    if not t.stopped:
        result.container_ids = frozenset(current)


__all__ = [
    "APP_CHANNEL_PAGES",
    "CHECKED_KEY",
    "FOLLOW_CHANNEL_PAGES",
    "FOLLOW_LOOKUPS",
    "HISTORY_PAGES_PER_CHANNEL",
    "OLDER",
    "REACTIONS_LOST",
    "RECENT",
    "RETURNS",
    "RETURNS_PER_TURN",
    "RETURNS_ROUND_S",
    "SLACK_TURN_SHARE",
    "ParticipantsUnreadable",
    "stored_of",
    "thread_behind",
    "thread_removed",
    "turn",
]
