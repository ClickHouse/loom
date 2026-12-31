"""One sync turn of a `linear` source of team or workspace items: its teams' issues with
their comments, and the projects, project updates, project documents and customer
requests its items name (`include`), read over the tracker's GraphQL API
(`server.clients.linear`). The pass, its bounds, the waits and the state it records are
`server.knowledge.app.source_sync`'s; a source of project items has its own turn
(`source_sync_linear`).

Before anything is asked of the tracker, a turn of a source whose items name customer
requests reads the namespace's classification: while the namespace is not restricted,
none is read and their copies are handed to the privacy removal, so a turn the tracker
stops still removes them.

Each turn reads the source's teams. A team whose visibility is not public is withheld,
unless the source was added to read private teams (`kind.private_reads`): its issues are
never read, and the copies it held while it was public are handed to the
privacy removal, `TEAM_REMOVALS_PER_TURN` a turn from one page of their addresses, a held
one deferred; a page whose every copy is deferred moves the next turn on. A team known
private stays so for its copies until none is left, though it leaves the team listing or
the source's items. Once a team turns private, each copy of the other data sets its item
names is looked up within the public teams that still read the set, and one they no
longer reach is handed to the privacy removal as well. A team the listing lacks has one
of its issues asked for: when the key sees none, the team is deleted or private to
accounts the key's is not among, and it is taken as private, which fails closed. One
whose issues the key still sees is not visible this turn; its copies stay until their
own lookups say otherwise.

Issues are read by streams, newest change first. A team whose issues were never read
whole has its own stream from the start; once that stream ends with nothing waiting the
team joins the source's shared stream, which reads every such team's changes since its
stamp. Before its issues a stream reads the comments changed since its comment stamp:
a comment's change need not move its issue's own time, so each page of comments has
the issues it names read again by id, their revision the later of the two. A stream
that stops keeps the cursor of the page it was reading, and its stamp moves only once
its last page was handled with nothing waiting, to the newest change its first page
showed, never past that read's start less the skew margin.

An issue whose stored copy has the listed revision is skipped without a fetch; a
changed one has every comment read and, once every live process writes event turns, its
history in the source's `issue_event_fields`, the newest page of it with the first page
of comments and the rest after (`linear.issue_history`), and is written through
`native_write`, so the namespace's speaker suppression and keep-out apply to every
write. Its revision carries the digest of those fields once they are not the default
(`kind.history_digest`): while the digest the last whole full listing recorded differs,
each turn is full, and its listing fetches again every issue whose copy carries another,
so a changed list writes each stored issue again. An issue a stream shows in the trash
is retired at once, decided by its own record (`lookup`), and one archived is kept,
marked archived, or retired when the source says so (`archived`, decided by that
`rule`); either is written again once it comes back. Each other data set has a stream
of its own over the visible teams whose items name it. A full turn reads every copy of
the source; an incremental one counts them by team and data set and reads a page's
copies as it reaches them.

An issue moved out of the teams the turn reads leaves their streams, so before them a
turn reads the moves stream: the issues changed in every other team since its stamp, by
id and team alone. The copy of one now in a private team is handed to the privacy
removal; one moved into a public team is the full listing's, and so is one moved into a
team the key cannot open, which no stream shows. On a source in the mirror the moves
stream also reads the teams whose own stream has not ended, so the copy of an issue
moved into such a private team goes as well, and that team's streams write it back.

A full turn (`source_sync.full_due`, or a full sync request) lists every id of each
team whose issues were read whole and of each data set the turn read, oldest listing
first while the pass lasts, and counts a withheld team's issues. Each team or data set
listed whole is settled before the next is listed: `source_sync.retire_absent` retires
its copies the listing lacks once a lookup reports them gone (trashed, out of every team
that reads them, or, a node of another data set, not found; an archived one stays), and
its listed ids with no copy, or changed after their copy, are fetched again. An issue a
lookup finds in a private team, or does not find, as one deleted or moved into a team
the key cannot open looks, is handed to the privacy removal instead. A team the team
listing lacks has each copy looked up the same way. A copy whose team or data set the
source no longer reads is retired with its removal record, unless a hold covers it.

Every `knowledge_source_linear_comment_reconcile_days` a team whose issues the turn reads
has the comments of its stored issues listed by id, a slice of issues at a time, and each
stored issue whose comment count differs is fetched and written again: a comment deleted
upstream moves neither its issue's time nor the comment stream. A team the pass ends in
goes behind the other due teams and resumes at the slice it stopped in.

A source added to read private teams for their members lives in the namespace's mirror
(`source_sync_connected.turn` runs this turn there): each team's copies carry its access
list, `anyone` for a public team and the members a private team's read gave, or unread,
which admits nobody, when they could not be read. Every turn reads private teams'
members in a cycle that goes on from where the last turn's reads stopped, until
`source_sync_mirror.MEMBERS_SHARE_LEFT` of what was left of the pass is left, and brings
every copy's list up to date, no copy embedded again. A team the reads did not reach
keeps its copies' lists, and its issues written that turn admit nobody until the next
turn reads it first. A list widens only on a turn whose moves stream and shared issue
stream ran to their end, and never on a copy older than its issue. A copy whose issue
moved into another private team, and which the turn does not write again (its write held
for checks, given up, or waiting for a retry), is handed to the privacy removal, as one
moved out of the teams the turn reads is: its list is the old team's, which admits
readers the new team may not, and a later write puts the issue back as a new copy. A
copy the privacy removal leaves for a later turn admits nobody meanwhile, and one a hold
deferred never widens while the hold lasts, nor does any copy on a turn that could not
read the deferrals. A member who leaves is no longer admitted once the cycle reaches the
team. A turn whose moves stream and shared issue stream ran to their end writes the
listing row with the start its member reads vouch for: its own once it read every team,
or that of the turn that began the cycle it ended; a turn whose streams the pass cut
keeps that start for the next turn whose streams end. A team's own stream, a full
listing or a comment reconcile the pass cuts holds no row back, and a publication owed
when the turn read the copies leaves the cycle as it was. The other data sets are read
through the public teams alone and admit anyone, and a customer request on an issue of a
team not known public is left out. A source added to read them for the namespace, which
a person attested, writes a private team's issues as a public team's.
"""

from __future__ import annotations

import bisect
import contextlib
import functools
import hashlib
import itertools
import logging
import time
from collections import Counter
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from operator import itemgetter
from typing import Any, Literal

from server.auth.directory import ClassificationUnavailable
from server.clients import linear
from server.clients._checked_access import Credential
from server.code.app.index.pass_budget import PassBudget
from server.core import instances
from server.core.ch import sequential_reads
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import ChecksRequiredError, EmbeddingRouteHeld, ValidationError
from server.identity.app import namespace_classification
from server.knowledge.app import (
    document_removals,
    document_state,
    legal_holds,
    mirror_readiness,
    native_write,
    source_sync_mirror,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import access_list, failures, kinds, source_fields
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES, ItemMeta
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.kinds.issues import EVENT_FIELDS_KEY, NO_HISTORY, IssueHistory
from server.knowledge.domain.kinds.linear import (
    TEAM_ARCHIVED,
    TEAM_NOT_VISIBLE,
    TEAM_OK,
    TEAM_PRIVATE,
    TEAM_READ,
    TEAM_SETTLED,
)
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.linear_address import ADDRESS_PREFIX
from server.knowledge.domain.removals import Mechanism
from server.knowledge.domain.sources import (
    LINEAR_DATA_SETS,
    MIRRORED_ACCESS,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    data_sets,
    home,
    json_object,
    mirror_uri_suffix,
)
from server.knowledge.store import documents
from server.knowledge.store import sources as store
from server.observability.metrics import record_issue_events_folded
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

TEAM_REMOVALS_PER_TURN = 500  # not a setting: one turn's removal slice
ORG, TEAMS, STREAMS, SETS, MOVES, REMOVALS = (
    kind.ORG_STATE,
    kind.TEAMS_STATE,
    kind.STREAMS_STATE,
    kind.SETS_STATE,
    kind.MOVES_STATE,
    kind.REMOVALS_STATE,
)
_CUSTOMER_REQUESTS = "customer_requests"
_RESCOPE = "rescope"  # a team entry's mark: it turned private, and `_rescope` is owed
# A team entry's mark: when a turn stopped in its comment reconcile, which puts it behind
# the other due teams.
_RECONCILE_CUT = "reconcile_cut"
# A team entry's mark: the address of the last stored issue its reconcile under way
# counted, where the next turn resumes it.
_RECONCILE_AFTER = "reconcile_after"
# The history digest of the issues the last whole full listing wrote (`kind.history_digest`):
# while the source's differs, every turn is full.
HISTORY_DIGEST = "history_digest"
# A private team's `acl_state` on a source that keeps its copies for its members.
ACL_OK, ACL_UNREAD, ACL_OVER_LIMIT = "ok", "unread", "members_over_limit"
_DROPPED = "dropped"  # the scan of `_retire_dropped`, besides one per container
CLASSIFICATION_UNREAD = "classification_unread"

Nodes = list[dict[str, Any]]
Page = Callable[[str, str], Awaitable[tuple[Nodes, str]]]
IdPage = Callable[[str], Awaitable[tuple[Nodes, str]]]
Gone = Callable[[str], Awaitable[bool | None]]


@dataclass
class _Turn:
    """One turn's reads and counts."""

    src: KnowledgeSource
    run: sync.Pass
    result: sync.TurnResult
    key: Credential = ""  # set once the credential opens
    org_id: str = ""
    teams: dict[str, dict[str, str]] = field(default_factory=dict)
    streams: dict[str, dict[str, str]] = field(default_factory=dict)
    sets: dict[str, dict[str, str]] = field(default_factory=dict)
    moves: dict[str, str] = field(default_factory=dict)  # the moves stream's state
    # Where each removal scan's next page starts (`_addresses_of`): as the turn found them,
    # and as it leaves those it ran.
    resume: dict[str, str] = field(default_factory=dict)
    scans: dict[str, str] = field(default_factory=dict)
    copies: list[dict[str, str]] = field(default_factory=list)  # every copy, on a full turn
    stored: dict[str, dict[str, str]] = field(default_factory=dict)  # searchable, by file id
    read_at: set[str] = field(default_factory=set)  # the addresses `_priors` read
    counts: dict[str, int] = field(default_factory=dict)  # copies per team or data set
    # The teams whose issues the turn reads: visible, public and named for issues.
    readable: list[str] = field(default_factory=list)
    reading: frozenset[str] = frozenset()  # the same, for a lookup
    # The teams named for issues the listing lacks whose issues the key still sees.
    unseen: frozenset[str] = frozenset()
    read_sets: list[str] = field(default_factory=list)  # the other data sets read
    handled: set[str] = field(default_factory=set)  # the ids `sync_item` saw this turn
    wrote: dict[str, set[str]] = field(default_factory=dict)  # container -> ids written
    removed: Counter[str] = field(default_factory=Counter)  # container -> removed for privacy
    moved: list[str] = field(default_factory=list)  # issue copies a lookup found private or lost
    written: int = 0
    # Customer requests are read: the namespace is restricted; None when its classification
    # is unread.
    restricted: bool | None = False
    deferred: set[str] | None = None  # the source's addresses a hold deferred, read once
    stopped: bool = False  # a rate limit or a refused credential ended the turn
    # The turn reads every copy: a full turn, or any turn of a source in the mirror.
    every: bool = False
    started: datetime = field(default_factory=utc_now)
    # Each private team's members this turn, on a source in the mirror; None when they
    # could not be read.
    members: dict[str, tuple[str, ...] | None] = field(default_factory=dict)
    # Where the member reads stand across turns, on a source in the mirror; the first
    # private team this turn's reads did not reach, where the next turn goes on, and the
    # teams from it on, whose copies keep their lists (`_read_members`).
    cycle: source_sync_mirror.ListsCycle = source_sync_mirror.ListsCycle("", "")
    stopped_at: str | None = None
    unreached: frozenset[str] = frozenset()
    # Ids whose copy the turn found older than its node, or moved out of the teams it
    # reads, and did not write: a list refresh never widens such a copy's list.
    behind: set[str] = field(default_factory=set)
    # Addresses the privacy removal left for a later turn (`_remove_for_privacy`): such a
    # copy may still hold the list of a team its issue left, so a list refresh makes it
    # admit nobody until the removal takes it.
    left: set[str] = field(default_factory=set)
    # The moves stream and the shared issue stream ran to their end, so each issue that
    # changed team since their stamps was handled: only then may a list refresh widen a
    # list, or the listing row vouch for the lists. A team's own stream need not end: on
    # a source in the mirror the moves stream reads its team.
    ended: bool = False
    # Issues a lookup found archived, which the source retires (`rule`).
    ruled: set[str] = field(default_factory=set)
    reconciled: int = 0  # teams whose stored issues' comments were all counted
    # The fields of each written issue's history the turn reads; () reads none.
    history: tuple[str, ...] = ()
    # The digest of the source's history fields its issues' revisions carry, and the one
    # the last whole full listing recorded (`HISTORY_DIGEST`).
    digest: str = ""
    listed_digest: str = ""
    events: int = 0  # field changes the turn's written issues hold
    events_folded: int = 0  # and those their documents leave out
    # Which publication was owed when a source in the mirror read its copies, empty when
    # none (`documents.publications_owed`): a head not in ClickHouse yet was not among
    # them, so the turn vouches for no list.
    owed: Literal["parked", "owed", ""] = ""
    # A team's copies in the mirror name the team as their list's origin: only once every
    # live process reads the key, since an older build reads a list holding it as unread.
    # None while the fleet could not be read: a copy keeps the origin it holds.
    origins: bool | None = False

    @property
    def mirrored(self) -> bool:
        return self.src.access == MIRRORED_ACCESS

    @functools.cached_property
    def by_container(self) -> dict[str, list[dict[str, str]]]:
        """Every copy the turn read (`copies`) by team or data set, each list in address
        order: grouped once, after the read."""
        grouped: dict[str, list[dict[str, str]]] = {}
        for c in sorted(self.copies, key=itemgetter("source_uri")):
            grouped.setdefault(c["source_container"], []).append(c)
        return grouped

    def uri(self, address_kind: kind.AddressKind, node_id: str) -> str:
        """Where the source stores the node: its address, with the source's suffix in
        the mirror."""
        return sync.bound_source_uri(self.src, kind.address(self.org_id, address_kind, node_id))


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """Remove the customer requests of a namespace no longer restricted, read the teams,
    look into those the listing lacks, remove what turned private, read every stream, list
    every id on a full turn, and retire what the source no longer reads; the turn's state
    goes into the sync state whatever its ending."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    t = _Turn(
        src,
        run,
        result,
        cycle=source_sync_mirror.ListsCycle.of(detail),
        digest=kind.history_digest(kinds.option(src, EVENT_FIELDS_KEY)),
        listed_digest=str(detail.get(HISTORY_DIGEST) or ""),
    )
    # A changed list of history fields changed every issue's revision.
    result.full = bool(detail.get("full")) or sync.full_due(detail) or t.digest != t.listed_digest
    sync.start_waits(result, detail)
    t.every = result.full or t.mirrored
    t.streams = _entries(detail.get(STREAMS))
    t.sets = _entries(detail.get(SETS))
    t.moves = _strings(detail.get(MOVES))
    t.resume = _strings(detail.get(REMOVALS))
    await _classify(t)
    if (key := await sync.open_credential(src, result, run)) is None:
        return result
    t.key = key
    try:
        t.org_id = str(detail.get(ORG) or "") or await linear.organization_id(t.key)
        listed = await linear.teams(t.key, kind.team_ids(src))
    except linear.LinearError as e:
        _failed(t, e)
        return result
    await _read_copies(t)
    t.history = await sync.issue_history_fields(src)
    held = {c for c, n in t.counts.items() if n}
    reads = bool(kind.private_reads(src))
    t.teams = _teams(src, listed, _entries(detail.get(TEAMS)), held, reads=reads)
    try:
        for team_id, entry in t.teams.items():
            if entry["status"] == TEAM_NOT_VISIBLE and not entry["private"] and not t.stopped:
                await _look_into(t, team_id)
            if entry["private"] and team_id in held and entry["status"] not in TEAM_READ:
                await _privacy_remove(t, team_id)
        named = _issue_teams(src, t.teams)
        t.readable = [i for i in named if t.teams[i]["status"] in TEAM_READ]
        t.reading = frozenset(t.readable)
        t.unseen = frozenset(
            i
            for i in named
            if t.teams[i]["status"] == TEAM_NOT_VISIBLE and not t.teams[i]["private"]
        )
        if t.mirrored and not t.stopped:
            await _read_members(t)
        if not t.stopped and await _rescope(t) and await _read_streams(t):
            if result.full:
                await _full_listing(t)
            if not t.stopped:
                await _reconcile_comments(t)
        await _retire_dropped(t)
        if t.mirrored and not t.stopped:
            await _refresh_lists(t)
    finally:
        _record(t)
    return result


async def _read_copies(t: _Turn) -> None:
    """A full turn, and every turn of a source in the mirror, whose lists it refreshes,
    reads every copy, a source in the mirror once it has asked whether a publication is
    owed (`t.owed`) and whether its lists may name their team (`t.origins`); an
    incremental one counts them by team and data set, and reads a page's copies as it
    reaches them (`_priors`)."""
    if t.mirrored:
        suffix = mirror_uri_suffix(t.src.source_id)
        t.owed = await documents.publications_owed(t.src.org, t.src.mirror, suffix)
        t.origins = await instances.fleet_state_cached(access_list.LIST_ORIGIN_MIGRATION)
    if t.every:
        # A replica behind the last turn would hide a copy or show an older list.
        with sequential_reads():
            t.stored = await sync.stored_copies_with_room(t.src, t.result)
        t.copies = list(t.result.copies or ())
        t.counts = Counter(c["source_container"] for c in t.copies)
    else:
        t.counts = await store.container_counts(t.src.org, *home(t.src))


async def _priors(t: _Turn, uris: Iterable[str]) -> None:
    """Read into `t.stored` the searchable copies at `uris` an incremental turn has not
    read yet; a turn that reads every copy read them all."""
    if t.every:
        return
    wanted = [u for u in dict.fromkeys(uris) if u not in t.read_at]
    if wanted:
        t.read_at.update(wanted)
        t.stored.update(await sync.stored_copies_with_room(t.src, t.result, listed=wanted))


def _strings(raw: Any) -> dict[str, str]:
    """A stored map of strings; anything else reads as none."""
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def _entries(raw: Any) -> dict[str, dict[str, str]]:
    """A stored map of entries, each a map of strings; anything else reads as none."""
    if not isinstance(raw, dict):
        return {}
    return {str(k): _strings(entry) for k, entry in raw.items() if isinstance(entry, dict)}


def _teams(
    src: KnowledgeSource,
    listed: Nodes,
    stored: Mapping[str, dict[str, str]],
    held: Collection[str],
    *,
    reads: bool = False,
) -> dict[str, dict[str, str]]:
    """Each team's entry from this turn's listing: a team item the listing lacks is not
    visible and keeps what its entry held, as does a workspace's team while copies hold
    it (`held`), and a private team the source no longer names, whose copies are the
    privacy removal's, or, on a source that `reads` private teams, retired with the
    team's item. A private team is withheld unless the source `reads` them. A team that
    turns private is marked until what only it reached is looked up (`_rescope`). A team
    whose issues the turn does not read loses its settled stream, so reading them again
    starts with the team's own."""
    found = {str(n["id"]): n for n in listed}
    items = kind.team_ids(src)
    wanted = list(found) if items is None else list(items)
    wanted += [
        i
        for i in stored
        if i not in wanted and i in held and (items is None or stored[i].get("private"))
    ]
    named = kind.issue_teams(src)
    teams: dict[str, dict[str, str]] = {}
    for team_id in wanted:
        entry = dict(stored.get(team_id) or {})
        node = found.get(team_id)
        if node is None:
            entry["status"] = TEAM_NOT_VISIBLE
        else:
            private = kind.team_private(node.get("visibility"))
            if not private:
                entry.pop(_RESCOPE, None)
            elif entry.get("private") == "":
                entry[_RESCOPE] = "1"
            if private and not reads:
                status = TEAM_PRIVATE
            else:
                status = TEAM_ARCHIVED if node.get("archivedAt") else TEAM_OK
            entry.update(
                name=str(node.get("name") or ""),
                key=str(node.get("key") or ""),
                private="1" if private else "",
                status=status,
            )
        entry.setdefault("name", "")
        entry.setdefault("key", "")
        entry.setdefault("private", "")
        entry.setdefault("withheld", "")
        entry.setdefault("listed_at", "")
        if entry["status"] not in TEAM_READ or (named is not None and team_id not in named):
            entry.pop(TEAM_SETTLED, None)
        teams[team_id] = entry
    return teams


def _issue_teams(src: KnowledgeSource, teams: Mapping[str, dict[str, str]]) -> list[str]:
    """The source's teams whose items name issues, in the source's order."""
    named = kind.issue_teams(src)
    return list(teams) if named is None else [i for i in named if i in teams]


def _set_teams(t: _Turn, data_set: str) -> list[str]:
    """The visible teams the turn reads `data_set` through (`kind.reads_set_team`, which a
    fresh read of a project document shares): of those whose items name it, the public
    ones, and on a source that attested its private teams those too. On a source in the
    mirror a private team reaches no other data set: those copies admit anyone."""
    return [
        i
        for i, entry in t.teams.items()
        if entry["status"] in TEAM_READ
        and kind.reads_set_team(t.src, data_set, i, private=bool(entry["private"]))
    ]


def _failed(t: _Turn, e: linear.LinearError) -> str:
    """A failed read: `stop` for a rate limit or a refused credential, which end the
    turn, else `failed` (the turn fails and reads on)."""
    if isinstance(e, linear.RateLimited):
        t.result.fail("rate_limited", "rate_limited")
    elif isinstance(e, linear.CredentialRefused):
        t.result.fail("credential_invalid", "the tracker refused the credential; rotate it")
    else:
        t.result.fail("failed", sync.client_error(e))
        return "failed"
    t.stopped = True
    return "stop"


def _cut(t: _Turn) -> bool:
    """Whether the pass's bound stops the turn here (marked)."""
    if bound := t.run.cut_by():
        t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
        return True
    return False


def _skewed_now() -> str:
    return sync.stamp_of(utc_now() - timedelta(seconds=sync.STAMP_SKEW_S))


def _digest(team_ids: Iterable[str]) -> str:
    """A stream's scope, which changes with the teams its filter names."""
    return hashlib.sha256(",".join(sorted(team_ids)).encode()).hexdigest()[:16]


async def _each(nodes: Nodes, handle: Callable[[dict[str, Any]], Awaitable[str]]) -> str:
    """`handle` each node in order: `stop` at the first that stops the turn, else
    `waited` when one waited, else `ok`."""
    waited = False
    for node in nodes:
        out = await handle(node)
        if out == "stop":
            return out
        waited = waited or out == "waited"
    return "waited" if waited else "ok"


# Streams.


async def _read_streams(t: _Turn) -> bool:
    """Read the moves stream, each issue stream, then each other data set's; False when
    the turn stopped. `t.ended` says whether the moves stream and the shared issue stream
    ran to their end: on a source in the mirror the moves stream also reads the teams
    whose own stream has not ended, which may take many passes."""
    settled = [i for i in t.readable if t.teams[i].get(TEAM_SETTLED)]
    ended = True
    if t.readable:
        out = await _moves(t, settled if t.mirrored else t.readable)
        if out == "stop":
            return False
        ended = out == "done"
    base = "*" if kind.team_ids(t.src) is None else "teams"
    scopes = ([(base, settled)] if settled else []) + [
        (f"team:{i}", [i]) for i in t.readable if not t.teams[i].get(TEAM_SETTLED)
    ]
    # A team's own stream that starts reads its issues from their start: the source's
    # first streams list it from its start, and a later team's goes on with the listing.
    if any(name not in t.streams for name, _ in scopes if name != base):
        t.result.walk_began = not t.streams
        t.result.item_began = True
    t.streams = {name: t.streams.get(name) or {} for name, _ in scopes}
    t.ended = ended and not settled  # a shared stream, the first scope, decides it below
    for name, team_ids in scopes:
        if _cut(t):
            return False
        out = await _scope(t, t.streams[name], team_ids)
        if out == "stop":
            return False
        if name == base:
            t.ended = ended and out == "done"
        elif out == "done" and t.streams[name].get("stamp_issues"):
            _settle(t, team_ids[0], base)
    wanted = [d for d in data_sets(t.src) if d != "issues"]
    t.sets = {d: t.sets.get(d) or {} for d in wanted}
    for data_set in wanted:
        if _cut(t):
            return False
        if data_set == _CUSTOMER_REQUESTS and not t.restricted:
            continue
        t.read_sets.append(data_set)
        if await _data_set(t, data_set) == "stop":
            return False
    return True


def _settle(t: _Turn, team_id: str, base: str) -> None:
    """A team's own stream ended: it joins the shared stream, whose stamps go back to the
    team's when those are older, so no change between them is missed."""
    own = t.streams.pop(f"team:{team_id}")
    shared = t.streams.get(base)
    if shared is None:
        t.streams[base] = {k: own[k] for k in ("stamp_issues", "stamp_comments") if k in own}
    else:
        for k in ("stamp_issues", "stamp_comments"):
            shared[k] = min(shared.get(k, ""), own.get(k, ""))
        # Its filter changes: a cursor of the old one is no good.
        _forget_run(shared, "_issues", "_comments")
    t.teams[team_id][TEAM_SETTLED] = "1"


def _forget_run(state: dict[str, str], *suffixes: str) -> None:
    """End the runs of the streams `state` keeps under `suffixes`."""
    for suffix in suffixes:
        for k in ("cursor", "top", "waited"):
            state.pop(f"{k}{suffix}", None)


async def _stream(
    t: _Turn,
    state: dict[str, str],
    page: Page,
    handle: Callable[[Nodes], Awaitable[str]],
    suffix: str = "",
) -> str:
    """Read one newest-first stream from where its run stopped, `handle` answering each
    page (`ok`, `waited` or `stop`), its keys in `state` ending in `suffix`: `done` once
    its last page was handled, `failed` when a page could not be read (the run starts over
    next turn), `stop` when the turn must stop, the cursor of the page being read kept.
    Its stamp moves when a run ends with nothing waiting."""
    stamp_key, cursor_key, top_key, waited_key = (
        f"{k}{suffix}" for k in ("stamp", "cursor", "top", "waited")
    )
    stamp = state.get(stamp_key, "")
    since = stamp if sync.valid_stamp(stamp) else ""
    after = state.get(cursor_key, "")
    while True:
        if _cut(t):
            return "stop"
        started = utc_now()
        try:
            nodes, cursor = await page(since, after)
        except linear.LinearError as e:
            out = _failed(t, e)
            if out == "failed":
                _forget_run(state, suffix)
            return out
        if not after:
            # The run's first page holds its newest change; a run starting over waits anew.
            newest = kind.later(*(str(n.get("updatedAt") or "") for n in nodes))
            state[top_key] = sync.capped(newest, started) if nodes else _skewed_now()
            state.pop(waited_key, None)
        out = await handle(nodes)
        if out == "stop":
            return out
        if out == "waited":
            state[waited_key] = "1"
        if not cursor:
            break
        after = state[cursor_key] = cursor
    if not state.get(waited_key) and state.get(top_key):
        state[stamp_key] = max(state[top_key], since)
    _forget_run(state, suffix)
    return "done"


async def _scope(t: _Turn, state: dict[str, str], team_ids: list[str]) -> str:
    """One scope's comment stream, each page's issues read again by id, then its issue
    stream: `done`, `failed` or `stop`, as `_stream` answers for its issues."""
    if not sync.valid_stamp(state.get("stamp_comments", "")):
        # A new stream reads its issues whole, comments and all: only later comment
        # changes need its comment stream.
        state["stamp_comments"] = _skewed_now()

    def comments(since: str, after: str) -> Awaitable[tuple[Nodes, str]]:
        return linear.comment_page(t.key, kind.comment_filter(team_ids, since), after)

    def issues(since: str, after: str) -> Awaitable[tuple[Nodes, str]]:
        return linear.issue_page(t.key, kind.issue_filter(team_ids, since), after)

    if await _stream(t, state, comments, functools.partial(_commented, t), "_comments") == "stop":
        return "stop"
    return await _stream(t, state, issues, functools.partial(_issues, t), "_issues")


async def _commented(t: _Turn, comments: Nodes) -> str:
    """Read again by id the issues a page of comments names that the turn has not
    handled, each revised to its comments' latest change: `ok`, `waited` (one waits, or
    they could not be read, so the comment stamp stays) or `stop`."""
    hints: dict[str, str] = {}
    for c in comments:
        issue = c.get("issue")
        issue_id = str(issue.get("id") or "") if isinstance(issue, dict) else ""
        if linear.valid_id(issue_id) and issue_id not in t.handled:
            hints[issue_id] = kind.later(hints.get(issue_id, ""), str(c.get("updatedAt") or ""))
    if not hints:
        return "ok"
    try:
        nodes = await linear.issue_lookup(t.key, kind.ids_filter(sorted(hints)))
    except linear.LinearError as e:
        return "stop" if _failed(t, e) == "stop" else "waited"
    await _priors(t, (t.uri("issue", str(n["id"])) for n in nodes))
    return await _each(nodes, lambda n: _issue(t, n, hints.get(str(n["id"]), "")))


async def _issues(t: _Turn, nodes: Nodes) -> str:
    """Handle a page of an issue stream: `ok`, `waited` or `stop`."""
    await _priors(t, (t.uri("issue", str(n["id"])) for n in nodes))
    return await _each(nodes, lambda n: _issue(t, n, ""))


def _team_of(node: Mapping[str, Any]) -> Mapping[str, Any]:
    """An issue node's team, {} when it names none."""
    team = node.get("team")
    return team if isinstance(team, dict) else {}


async def _issue(t: _Turn, node: dict[str, Any], hint: str, *, refetch: bool = False) -> str:
    """Handle one listed issue through `sync.sync_item`, fetched again whatever its stored
    revision with `refetch`: `ok`, `waited` or `stop`. An issue of a team the turn does
    not read, or one the turn handled already, is left out; one in the trash, or archived
    on a source that retires archived issues, has its copy retired (`_retire_node`)."""
    team_id = str(_team_of(node).get("id") or "")
    node_id = str(node["id"])
    if team_id not in t.reading or node_id in t.handled:
        return "ok"
    uri = t.uri("issue", node_id)
    if node.get("trashed"):
        return await _retire_node(t, node_id, uri, "lookup")
    if node.get("archivedAt") and kind.retires_archived(t.src):
        return await _retire_node(t, node_id, uri, "rule")
    prior = t.stored.get(node_id)
    # A stored revision a comment moved past the issue's own time stays its revision.
    held = prior["source_revision"] if prior and prior["source_uri"] == uri else ""
    f = {
        "id": node_id,
        "name": f"{node.get('identifier') or ''} {node.get('title') or ''}".strip(),
        "modifiedTime": kind.revision_of(node, kind.later(hint, held), t.digest),
        "webViewLink": str(node.get("url") or ""),
    }
    meta = ItemMeta(
        item_id=node_id,
        address=uri,
        item_type=kind.ISSUE_TYPE,
        item_time=parse_iso_aware(node.get("updatedAt")),
        title=f["name"],
    )

    async def write() -> str:
        return await _write_issue(t, node, f, team_id)

    out = await _item(t, f, uri, prior, write, ADDRESS_PREFIX, meta, refetch=refetch)
    if out == "stop" or prior is None or not _left_behind(t, prior, uri, team_id):
        return out
    # Its copy still admits the readers of the team it left: the privacy removal's, as one
    # moved out of the teams the turn reads (`_moved`); until it is removed the stamp stays
    # and the copy admits nobody (`t.left`).
    return out if await _remove_for_privacy(t, prior["source_container"], [uri]) else "waited"


def _left_behind(t: _Turn, prior: dict[str, str], uri: str, team_id: str) -> bool:
    """Whether a source in the mirror keeps `prior`, unwritten this turn, the copy of an
    issue that moved into another private team it reads. Whatever kept the write back
    (held for checks, given up, or a wait the next turn retries), the copy still admits
    the readers of the team it names until a write replaces it: a held or given-up
    revision is skipped from then on, and a retry may fail for many turns, so the copy
    goes now and the write that succeeds puts the issue back."""
    return (
        t.mirrored
        and prior["source_uri"] == uri
        and prior["source_container"] != team_id
        and bool(t.teams[team_id]["private"])
        and uri not in t.result.addresses_touched
    )


async def _retire_node(t: _Turn, node_id: str, uri: str, mechanism: Mechanism) -> str:
    """Retire, restorably and with its removal record (`mechanism`), the copy of an issue
    a stream or a fetch by id showed in the trash or archived: `ok`, or `stop` once the
    pass's bound is spent. A held copy stays, its record cancelled, until the full listing
    defers it; an issue that comes back is written again at the same address."""
    t.handled.add(node_id)
    prior = t.stored.get(node_id)
    if prior is None or prior["source_uri"] != uri or uri in t.result.addresses_touched:
        return "ok"
    decided = document_removals.decided_for(t.src, mechanism)
    retired, bound = await sync.retire_within(
        t.src, [uri], cause="store_retired", decided=decided, run=t.run
    )
    if bound:
        t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
        return "stop"
    if retired:
        t.result.removed += retired
        t.result.addresses_touched.add(uri)
    return "ok"


async def _item(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    prior: dict[str, str] | None,
    write: Callable[[], Awaitable[str]],
    prefix: str,
    meta: ItemMeta,
    *,
    refetch: bool = False,
) -> str:
    """`sync.sync_item` for one listed node: `ok`, `waited` (its write waits, so no stamp
    passes it) or `stop`. A copy older than the node that the turn does not write stays
    `behind`."""
    outcome = ""

    async def fetch_and_write() -> str:
        nonlocal outcome
        outcome = await write()
        return outcome

    t.result.documents_seen += 1
    t.handled.add(str(f["id"]))
    going = await sync.sync_item(
        t.src,
        f,
        uri,
        prior,
        t.run,
        t.result,
        fetch_and_write,
        refetch=refetch,
        address_prefix=prefix,
        meta=meta,
    )
    if prior is not None and prior["source_revision"] != f["modifiedTime"] and outcome != "written":
        t.behind.add(str(f["id"]))
    if not going:
        return "stop"
    return "waited" if outcome == "waiting" else "ok"


async def _write_issue(t: _Turn, node: dict[str, Any], f: dict[str, Any], team_id: str) -> str:
    """Read every comment of an issue, compose it and write it: `written`, `skipped`,
    `waiting`, `given_up`, `held` or `stop`, as `sync.sync_item` expects."""
    history = NO_HISTORY
    try:
        comments, first = await linear.issue_comments(
            t.key, str(node["id"]), history=bool(t.history)
        )
        if t.history:
            history = await _history(t, node, first)
    except linear.LinearError as e:
        return _fetch_failed(t, f, e)
    doc = kind.issue_document(
        t.org_id,
        node,
        comments,
        revision=f["modifiedTime"],
        max_bytes=DOCUMENT_MAX_BYTES,
        history=history,
        events_max=settings.knowledge_issue_events_max,
    )
    if doc is None:
        return sync.counted(t.result, False)
    if doc.counts.get("cut_comments"):
        t.result.comments_cut += 1
    extra = {
        source_fields.SOURCE_CONTAINER: team_id,
        source_fields.SOURCE_COMMENT_COUNT: sum(1 for c in comments if not c.get("archivedAt")),
        # A fresh read compares the issue's newest comment with it (`kind.issue_revision`).
        source_fields.SOURCE_COMMENTED_AT: kind.later(
            *(str(c.get("updatedAt") or "") for c in comments)
        ),
    }
    out = await _write(t, f, _placed(t, doc, team_id), extra)
    if out == "written":
        folded = doc.counts.get("events_folded", 0)
        t.events += len(history.events)
        t.events_folded += folded
        record_issue_events_folded(folded)
    return out


async def _history(t: _Turn, node: Mapping[str, Any], first: dict[str, Any]) -> IssueHistory:
    """The issue's field changes of the source's history fields: its whole history, or
    past the read bound its newest nodes and its oldest page, read on from the newest page
    its first comment page answered (`linear.issue_history`)."""
    newest, oldest = await linear.issue_history(t.key, str(node["id"]), first)
    url = str(node.get("url") or "")
    return kind.history_of(newest, oldest, t.history, issue_url=url)


def _placed(t: _Turn, doc: kinds.NativeDocument, container: str) -> kinds.NativeDocument:
    """`doc` as the source stores it: in the mirror, at its address with the source's
    suffix and with the list its team or data set gives (`_list_of`), naming its team
    only once every live process reads the key; else unchanged."""
    if not t.mirrored:
        return doc
    access = _list_of(t, container, origin=t.origins is True)
    return replace(doc, source_uri=sync.bound_source_uri(t.src, doc.source_uri), access=access)


def _list_of(t: _Turn, container: str, *, origin: bool) -> access_list.AccessList:
    """The access list of a copy of `container` in the mirror: `anyone` for a copy of a
    visible public team or of another data set; a private team's members as this turn
    read them, unread when they could not be read or were not asked for; unread for a
    team the turn cannot see or no longer knows, which admits nobody. With `origin`, a
    team's list names the team as its origin."""
    if container in LINEAR_DATA_SETS:
        return access_list.AccessList(anyone=True)
    entry = t.teams.get(container)
    if entry is None or entry["status"] == TEAM_NOT_VISIBLE:
        return access_list.UNREAD
    access = kind.access_for(bool(entry["private"]), t.members.get(container))
    if access.unread or not origin:
        return access
    return replace(access, origin=kind.team_origin(t.org_id, container))


def _fetch_failed(t: _Turn, f: dict[str, Any], e: linear.LinearError) -> str:
    """A node's fetch failed: a rate limit or a refused credential stops the turn, a node
    over the bound or gone since the listing is given up on its revision, a refusal too,
    and anything else waits."""
    if isinstance(e, (linear.RateLimited, linear.CredentialRefused)):
        return _failed(t, e)
    if isinstance(e, (linear.TooLarge, linear.NotFound)) or e.refused:
        return sync.give_up(f, t.result, e.reason)
    return sync.wait(f, t.result, e.reason, sync.client_error(e))


async def _write(
    t: _Turn, f: dict[str, Any], doc: kinds.NativeDocument, extra: dict[str, Any]
) -> str:
    await sync.require_current(t.src)
    try:
        out = await native_write.write_native(t.src, doc, extra_metadata=extra)
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, t.result, e)
    except EmbeddingRouteHeld as e:
        return sync.route_held(t.result, e)
    except mirror_readiness.NotServing:
        raise  # a wait for mirror readiness, which the commit guard read (`sync._sync_turn`)
    except ValidationError as e:
        # The write refuses this node whatever the pass: it will not go through.
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, t.result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one document's write must not stop the others
        log.warning("knowledge_source_sync: writing %s failed: %s", f["id"], type(e).__name__)
        return sync.wait(f, t.result, failures.failed_reason("write_failed", e), type(e).__name__)
    if out == "written":
        t.written += 1
        t.wrote.setdefault(str(extra[source_fields.SOURCE_CONTAINER]), set()).add(str(f["id"]))
    return sync.counted(t.result, out == "written")


async def _classify(t: _Turn) -> None:
    """Whether customer requests are read this turn (`t.restricted`), for a source whose
    items name them: only while the namespace is restricted. One that is not has their
    copies removed for privacy and their stream started over, recorded at once since the
    tracker may end the turn before `_record`; an unread classification reads none and
    removes none."""
    if _CUSTOMER_REQUESTS not in data_sets(t.src):
        return
    try:
        t.restricted = await namespace_classification.is_restricted(t.src.org, t.src.namespace)
    except ClassificationUnavailable:
        t.restricted = None
        t.result.note = t.result.note or CLASSIFICATION_UNREAD
        return
    if not t.restricted:
        # A namespace restricted again reads them from the start.
        t.sets[_CUSTOMER_REQUESTS] = {}
        t.result.kind_state[SETS] = t.sets
        await _privacy_remove(t, _CUSTOMER_REQUESTS)


async def _data_set(t: _Turn, data_set: str) -> str:
    """One data set's stream over the visible teams whose items name it: `done`, `failed`
    or `stop`. A change of those teams reads the data set from the start again."""
    state = t.sets[data_set]
    team_ids = _set_teams(t, data_set)
    scope = _digest(team_ids)
    if state.get("scope") != scope:
        state.clear()
        state["scope"] = scope
    if not team_ids:
        return "done"

    def page(since: str, after: str) -> Awaitable[tuple[Nodes, str]]:
        return linear.set_page(t.key, data_set, kind.set_filter(data_set, team_ids, since), after)

    return await _stream(t, state, page, functools.partial(_set_nodes, t, data_set))


async def _set_nodes(t: _Turn, data_set: str, nodes: Nodes) -> str:
    """Handle a page of a data set's stream: `ok`, `waited` or `stop`."""
    await _priors(t, (_set_address(t, data_set, n) for n in nodes))
    return await _each(nodes, functools.partial(_set_node, t, data_set))


def _set_address(t: _Turn, data_set: str, node: Mapping[str, Any]) -> str:
    """Where a data set's node is stored: a project document at its own link, any other
    at its `linear://` address."""
    if data_set == "documents":
        return sync.bound_source_uri(t.src, str(kind.project_document_file(node)["uri"]))
    return t.uri(kind.ADDRESS_KIND[data_set], str(node["id"]))


async def _set_node(t: _Turn, data_set: str, node: dict[str, Any]) -> str:
    """Handle one node of a data set other than issues: `ok`, `waited` or `stop`. One in
    the trash is left out, and so is a customer request on an issue of a team not known
    public on a source in the mirror, where the request would admit anyone."""
    if node.get("trashed") or (data_set == _CUSTOMER_REQUESTS and _private_request(t, node)):
        return "ok"
    node_id = str(node["id"])
    revision = str(node.get("updatedAt") or "")
    uri = _set_address(t, data_set, node)
    doc: kinds.NativeDocument | None = None
    if data_set == "documents":
        name, prefix = str(node.get("title") or ""), "https://"
    else:
        doc = kind.SET_DOCUMENTS[data_set](t.org_id, node, revision=revision)
        name, prefix = doc.title, ADDRESS_PREFIX
    link = str(node.get("url") or "")
    f = {"id": node_id, "name": name, "modifiedTime": revision, "webViewLink": link}
    meta = ItemMeta(
        item_id=node_id,
        address=uri,
        item_type="",
        item_time=parse_iso_aware(revision),
        title=name,
    )

    async def write() -> str:
        found = doc
        if found is None:
            try:
                fetched = await linear.document(
                    t.key, node_id, max_bytes=int(settings.knowledge_source_sync_max_file_bytes)
                )
            except linear.LinearError as e:
                return _fetch_failed(t, f, e)
            found = kind.project_doc(node, str(fetched.get("content") or ""), revision=revision)
        placed = _placed(t, found, data_set)
        return await _write(t, f, placed, {source_fields.SOURCE_CONTAINER: data_set})

    return await _item(t, f, uri, t.stored.get(node_id), write, prefix, meta)


def _private_request(t: _Turn, node: Mapping[str, Any]) -> bool:
    """Whether a customer request on a source in the mirror names an issue of a team the
    turn does not know as a visible public one."""
    issue = node.get("issue")
    team_id = str(_team_of(issue).get("id") or "") if isinstance(issue, dict) else ""
    if not t.mirrored or not team_id:
        return False
    entry = t.teams.get(team_id)
    return entry is None or bool(entry["private"]) or entry["status"] not in TEAM_READ


async def _moves(t: _Turn, kept: list[str]) -> str:
    """The moves stream: the issues changed since its stamp in every team but `kept`, by
    id and team alone (`_moved`), so an issue moved out into a private team the key's
    account sees leaves search within a turn. `kept` is every team the turn reads, or on
    a source in the mirror those the shared stream reads: an issue moved into a private
    team whose own stream has not ended is found here, not when that stream reaches it,
    so that stream holds no listing row back. A change of `kept` ends the run; the next
    run reads the new filter from the stream's stamp. A new stream starts now: the full
    listing finds what moved before. `done`, `failed` or `stop`, as `_stream` answers."""
    state = t.moves
    scope = _digest(kept)
    if state.get("scope") != scope:
        _forget_run(state, "")  # its filter changes: a cursor of the old one is no good
        state["scope"] = scope
    if not sync.valid_stamp(state.get("stamp", "")):
        state["stamp"] = _skewed_now()

    def page(since: str, after: str) -> Awaitable[tuple[Nodes, str]]:
        return linear.issue_team_page(t.key, kind.outside_filter(kept, since), after)

    return await _stream(t, state, page, functools.partial(_moved, t))


async def _moved(t: _Turn, nodes: Nodes) -> str:
    """Hand to the privacy removal the source's copies of a page of the moves stream whose
    issue is now in a private team: `ok`, or `waited` when one is left, so the stamp stays
    and it admits nobody until it is removed (`t.left`). A copy of a team the turn reads
    whose issue is still in it is left to that team's own stream."""
    private = {
        str(n["id"]): str(_team_of(n).get("id") or "")
        for n in nodes
        if kind.team_private(_team_of(n).get("visibility"))
    }
    addresses = {node_id: t.uri("issue", node_id) for node_id in private}
    await _priors(t, addresses.values())
    found: dict[str, list[str]] = {}
    for node_id, team_id in private.items():
        uri, prior = addresses[node_id], t.stored.get(node_id)
        if prior is None or prior["source_uri"] != uri:
            continue
        if team_id in t.reading and prior["source_container"] == team_id:
            continue
        t.behind.add(node_id)
        found.setdefault(prior["source_container"], []).append(uri)
    done = True
    for container, uris in found.items():
        done = await _remove_for_privacy(t, container, uris) and done
    return "ok" if done else "waited"


# The full listing.


async def _full_listing(t: _Turn) -> None:
    """List every id of each team whose issues were read whole, then of each data set the
    turn read, while the pass lasts, and settle each one listed whole before the next
    (`_reconcile`); then look up each copy of a team the team listing lacked. A withheld
    team's ids are counted alone. Teams go oldest settled first (`listed_at`, which moves
    once a team is settled), so a pass that ends first settles the others next time. One
    that lists and settles every one records the history digest its issues now carry."""
    whole = True
    copies = t.by_container
    teams = sorted(
        (
            i
            for i in _issue_teams(t.src, t.teams)
            if t.teams[i]["status"] == TEAM_PRIVATE or t.teams[i].get(TEAM_SETTLED)
        ),
        key=lambda i: t.teams[i]["listed_at"],
    )
    issue_gone = functools.partial(_issue_gone, t)
    for team_id in teams:
        out, nodes = await _ids(t, functools.partial(linear.issue_id_page, t.key, team_id))
        if out == "stop":
            return
        if out == "failed":
            whole = False
            continue  # nothing of this team is retired or fetched again
        entry = t.teams[team_id]
        if entry["status"] == TEAM_PRIVATE:
            entry.update(withheld=str(len(nodes)), listed_at=utc_now().isoformat())
            continue
        entry["withheld"] = "0"
        listed, again = _listed_issues(t, nodes)
        if not await _reconcile(t, team_id, copies.get(team_id, []), listed, issue_gone, again):
            return
        entry["listed_at"] = utc_now().isoformat()
    for data_set in t.read_sets:
        state = t.sets[data_set]
        team_ids = _set_teams(t, data_set)
        if not team_ids or not state.get("stamp"):
            continue
        scope = kind.set_filter(data_set, team_ids)
        out, nodes = await _ids(t, functools.partial(linear.set_id_page, t.key, data_set, scope))
        if out == "stop":
            return
        if out == "failed":
            whole = False
            continue
        # A document's address is its link, which the id listing lacks: one with a copy is
        # listed at the copy's address.
        own = {c["file_id"]: c["source_uri"] for c in copies.get(data_set, [])}
        listed, again = {}, []
        for node in nodes:
            if node.get("trashed"):
                continue
            node_id = str(node["id"])
            if data_set == "documents":
                uri = own.get(node_id, "")
            else:
                uri = t.uri(kind.ADDRESS_KIND[data_set], node_id)
            if uri:
                listed[node_id] = uri
            if _stale(t, node, uri):
                again.append(node_id)
        gone = functools.partial(_set_gone, t, data_set, scope)
        if not await _reconcile(t, data_set, copies.get(data_set, []), listed, gone, again):
            return
        state["listed_at"] = utc_now().isoformat()
    for team_id in sorted(t.unseen):
        # Listed by no one: each copy stays until its own lookup says it is gone.
        if copies.get(team_id) and not await _reconcile(
            t, team_id, copies[team_id], {}, issue_gone, []
        ):
            return
    if whole and t.digest != t.listed_digest:
        t.result.kind_state[HISTORY_DIGEST] = t.digest


def _listed_issues(t: _Turn, nodes: Nodes) -> tuple[dict[str, str], list[str]]:
    """A team's listed issues by id with their addresses, and the ids to fetch again
    (`_stale`); one trashed, or archived on a source that retires archived issues, is
    left out: its own lookup decides."""
    listed: dict[str, str] = {}
    again: list[str] = []
    for node in nodes:
        if node.get("trashed") or (node.get("archivedAt") and kind.retires_archived(t.src)):
            continue
        node_id = str(node["id"])
        listed[node_id] = t.uri("issue", node_id)
        if _stale(t, node, listed[node_id], t.digest):
            again.append(node_id)
    return listed, again


async def _ids(t: _Turn, page: IdPage) -> tuple[str, Nodes]:
    """Every node of an id listing and `_pages`'s answer; none unless `done`."""
    nodes: Nodes = []
    out = await _pages(t, page, nodes.extend)
    return out, nodes if out == "done" else []


async def _pages(t: _Turn, page: IdPage, take: Callable[[Nodes], None]) -> str:
    """Hand `take` each page of an id listing, a page at a time while the pass lasts:
    `done` once the last was handed; `failed` (recorded) when it could not be read whole,
    `stop` when the turn must stop."""
    seen: set[str] = set()
    after = ""
    while True:
        if _cut(t):
            return "stop"
        try:
            found, after = await page(after)
        except linear.LinearError as e:
            return _failed(t, e)
        take(found)
        if not after:
            return "done"
        if after in seen:
            t.result.fail("failed", "the tracker repeated a listing's cursor")
            return "failed"
        seen.add(after)


def _stale(t: _Turn, node: Mapping[str, Any], uri: str, digest: str = "") -> bool:
    """Whether a listed node is fetched again: the turn did not handle it, and it has no
    copy (at `uri`, when known), or one older than its listed change or, an issue's, under
    another history `digest`."""
    node_id = str(node["id"])
    if node_id in t.handled:
        return False
    prior = t.stored.get(node_id)
    if prior is None or (uri and prior["source_uri"] != uri):
        return True
    stored = prior["source_revision"]
    if kind.digest_of(stored) != digest:
        return True
    return kind.later(str(node.get("updatedAt") or ""), stored) != stored


async def _reconcile(
    t: _Turn,
    container: str,
    copies: list[dict[str, str]],
    listed: dict[str, str],
    gone: Gone,
    again: list[str],
) -> bool:
    """Settle one team or data set listed whole (`listed`, {id: address}): retire its
    `copies` the listing lacks once `gone` reports them gone, hand those a lookup found
    in a private team to the privacy removal, then fetch again `again`, the listed ids
    whose copy is missing or older, each behind until written (`t.behind`). False when
    the turn must stop."""
    t.behind.update(again)
    if copies:
        await sync.retire_absent(
            t.src,
            listed,
            gone,
            t.run,
            t.result,
            copies=copies,
            mechanism_of=lambda node_id: "rule" if node_id in t.ruled else "listing",
        )
    if t.moved:
        moved, t.moved = t.moved, []
        await _remove_for_privacy(t, container, moved)
    if t.stopped or t.run.cut_by():
        return False
    return await _fetch_again(t, container, again) != "stop"


async def _issue_gone(t: _Turn, issue_id: str) -> bool | None:
    """Whether the tracker says an issue copy's issue is gone: in the trash, or in a public
    team the turn does not read, unless that is a team the team listing lacked. One in a
    private team the turn does not read is not gone: its copy is the privacy removal's
    (`t.moved`, which `_reconcile` hands on) and behind (`t.behind`), and so is one not
    found, which is how an issue moved into a team the key cannot open looks; a deleted
    one loses nothing by it. An archived one stays, unless the source retires archived
    issues, which records the decision as its `rule` (`t.ruled`). A lookup that fails
    retires nothing; None after a rate limit or a refused credential, which stops the
    lookups."""
    if not linear.valid_id(issue_id):
        return False  # not an id the tracker could be asked about: no evidence
    try:
        node = await linear.issue_state(t.key, issue_id)
    except linear.NotFound:
        node = {}  # fails closed, as `_look_into` takes a team the key sees nothing of
    except linear.LinearError as e:
        return None if _failed(t, e) == "stop" else False
    if node.get("trashed"):
        return True
    team = _team_of(node)
    team_id = str(team.get("id") or "")
    if team_id in t.reading:
        if node.get("archivedAt") and kind.retires_archived(t.src):
            t.ruled.add(issue_id)
            return True
        return False
    if not node or kind.team_private(team.get("visibility")):
        t.moved.append(t.uri("issue", issue_id))
        t.behind.add(issue_id)
        return False
    return team_id not in t.unseen


async def _set_gone(t: _Turn, data_set: str, scope: dict[str, Any], node_id: str) -> bool | None:
    """Whether the tracker says a data set copy's node is gone: asked for by id within the
    data set's `scope`, it is not there (deleted, or reached by no team that reads the
    set) or in the trash. An archived one stays. A lookup that fails retires nothing;
    None after a rate limit or a refused credential, which stops the lookups."""
    if not linear.valid_id(node_id):
        return False
    try:
        nodes = await linear.set_id_lookup(t.key, data_set, scope | kind.ids_filter([node_id]))
    except linear.LinearError as e:
        return None if _failed(t, e) == "stop" else False
    return not nodes or bool(nodes[0].get("trashed"))


async def _fetch_again(t: _Turn, container: str, ids: list[str], *, refetch: bool = False) -> str:
    """Fetch by id, a page at a time, the listed nodes of `container` whose copy is
    missing or older (or, with `refetch`, whatever their copy's revision), and write them
    as a stream's are: `ok`, `waited` when a page could not be read or a write waits, or
    `stop` when the turn must stop."""
    other = container in kind.OTHER_SETS
    handle: Callable[[dict[str, Any]], Awaitable[str]] = (
        functools.partial(_set_node, t, container)
        if other
        else lambda n: _issue(t, n, "", refetch=refetch)
    )
    waited = False
    for batch in itertools.batched(ids, linear.PAGE_SIZE):
        if _cut(t):
            return "stop"
        try:
            if other:
                nodes = await linear.set_lookup(t.key, container, kind.ids_filter(batch))
            else:
                nodes = await linear.issue_lookup(t.key, kind.ids_filter(batch))
        except linear.LinearError as e:
            if _failed(t, e) == "stop":
                return "stop"
            waited = True
            continue
        out = await _each(nodes, handle)
        if out == "stop":
            return out
        waited = waited or out == "waited"
    return "waited" if waited else "ok"


# The comment reconcile.


async def _reconcile_comments(t: _Turn) -> None:
    """Reconcile the comments of each team whose issues the turn reads and whose last
    reconcile is `knowledge_source_linear_comment_reconcile_days` old, oldest first while
    the pass lasts (`_reconcile_team`): a comment deleted upstream moves neither its
    issue's time nor the comment stream. A team is reconciled once every stored issue was
    counted and every one that differs written; a failed page or a write that waits leaves
    it due, and one the turn stopped in goes behind the other due teams (`_RECONCILE_CUT`),
    so a team longer than a pass does not hold the others back. A team never reconciled
    starts its period now, its issues read whole with their comments."""
    now = utc_now()
    period = timedelta(days=settings.knowledge_source_linear_comment_reconcile_days)
    due: list[tuple[str, datetime, str]] = []
    for team_id in t.readable:
        entry = t.teams[team_id]
        at = parse_iso_aware(entry.get("reconciled_at"))
        if at is None:
            entry["reconciled_at"] = now.isoformat()
        elif now - at >= period:
            due.append((entry.get(_RECONCILE_CUT, ""), at, team_id))
    for *_, team_id in sorted(due):
        entry = t.teams[team_id]
        out = await _reconcile_team(t, team_id)
        if out == "stop":
            entry[_RECONCILE_CUT] = now.isoformat()
            return
        if out == "ok":
            entry["reconciled_at"] = now.isoformat()
            entry.pop(_RECONCILE_CUT, None)
            t.reconciled += 1


async def _reconcile_team(t: _Turn, team_id: str) -> str:
    """List by id the live comments of the team's stored issues, a slice at a time
    (`_slices`) from where the team's reconcile stopped (`_RECONCILE_AFTER`), count them
    per issue, and fetch again, whatever their stored revision, those of each slice whose
    comment count differs (`kind.comment_counts_differ`). `ok` once the last slice is
    done, though the pass ends with it; `failed` or `waited` when a page could not be read
    or a write waits, and `stop` when the turn must stop, either way the slice left for
    the next turn. An issue the turn handled is left out: its copy is current."""
    if _cut(t):
        return "stop"
    entry = t.teams[team_id]
    async with contextlib.aclosing(_slices(t, team_id, entry.get(_RECONCILE_AFTER, ""))) as slices:
        async for last, copies, more in slices:
            stored = {
                c["file_id"]: int(c.get("comment_count") or 0)
                for c in copies
                if c["file_id"] not in t.handled
            }
            if stored:
                listed: Counter[str] = Counter()
                scope = kind.issue_comment_filter(sorted(stored))
                page = functools.partial(linear.comment_id_page, t.key, scope)
                out = await _pages(t, page, functools.partial(_count_issues, listed))
                if out == "done":
                    differ = kind.comment_counts_differ(stored, listed)
                    await _priors(t, (t.uri("issue", i) for i in differ))
                    out = await _fetch_again(t, team_id, differ, refetch=True)
                if out != "ok":
                    return out
            if not more:
                break
            entry[_RECONCILE_AFTER] = last
            if _cut(t):
                return "stop"
    entry.pop(_RECONCILE_AFTER, None)
    return "ok"


async def _slices(
    t: _Turn, team_id: str, after: str
) -> AsyncGenerator[tuple[str, list[dict[str, str]], bool]]:
    """The team's stored issues past the address `after`, `linear.ID_PAGE_SIZE` addresses
    a slice (as many issues as a comment id page holds) in address order, each with its
    last address and whether more follow: sliced from the turn's read of every copy, else
    read a slice at a time, one address past it to tell, so a turn the pass ends reads no
    copy past the slice it stopped in."""
    limit = linear.ID_PAGE_SIZE
    if t.every:
        copies = t.by_container.get(team_id, [])
        start = bisect.bisect_right(copies, after, key=itemgetter("source_uri"))
        for i in range(start, len(copies), limit):
            batch = copies[i : i + limit]
            yield batch[-1]["source_uri"], batch, i + limit < len(copies)
        return
    org, namespace, tag = t.src.org, *home(t.src)
    while uris := await store.addresses_in(
        org, namespace, tag, (team_id,), after=after, limit=limit + 1
    ):
        page, more = uris[:limit], len(uris) > limit
        yield page[-1], await store.revisions_at(org, namespace, tag, page), more
        if not more:
            return
        after = page[-1]


def _count_issues(counts: Counter[str], comments: Nodes) -> None:
    """Count each of `comments` under its issue's id."""
    counts.update(str(i.get("id") or "") for c in comments if isinstance(i := c.get("issue"), dict))


# Access lists, on a source in the mirror.


async def _read_members(t: _Turn) -> None:
    """Read the members of each private team whose issues the turn reads, every page, in
    the cycle's order (`t.cycle`) until `source_sync_mirror.MEMBERS_SHARE_LEFT` of what was
    left of the pass is left, its entry's `acl_state` saying how: past
    `knowledge_source_acl_max_entries` the team is over the limit and any other failure
    leaves it unread, either way its copies admitting nobody. The first team the reads did
    not reach is where the next turn goes on (`t.stopped_at`); until then the copies of the
    teams from it on keep their lists, and their issues written this turn admit nobody. A
    rate limit or a refused credential stops the turn."""
    share = source_sync_mirror.MEMBERS_SHARE_LEFT
    phase = PassBudget(time.monotonic(), t.run.budget.stop_after).phase(share)
    order = t.cycle.rotated(sorted(i for i in t.readable if t.teams[i]["private"]), str)
    for n, team_id in enumerate(order):
        if phase.exhausted():
            t.stopped_at, t.unreached = team_id, frozenset(order[n:])
            return
        entry = t.teams[team_id]
        try:
            t.members[team_id] = await linear.team_member_emails(t.key, team_id)
            entry["acl_state"] = ACL_OK
        except linear.TooLarge:
            t.members[team_id] = None
            entry["acl_state"] = ACL_OVER_LIMIT
        except linear.LinearError as e:
            if isinstance(e, (linear.RateLimited, linear.CredentialRefused)):
                _failed(t, e)
                return
            log.warning("linear source %s: team members unread: %s", t.src.source_id, e.reason)
            t.members[team_id] = None
            entry["acl_state"] = ACL_UNREAD


async def _refresh_lists(t: _Turn) -> None:
    """Bring each copy the turn did not write or retire to the list its team or data set
    gives (`_list_of`), narrowing alone where `narrows` says, then move the member reads'
    cycle on and write the listing row; the module docstring says when each applies. A
    list left unwritten fails the turn."""
    touched = t.result.addresses_touched  # written with their lists this turn, or retired
    deferred = await _deferred(t)

    def list_of(c: dict[str, str]) -> access_list.AccessList:
        if c["source_uri"] in t.left:
            return access_list.UNREAD
        return _list_of(t, c["source_container"], origin=t.origins is not False)

    def narrows(c: dict[str, str]) -> bool:
        # A copy a hold deferred may hold the list of a team its issue left on any turn
        # until the hold goes; unread deferrals narrow every copy.
        return (
            not t.ended
            or c["file_id"] in t.behind
            or deferred is None
            or c["source_uri"] in deferred
        )

    unwritten = await source_sync_mirror.refresh_lists(
        t.src,
        (
            c
            for c in t.copies
            if c["source_uri"] not in touched
            and (c["source_container"] not in t.unreached or c["source_uri"] in t.left)
        ),
        list_of,
        narrows,
        # While the fleet could not be read, a team's list names its team only where the
        # held list does, so a failed read rewrites no list.
        held_origins=t.origins is None,
    )
    if unwritten:
        t.result.fail("failed", source_sync_mirror.unwritten_note(unwritten))
        return
    # The member reads move the cycle on either way; on a turn whose streams were cut
    # short, the start they vouch for waits for the next turn whose streams end.
    vouched = t.cycle.advance(t.started, t.stopped_at, t.result, vouches=t.ended)
    await source_sync_mirror.write_listing(t.src, t.cycle, t.result, owed=t.owed, vouched=vouched)


# Removals.


async def _look_into(t: _Turn, team_id: str) -> None:
    """Ask for one issue of a team the listing lacks: when the key sees none, the team is
    deleted or private to accounts the key's is not among, and it is taken as private, so
    its copies go to the privacy removal and what only it reached is looked up
    (`_rescope`); this fails closed. A failed read decides nothing."""
    try:
        nodes, _ = await linear.issue_id_page(t.key, team_id, first=1)
    except linear.NotFound:
        nodes = []
    except linear.LinearError as e:
        _failed(t, e)
        return
    if not nodes:
        t.teams[team_id].update({"private": "1", _RESCOPE: "1"})


Keep = Callable[[list[str]], Awaitable[list[str] | None]]


async def _addresses_of(
    t: _Turn, scan: str, containers: Collection[str], keep: Keep
) -> list[str] | None:
    """What `keep` keeps of one page of the source's copies of `containers`, in address
    order and `2 * TEAM_REMOVALS_PER_TURN` a page, the page where `scan` stands: a page
    whose every copy `keep` drops (deferred or held) moves `scan` to the next one for the
    next turn, and one short of a page starts it over, so held copies cost one page a
    turn however many there are. [] when it keeps none, None when `keep` could not
    decide."""
    limit, after = 2 * TEAM_REMOVALS_PER_TURN, t.resume.get(scan, "")
    page = await store.addresses_in(t.src.org, *home(t.src), containers, after=after, limit=limit)
    kept = await keep(page)
    if kept == []:
        after = page[-1] if len(page) == limit else ""
    t.scans[scan] = after
    return kept


async def _deferred(t: _Turn) -> set[str] | None:
    """The source's addresses a hold deferred, read once a turn; None when unread."""
    if t.deferred is None:
        try:
            t.deferred = await document_removals.deferred_uris(
                t.src.org, home(t.src)[0], source_name=t.src.name
            )
        except Exception as e:  # noqa: BLE001 — an unread record decides nothing; the next turn hands them
            log.warning("linear source %s: deferrals unread: %s", t.src.source_id, type(e).__name__)
    return t.deferred


async def _privacy_remove(t: _Turn, container: str) -> None:
    """Hand the live copies of `container` (a team known private, or customer requests in
    a namespace no longer restricted) to the privacy removal (`_remove_for_privacy`), from
    one page of their addresses (`_addresses_of`), those a hold deferred or the turn
    handed already left out."""
    deferred = await _deferred(t)
    if deferred is None:
        return
    touched = t.result.addresses_touched

    async def keep(page: list[str]) -> list[str]:
        return [u for u in page if u not in deferred and u not in touched]

    if uris := await _addresses_of(t, container, (container,), keep):
        await _remove_for_privacy(t, container, uris)


async def _remove_for_privacy(t: _Turn, container: str, uris: Iterable[str]) -> bool:
    """Hand the live ones of `uris`, copies of `container`, to the privacy removal, unheld
    first, `TEAM_REMOVALS_PER_TURN` a turn; a held one is deferred once. Only the heads of
    a slice twice that size are read. True when none is left for a later turn; unread
    holds, deferrals or heads remove nothing. Each one left, but one a hold defers, goes
    into `t.left`, which a list refresh makes admit nobody until a later turn removes it:
    its list may be that of a team its issue left. A deferred one's list never widens
    while the hold lasts (`_refresh_lists`)."""
    touched = t.result.addresses_touched
    handed = [u for u in uris if u not in touched]
    held = await sync.turn_holds(t.src, t.result)
    deferred = await _deferred(t)
    if held is None or deferred is None:
        t.left.update(handed)
        return False
    namespace = home(t.src)[0]
    wanted = sorted(
        (u for u in handed if u not in deferred), key=lambda u: bool(held.covers(t.src.name, u))
    )
    read = wanted[: 2 * TEAM_REMOVALS_PER_TURN]
    try:
        heads = await document_state.head_facts(t.src.org, namespace, read)
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the next turn hands them
        log.warning("linear source %s: heads unread: %s", t.src.source_id, type(e).__name__)
        t.left.update(wanted)
        return False
    live = [u for u in read if (h := heads.get(u)) is not None and not h.deleted]
    if live:
        res = await document_removals.privacy_remove(
            t.src.org,
            namespace,
            live[:TEAM_REMOVALS_PER_TURN],
            cause="channel_change",
            source=t.src,
            pass_id=t.run.pass_id,
            actor=SYNC_WORKER_ACTOR,
            held=held,
            decided=document_removals.decided_for(t.src, "scope_change"),
        )
        t.result.removed += len(res.removed)
        t.result.deferred += len(res.deferred)
        t.result.addresses_touched.update(res.removed)
        t.removed[container] += len(res.removed)
    left = wanted[len(read) :] + live[TEAM_REMOVALS_PER_TURN:]
    t.left.update(left)
    return not left


async def _rescope(t: _Turn) -> bool:
    """For each team that turned private (marked by `_teams` or `_look_into`): every copy
    of a data set its item names is looked up within the visible public teams that still
    read the set, and one they no longer reach is handed to the privacy removal, as the
    team's issue copies are. The marks go once none is left; False when the turn must
    stop."""
    marked = [i for i, entry in t.teams.items() if entry.get(_RESCOPE)]
    if not marked:
        return True
    named = {d for i in marked for d in kind.team_data_sets(t.src, i)}
    left = False
    for data_set in kind.OTHER_SETS:
        if data_set not in named or not t.counts.get(data_set):
            continue
        if data_set == _CUSTOMER_REQUESTS and not t.restricted:
            # Not asked about: unread, a later turn looks them up; not restricted, every
            # copy goes to the privacy removal (`_classify`).
            left = left or t.restricted is None
            continue
        out = await _rescope_set(t, data_set)
        if out == "stop":
            return False
        left = left or out == "left"
    if not left:
        for team_id in marked:
            t.teams[team_id].pop(_RESCOPE)
    return True


async def _rescope_set(t: _Turn, data_set: str) -> str:
    """Look up the copies of one data set within the teams that read it, a page of ids at
    a time with no content read, and hand those out of reach to the privacy removal:
    `done`, `left` (a lookup failed, or more are out of reach than a turn removes) or
    `stop`."""
    copies = await _copy_ids(t, data_set)
    team_ids = _set_teams(t, data_set)
    scope = kind.set_filter(data_set, team_ids)
    out: list[str] = []
    left = False
    for batch in itertools.batched(sorted(copies), linear.ID_PAGE_SIZE):
        reached: set[str] = set()
        if team_ids:
            if _cut(t):
                return "stop"
            try:
                nodes = await linear.set_id_lookup(t.key, data_set, scope | kind.ids_filter(batch))
            except linear.LinearError as e:
                if _failed(t, e) == "stop":
                    return "stop"
                left = True
                continue
            reached = {str(n["id"]) for n in nodes}
        out += [copies[i] for i in batch if i not in reached]
        if len(out) >= TEAM_REMOVALS_PER_TURN:
            left = True  # the rest waits for the next turn
            break
    if out and not await _remove_for_privacy(t, data_set, out):
        left = True
    return "left" if left else "done"


async def _copy_ids(t: _Turn, data_set: str) -> dict[str, str]:
    """{node id: address} of every copy of `data_set` (`_copies_of`)."""
    return {c["file_id"]: c["source_uri"] for c in await _copies_of(t, data_set)}


async def _copies_of(t: _Turn, container: str) -> list[dict[str, str]]:
    """Every copy of `container`: from the turn's read of every copy, else read for the
    container alone, a read as long as those copies, which a turn makes only while a team
    that turned private is owed its rescope."""
    if t.every:
        return t.by_container.get(container, [])
    uris: list[str] = []
    limit = 2 * TEAM_REMOVALS_PER_TURN
    while page := await store.addresses_in(
        t.src.org, *home(t.src), (container,), after=uris[-1] if uris else "", limit=limit
    ):
        uris += page
        if len(page) < limit:
            break
    await _priors(t, uris)
    return [c for c in t.stored.values() if c["source_container"] == container]


async def _retire_dropped(t: _Turn) -> None:
    """Retire, with their removal records, the copies whose team or data set the source no
    longer reads: an item removed, or its data sets narrowed, from a page of addresses a
    turn (`_addresses_of`). A held copy stays until the first turn after its release;
    unread holds retire nothing. A private team's copies are the privacy removal's."""
    sets, named = data_sets(t.src), kind.issue_teams(t.src)

    def reads(container: str) -> bool:
        if container in LINEAR_DATA_SETS:
            return container in sets
        entry = t.teams.get(container, {})
        if entry.get("private") and entry.get("status") not in TEAM_READ:
            return True  # the privacy removal's
        return bool(container) and (named is None or container in named)

    dropped = [c for c, n in t.counts.items() if n and not reads(c)]
    if not dropped:
        return
    held = await sync.turn_holds(t.src, t.result)
    if held is None:
        return
    touched = t.result.addresses_touched

    async def keep(page: list[str]) -> list[str] | None:
        page = [u for u in page if u not in touched]
        try:
            holding = await legal_holds.held_documents(t.src.org, home(t.src)[0], page, held=held)
        except HoldsUnreadable as e:
            log.warning("linear source %s: heads unread, nothing retired: %s", t.src.source_id, e)
            return None
        return [u for u in page if u not in holding]

    if uris := await _addresses_of(t, _DROPPED, dropped, keep):
        retired, _ = await sync.retire_within(
            t.src,
            uris,
            cause="store_retired",
            decided=document_removals.decided_for(t.src, "scope_change"),
            run=t.run,
        )
        t.result.removed += retired


def _record(t: _Turn) -> None:
    """The turn's state into the sync state, and one log line of counts. A team's
    documents are its copies at the turn's start, less those removed for privacy, plus
    the new ones it wrote."""
    if t.org_id:
        t.result.kind_state[ORG] = t.org_id
    for team_id, entry in t.teams.items():
        new = sum(1 for i in t.wrote.get(team_id, ()) if i not in t.stored)
        held = t.counts.get(team_id, 0) - t.removed[team_id]
        entry["documents"] = str(max(0, held) + new)
        if not (t.mirrored and entry["private"] and team_id in t.reading):
            entry.pop("acl_state", None)
    t.result.kind_state[TEAMS] = t.teams
    t.result.kind_state[STREAMS] = t.streams
    t.result.kind_state[SETS] = t.sets
    t.result.kind_state[MOVES] = t.moves
    t.result.kind_state[REMOVALS] = {k: v for k, v in t.scans.items() if v}
    stamps = [s.get("stamp_issues", "") for s in t.streams.values()]
    stamps += [s.get("stamp", "") for s in t.sets.values()]
    t.result.newest = max((s for s in stamps if sync.valid_stamp(s)), default="")
    log.info(
        "linear teams turn %s/%s: written=%d withheld=%d removed=%d private_teams=%d "
        "unread_acl=%d reconciled=%d events=%d events_folded=%d",
        t.src.namespace,
        t.src.name,
        t.written,
        sum(entry["status"] == TEAM_PRIVATE for entry in t.teams.values()),
        t.result.removed,
        sum(bool(t.teams[i]["private"]) for i in t.reading),
        sum(members is None for members in t.members.values()),
        t.reconciled,
        t.events,
        t.events_folded,
    )


__all__ = ["ACL_OK", "ACL_OVER_LIMIT", "ACL_UNREAD", "TEAM_REMOVALS_PER_TURN", "turn"]
