"""The org identity source: the one assigned source an org admin designates, with its
identity stream on, whose identity turns load the org's directory.

A designated source's turn writes, under the org's key instead of its own, each group's
own members and the groups it holds (`DIRECT_SOURCE_ID`, `loom.org_identity_groups`), a
people row per address a directory record lists (`loom.org_identity_people`, the address
kept only as its hash) and the record's other addresses as verified aliases of the person
whose account holds its primary (`alias_rows.directory_rows`), each proved again by every
turn whose record of that person lists it. At the turn's end it flattens each group
through the groups it holds, within `knowledge_identity_nesting_max_depth`, into the
memberships a group entry of a source declaring `group_evidence: org` reads
(`ORG_SOURCE_ID`), reading each group's own members once and joining the members of a
group many hold once (`Nesting`), and a complete turn retires what it did not list and
every directory alias it did not prove.

Every write of a turn holds its source's sources lease from its proof of the turn (the row
still designated and active) and its read of the two keep-out lists (an erasure's keep-out
entries of the source's namespace, and the people rows an erasure wrote `erased`) to its
insert, so a clear or a removal, which write the source row under the same lease, lands
either before the write's proof or after its insert. A page that claims, removes or
proves an alias first takes the org's alias lease and runs the claim check, never inside
a sources lease.

Nothing here names a person in a log line, a metric or an answer.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from server.auth import alias_rows, machines
from server.auth.oauth_store import token_id
from server.code.app.index.pass_budget import PassBudget
from server.core import leases, request_work
from server.core.ch import get_client, query_tag, set_query_tag
from server.core.datetimes import as_aware_utc, to_naive_utc, to_whole_ms, utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    BackendUnavailableError,
    ClaimLostError,
    OverloadedError,
    ValidationError,
)
from server.identity.domain import widening
from server.knowledge.api.models_source_worker import IDENTITY_MEMBERS_MAX
from server.knowledge.app import identity_stream, mirrors, suppression
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    AssignedSourceRefused,
    assigned_bound_s,
    decode_assigned_source,
    with_options,
)
from server.knowledge.domain.group_cap import GROUP_MEMBERS_MAX, member
from server.knowledge.domain.org_identity import (
    ACTIVE,
    DEACTIVATED,
    DIRECT_SOURCE_ID,
    ERASED,
    ORG_IDENTITY_MIGRATION,
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    ORG_SOURCE_NAME,
    PAGE,
    REMOVED,
    TOP_VERSION,
    Key,
    Nesting,
    address_hash,
    cut_edges,
    join_members,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    GroupEvidence,
    KnowledgeSource,
    json_object,
)
from server.knowledge.store import group_members as group_store
from server.knowledge.store import org_identity as store
from server.knowledge.store import sources as source_store
from server.memory.domain.provenance import pipeline_actor
from server.settings import settings
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

# The org's designation lease: a set, a clear and the retirement of a removed designated
# source each hold it, so two of them never interleave.
LEASE_TTL_S = 30.0  # not a setting: a set or a clear is a few statements
LEASE_WAIT_S = 10.0  # not a setting: a change waits at most one other change's hold
BUSY = "another change to the org's identity source is running; retry shortly"
# not a setting: designated rows one read answers; more than one is a race the lease
# prevents, and a set or a clear rewrites each
DESIGNATED_MAX = 8
# not a setting: inactive designated rows one retirement pass reads, and designated rows
# one read of the stale count takes
ORPHANS_MAX = 100


def org_key(org: str) -> identity_stream.GroupKey:
    """Where the org's flattened memberships live: what group entries read."""
    return identity_stream.GroupKey(org, ORG_NAMESPACE, ORG_SOURCE_ID, ORG_SOURCE_NAME)


def direct_key(org: str) -> identity_stream.GroupKey:
    """Where each directory group's own members live: what only the flattening reads."""
    return identity_stream.GroupKey(org, ORG_NAMESPACE, DIRECT_SOURCE_ID, ORG_SOURCE_NAME)


@asynccontextmanager
async def designation_lease(org: str) -> AsyncIterator[None]:
    """Hold the org's designation lease, named by a hash of the org. 503 when another
    change holds it past `LEASE_WAIT_S`."""
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(
                leases.cluster_lease(
                    "org-identity-source:" + token_id(org), ttl_s=LEASE_TTL_S, wait_s=LEASE_WAIT_S
                )
            )
        except leases.LeaseBusy as e:
            raise OverloadedError(BUSY, retry_after_s=5) from e
        yield


# -- the designation --------------------------------------------------------------------------


async def _designated(org: str) -> list[KnowledgeSource]:
    return await source_store.org_identity_sources(org, limit=DESIGNATED_MAX)


async def source_of(org: str) -> KnowledgeSource | None:
    """The org's designated source: its one active row that holds the option, None for none
    or for two (a race the designation lease prevents). One decision statement."""
    found = await _designated(org)
    return found[0] if len(found) == 1 else None


def _off(src: KnowledgeSource) -> KnowledgeSource:
    return with_options(src, org_identity=False)


async def _write_option(src: KnowledgeSource, on: bool) -> None:
    """Write the option on `src`, read again under its sources lease the caller holds:
    a widening journal record when it turns on, a restrictive one when off. Turned on, the
    source must still stream its users and groups, and its sync state records the
    designation first (`schedule.org_designated`), so the source shows no whole turn until
    its first under the org's key, its bound counts from now, and a retry after a failed
    option write records it again."""
    fresh = await source_ops.fresh_under_lease(src, "org.set_identity_source")
    if on:
        _require_stream(fresh)
    if fresh.org_identity == on:
        return
    if on:
        state = await source_ops._read_state(fresh)
        detail = schedule.org_designated(json_object(state.get("detail", "")), utc_now())
        await source_ops._update_state(fresh, state, detail)
    await source_store.insert_assigned_source(with_options(fresh, org_identity=on))


async def _retire_keys(
    org: str, before: datetime, *, spent: Callable[[], bool] = identity_stream.never_spent
) -> tuple[int, bool]:
    """Retire every group of the org's two keys not written since `before`: how many of the
    org key's it retired, and whether it finished; (0, False) when `spent` stopped it after
    a page, so a later call finishes it."""
    retired = 0
    for key in (direct_key(org), org_key(org)):
        # Unbounded: an org key holds more than one source's groups while a replaced
        # directory's sit beside the new one's.
        retired = await identity_stream.retire_keyed(key, before=before, bound=None, spent=spent)
        if spent():
            return 0, False
    return retired, True


async def _retire_all(org: str, *, spent: Callable[[], bool] = identity_stream.never_spent) -> bool:
    """Retire every org identity group, directory alias and people row as of now: what a
    clear does, and the retirement of a removed designated source. False when `spent`
    stopped it after a page, so a later call finishes it."""
    before = to_whole_ms(utc_now())
    _, finished = await _retire_keys(org, before, spent=spent)
    if not finished:
        return False
    await retire(org, before, spent=spent)
    return not spent()


@dataclass(frozen=True)
class Change:
    """What a designation or a clear did: the source it designated, None for a clear,
    each source whose designation it ended, and whether it changed the designation. A
    designation of the source already designated, with no other to end, changes nothing:
    its option write finds the option on and writes nothing. A clear changes it when it
    ends one."""

    designated: KnowledgeSource | None
    ended: tuple[KnowledgeSource, ...]
    changed: bool


async def designate(org: str, namespace: str, name: str) -> Change:
    """Designate the source `name` of `namespace` as the org's identity source, clearing
    any other first, so a crash between leaves none designated. A source with its identity
    stream off is refused `identity_stream_off`; one that does not exist answers as
    `knowledge.source.inspect` does. 503 until every live process reads the option."""
    await machines.require_fleet(get_client(), ORG_IDENTITY_MIGRATION)
    async with designation_lease(org):
        src = await source_ops._source_or_404(org, namespace, name)
        _require_stream(src)
        found = await _designated(org)
        ended = tuple(old for old in found if old.source_id != src.source_id)
        held = any(old.source_id == src.source_id for old in found)
        for old in ended:
            # A replace retires nothing: the new source's first complete turn retires what
            # its directory lacks.
            async with source_ops.sources_lease(old.org, old.namespace):
                await _write_option(old, False)
        async with source_ops.sources_lease(org, namespace):
            await _write_option(src, True)
    return Change(designated=src, ended=ended, changed=bool(ended) or not held)


def _require_stream(src: KnowledgeSource) -> None:
    if not src.identity_stream:
        raise ValidationError(
            f"source {src.name!r} does not stream its users and groups; turn on its identity "
            "stream (identity_stream) first",
            reason="identity_stream_off",
        )


async def clear(org: str) -> Change:
    """Clear the org's designation, then retire every org identity group, directory alias
    and people row before answering. The option is written off under the cleared source's
    sources lease, which every write of its turn holds from its proof to its insert, so
    each write that proved the designation has landed before the retirement starts and
    none lands after it. The retirement runs outside that lease, whose hold is bounded for
    a few statements, and on every clear, designated source or not: a clear that failed
    part way leaves none designated and the next clear finishes it."""
    async with designation_lease(org):
        ended = tuple(await _designated(org))
        for src in ended:
            async with source_ops.sources_lease(src.org, src.namespace):
                await _write_option(src, False)
        with query_tag("knowledge.identity.retire"):
            await _retire_all(org)
    return Change(designated=None, ended=ended, changed=bool(ended))


@dataclass(frozen=True)
class Answer:
    """`org.identity_source`'s answer: the designated source, and when its last whole turn
    under the org's key started with that turn's counts."""

    namespace: str | None = None
    name: str | None = None
    last_complete_turn_at: datetime | None = None
    kept_out: int | None = None
    depth_cut: int | None = None
    cycle_cut: int | None = None


async def answer(org: str) -> Answer:
    src = await source_of(org)
    if src is None:
        return Answer()
    states = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
    turn = _org_turn(states.get(src.name, {}))
    return Answer(
        namespace=src.namespace,
        name=src.name,
        last_complete_turn_at=schedule.parsed_time(turn.read_at),
        kept_out=turn.kept_out,
        depth_cut=turn.depth_cut,
        cycle_cut=turn.cycle_cut,
    )


def _org_turn(state: Mapping[str, str]) -> schedule.OrgTurn:
    """The last whole turn under the org's key a stored sync state records."""
    return schedule.identity_state(json_object(state.get("detail", ""))).org_turn


# -- the keep-out lists -----------------------------------------------------------------------


class KeepOutUnreadable(Exception):
    """A keep-out list could not be read: the write inserts nothing."""


@dataclass(frozen=True)
class KeepOut:
    """Of a write's address hashes, those a keep-out list holds (`held`), and of those the
    ones an `erased` people row holds (`erased`), which get no people row either."""

    held: frozenset[str] = frozenset()
    erased: frozenset[str] = frozenset()


async def keep_out(org: str, namespace: str, hashes: Collection[str]) -> KeepOut:
    """The keep-out lists a write of the org identity source's turn reads right before it
    inserts, both read past every committed write: the erasure keep-out entries of
    `namespace`, the designated source's, and the `erased` people rows. KeepOutUnreadable
    when either cannot be read."""
    wanted = set(hashes)
    if not wanted:
        return KeepOut()
    try:
        kept = await suppression.suppressor(org, namespace)
        erased = await store.erased(org, wanted)
    except Exception as e:  # noqa: BLE001 — an unread keep-out list writes nothing
        log.warning("knowledge.identity: a keep-out list read failed: %s", type(e).__name__)
        raise KeepOutUnreadable from None
    entries = {h for e in kept.entries for h in e.person.emails}
    return KeepOut(frozenset(wanted & entries) | frozenset(erased), frozenset(erased))


# -- one page of a turn -----------------------------------------------------------------------


class _User(Protocol):
    id: str
    email: str
    email_verified: bool
    emails: list[str]
    active: bool


class _Group(Protocol):
    id: str
    members: list[str]
    complete: bool
    display_name: str
    emails: list[str]
    member_groups: list[str]


@dataclass
class Page:
    """What one page of the org identity source's turn did, beside `Written`."""

    # Whether every group fitted the turn's bound.
    fit: bool = True
    # Whether a keep-out list could not be read, so the page wrote nothing.
    unread: bool = False
    # The addresses of the page's directory people a keep-out list holds.
    kept_out: int = 0


@dataclass
class _Record:
    """A directory user with a verified primary address: its position in the page, its
    person, when one account holds the primary, and its other addresses."""

    at: int
    primary: str
    others: tuple[str, ...]
    active: bool
    person: str = ""

    @property
    def addresses(self) -> tuple[str, ...]:
        return self.primary, *self.others


@dataclass
class _DirGroup:
    group_id: str
    display_name: str
    emails: list[str]
    member_groups: list[str]
    members: list[str] | None
    complete: bool


def _records(users: Sequence[_User]) -> list[_Record]:
    out = []
    for at, user in enumerate(users):
        primary = identity_stream.email(user.email) if user.email_verified else ""
        if not primary:
            continue
        others = sorted({identity_stream.email(a) for a in user.emails} - {"", primary})
        out.append(_Record(at, primary, tuple(others), user.active))
    return out


def _groups(groups: Sequence[_Group], room: int) -> tuple[list[_DirGroup], int, bool]:
    """The page's groups as stored, at most `room`, the count not stored or stored with no
    member, and whether every one fitted."""
    found: dict[str, _DirGroup] = {}
    for group in groups:
        gid = member(group.id)
        if not gid or gid in found:
            continue
        members = sorted({identity_stream.email(m) for m in group.members} - {""})
        whole = group.complete and len(members) <= GROUP_MEMBERS_MAX
        found[gid] = _DirGroup(
            group_id=gid,
            display_name=group.display_name.strip(),
            emails=sorted({identity_stream.email(e) for e in group.emails} - {""}),
            member_groups=sorted({member(g) for g in group.member_groups} - {"", gid}),
            members=members if whole else None,
            complete=whole,
        )
    kept = [found[gid] for gid in sorted(found)[: max(0, room)]]
    incomplete = len(groups) - len(kept) + sum(not g.complete for g in kept)
    return kept, incomplete, len(kept) == len(found)


Prove = Callable[[], Awaitable[KnowledgeSource]]


async def _proved(prove: Prove) -> KnowledgeSource:
    """The turn proved again under the caller's sources lease, its row still designated
    and active: a CLAIM_LOST otherwise, so the write inserts nothing."""
    src = await prove()
    if not (src.org_identity and src.active):
        raise ClaimLostError("the claim is not current; claim the source's next turn")
    return src


async def write_page(
    src: KnowledgeSource,
    users: Sequence[_User],
    groups: Sequence[_Group],
    read_at: datetime,
    out: identity_stream.Written,
    *,
    room: int,
    prove: Prove,
    counted: Collection[int] = (),
) -> Page:
    """Write one page of the designated source's turn read at `read_at`: its people rows,
    its groups' own members and edges, and its records' directory aliases, proving again
    each one a record still lists. A page that claims, removes or proves an alias takes
    the org's alias lease and checks every alias it claims first; then, under the source's
    sources lease, it proves the turn again, reads the keep-out lists and inserts, holding
    out every address they hold. A keep-out list that cannot be read inserts nothing and
    leaves the turn incomplete. Each user the page holds out or refuses an alias is
    counted once in `users_refused`, unless its position is in `counted`: the users whose
    entity records were refused, counted already."""
    org = src.org
    page = Page()
    records = _records(users)
    kept, incomplete, page.fit = _groups(groups, room)
    out.groups_incomplete += incomplete
    persons = await alias_rows.persons_of(org, {r.primary for r in records})
    wanted: dict[str, set[str]] = {}
    for r in records:
        r.person = persons.get(r.primary, "")
        if r.person:
            wanted.setdefault(r.person, set()).update(r.others)
    held = await alias_rows.own(org, wanted)
    claims, removals, confirms = alias_rows.directory_changes(held, wanted, read_at)
    listed = {a for r in records for a in r.addresses}
    # Hashed before the sources lease, whose hold is bounded for a few statements.
    hashes = {a: address_hash(org, a) for a in listed.union(*(g.members or () for g in kept))}
    async with AsyncExitStack() as stack:
        aliases: list[alias_rows.AliasRow] = []
        refused_persons: set[str] = set()
        if claims or removals or confirms:
            await stack.enter_async_context(alias_rows.claim_lease(org))
            aliases, refused_persons = await alias_rows.directory_rows(
                org, claims, removals, confirms, read_at
            )
        async with source_ops.sources_lease(org, src.namespace):
            await _proved(prove)
            try:
                keep = await keep_out(org, src.namespace, hashes.values())
            except KeepOutUnreadable:
                page.unread = True
                out.users_status = "records_pending"
                out.groups_incomplete += len(kept) - sum(not g.complete for g in kept)
                return page
            out_of = {a for a, h in hashes.items() if h in keep.held}
            # Each directory person is on one page of a turn, so the turn's sum counts an
            # address once; a group's members are held out without being counted.
            page.kept_out = len(listed & out_of)
            # A user counts once whatever holds it out or refuses its aliases.
            refused = {
                r.at
                for r in records
                if r.person in refused_persons or not out_of.isdisjoint(r.addresses)
            }
            out.users_refused += len(refused.difference(counted))
            await _insert_page(src, records, kept, aliases, read_at, keep, hashes, out_of)
            out.groups_written += len(kept)
    return page


async def _insert_page(
    src: KnowledgeSource,
    records: Sequence[_Record],
    kept: Sequence[_DirGroup],
    aliases: Sequence[alias_rows.AliasRow],
    read_at: datetime,
    keep: KeepOut,
    hashes: Mapping[str, str],
    out_of: Collection[str],
) -> None:
    org = src.org
    people: dict[str, dict[str, Any]] = {}
    for r in records:
        for address in r.addresses:
            h = hashes[address]
            if h in keep.erased:
                continue
            row = {
                "org": org,
                "address_sha256": h,
                "state": ACTIVE if r.active else DEACTIVATED,
                "has_account": int(bool(r.person)),
                "synced_at": read_at,
            }
            # An address two records list is active when either lists it active.
            if h not in people or row["state"] == ACTIVE:
                people[h] = row
    blocked = {r.person for r in records if r.person and r.primary in out_of}
    # An alias held out is neither claimed nor proved again, so a whole turn retires it.
    written = [
        a
        for a in aliases
        if a.state == alias_rows.REMOVED or (a.address not in out_of and a.person not in blocked)
    ]
    await store.insert_people(list(people.values()))
    await identity_stream.write_keyed(
        direct_key(org),
        {
            g.group_id: None if g.members is None else [m for m in g.members if m not in out_of]
            for g in kept
        },
        read_at,
        capped=False,
    )
    await store.insert_groups(
        [
            {
                "org": org,
                "group_id": g.group_id,
                "display_name": g.display_name,
                "emails": g.emails,
                "member_groups": g.member_groups,
                "complete": int(g.complete),
                "synced_at": read_at,
            }
            for g in kept
        ]
    )
    await alias_rows.write(written)


# -- the turn's end ---------------------------------------------------------------------------


@dataclass
class Ended:
    """What the end of a designated source's turn did."""

    # Whether every write of the end landed and, for a whole turn, its retirement ran.
    whole: bool = True
    unread: bool = False
    depth_cut: int = 0
    cycle_cut: int = 0
    retired: int = 0


class _Walks:
    """The flattened members of the groups a turn listed (`Nesting`), joined a page at a
    time in `order`, where each walk comes after the walks it joins. A page plans its next
    `PAGE` walks, reads the own members of their groups, then joins those walks until the
    walks it joined hold `IDENTITY_MEMBERS_MAX` members, so a directory where many groups
    hold one large group costs a page no more than a page's members. A page may stop
    after a few walks: the next starts at the first walk not joined and plans only the
    walks past those an earlier page planned. The planning and the joins run off the
    event loop. Each group's own members are read once, by the first page that needs
    them, and kept until its last walk is joined; a walk is kept until every walk that
    joins it is joined and, for a group's own walk, its membership is answered. A walk
    through a group not read whole admits nobody, as does a walk that joins one that
    admits nobody. The page reads no member for a walk through a group not read whole, or
    through a walk an earlier page found admits nobody: a walk past the members bound is
    known only once it is joined, after its page's read."""

    def __init__(
        self, org: str, read_at: datetime, nesting: Nesting, complete: Mapping[str, bool]
    ) -> None:
        self._org, self._read_at, self._nesting, self._complete = org, read_at, nesting, complete
        self.order = nesting.order(sorted(nesting.edges))
        self._at = 0  # the first walk of `order` not joined
        self._plan_at = 0  # the first walk of `order` not planned
        # Each walk planned and not joined: the walks it joins, and whether it admits nobody.
        self._held: dict[Key, list[Key]] = {}
        self._nobody: dict[Key, bool] = {}
        # Each walk's uses: the walks that join it, and its group's membership for a root.
        self._uses = Counter(k for key in self.order for k in nesting.held(key))
        self._uses.update(nesting.root(group) for group in nesting.edges)
        self._walks_of = Counter(group for group, _ in self.order)
        self._own: dict[str, list[str] | None] = {}
        self._joined: dict[Key, frozenset[str] | None] = {}

    @property
    def done(self) -> bool:
        return self._at >= len(self.order)

    async def page(self) -> dict[str, list[str] | None]:
        """Join the next walks of `order`, at least one: each group whose own membership
        one of them is, with its members sorted, None for one that admits nobody."""
        end = self._at + PAGE
        wanted = await asyncio.to_thread(self._plan, end)
        if wanted:
            own = await store.direct_members(self._org, wanted, self._read_at)
            # A listed group with no stored row admits nobody, as one stored with no member.
            self._own.update((group, own.get(group)) for group in wanted)
        found, joined = await asyncio.to_thread(self._join_page, self.order[self._at : end])
        self._at += joined
        return found

    def _plan(self, end: int) -> set[str]:
        """Plan each walk of `order` before `end` that no earlier page planned: the walks it
        joins, and whether it admits nobody. The groups whose own members a walk planned
        needs that no earlier page read."""
        wanted: set[str] = set()
        for key in self.order[self._plan_at : end]:
            held = self._held[key] = self._nesting.held(key)
            # A walk it joins is planned and not joined, or joined and kept for it.
            nobody = self._nobody[key] = not self._complete[key[0]] or any(
                self._nobody[k] if k in self._nobody else self._joined[k] is None for k in held
            )
            if not nobody and key[0] not in self._own:
                wanted.add(key[0])
        self._plan_at = max(self._plan_at, end)
        return wanted

    def _join_page(self, keys: Sequence[Key]) -> tuple[dict[str, list[str] | None], int]:
        """Join `keys` in order until the walks joined hold `IDENTITY_MEMBERS_MAX` members:
        the memberships answered, and how many of `keys` were joined."""
        found: dict[str, list[str] | None] = {}
        size = 0
        for at, key in enumerate(keys, 1):
            group = key[0]
            held = self._held.pop(key)
            walk = self._joined[key] = None if self._nobody.pop(key) else self._join(key, held)
            for k in held:
                self._release(k)
            self._walks_of[group] -= 1
            if not self._walks_of[group]:
                self._own.pop(group, None)
            if key == self._nesting.root(group):
                found[group] = None if walk is None else sorted(walk)
                self._release(key)
            size += len(walk or ())
            if size >= IDENTITY_MEMBERS_MAX:
                return found, at
        return found, len(keys)

    def _join(self, key: Key, held: Sequence[Key]) -> frozenset[str] | None:
        walks: list[frozenset[str]] = []
        for k in held:
            walk = self._joined[k]
            if walk is None:
                return None
            walks.append(walk)
        return join_members(self._own[key[0]], walks, GROUP_MEMBERS_MAX)

    def _release(self, key: Key) -> None:
        self._uses[key] -= 1
        if not self._uses[key]:
            del self._uses[key], self._joined[key]


def _planned(
    org: str,
    read_at: datetime,
    edges: Mapping[str, Sequence[str]],
    complete: Mapping[str, bool],
    max_depth: int,
) -> tuple[_Walks, tuple[int, int]]:
    """The turn's walks and the edges they cut (`cut_edges`): each a pass over every
    listed group and edge, and the cut edges several, so a caller runs it off the event
    loop."""
    nesting = Nesting.of(edges, max_depth)
    return _Walks(org, read_at, nesting, complete), cut_edges(nesting)


def _runs[K](sizes: Mapping[K, int]) -> Iterator[list[K]]:
    """The keys of `sizes`, in order, cut into runs whose sizes together stay within the
    members one page of a turn sends (`IDENTITY_MEMBERS_MAX`): one write of a turn's end
    holds the sources lease no longer than a page's does, and one rewrite of a user
    erasure holds no more members than a page. A row holds at most `GROUP_MEMBERS_MAX`
    members, fewer than the bound, so no run passes it."""
    run: list[K] = []
    total = 0
    for key, size in sizes.items():
        if run and total + size > IDENTITY_MEMBERS_MAX:
            yield run
            run, total = [], 0
        run.append(key)
        total += size
    if run:
        yield run


async def _write_flat(
    src: KnowledgeSource,
    run: Mapping[str, list[str] | None],
    read_at: datetime,
    prove: Prove,
    hashed: dict[str, str],
) -> bool:
    """Write a run of flattened roots under the org's key, under the sources lease with the
    turn proved again and the keep-out lists read right before the insert. `hashed` holds
    the hash of each address an earlier run of the turn's end hashed, and gains this run's,
    so an address in many groups is hashed once. False when a list could not be read, so
    nothing was written."""
    org = src.org
    members = {a for found in run.values() for a in found or ()}
    # Hashed before the sources lease, whose hold is bounded for a few statements.
    hashed.update((a, address_hash(org, a)) for a in members.difference(hashed))
    hashes = {a: hashed[a] for a in members}
    async with source_ops.sources_lease(org, src.namespace):
        await _proved(prove)
        try:
            keep = await keep_out(org, src.namespace, hashes.values())
        except KeepOutUnreadable:
            return False
        out_of = {a for a, h in hashes.items() if h in keep.held}
        await identity_stream.write_keyed(
            org_key(org),
            {
                root: None if found is None else [m for m in found if m not in out_of]
                for root, found in run.items()
            },
            read_at,
            capped=True,
        )
    return True


async def end_turn(src: KnowledgeSource, read_at: datetime, *, whole: bool, prove: Prove) -> Ended:
    """End the designated source's turn read at `read_at`: flatten each group it listed
    through the groups it holds into the memberships group entries read, a page of walks
    at a time (`_Walks`) and each write within a page's members (`_runs`), under the
    sources lease with the keep-out lists read again and each address hashed once; then,
    for a `whole` turn, retire every group, person and directory alias it did not list,
    however many groups the org's keys hold; and count the readers past the per-reader
    cap into the org key's over-cap row. The edges between the listed groups that the
    walks cut are counted once each (`cut_edges`), not once for each group whose walk cuts
    them.

    The retirement and the count run after the turn is proved again, outside the sources
    lease, whose hold is bounded for a few statements: they write no member, and a
    retirement removes only what the turn did not list, older than its claim, which a
    clear, the next whole turn or the removed source's retirement removes as well."""
    org = src.org
    ended = Ended()
    set_query_tag("knowledge.identity.flatten")
    listed = await store.turn_groups(org, read_at)
    edges = {str(r["group_id"]): [str(g) for g in r["member_groups"]] for r in listed}
    complete = {str(r["group_id"]): bool(r["complete"]) for r in listed}
    max_depth = int(settings.knowledge_identity_nesting_max_depth)
    walks, (ended.depth_cut, ended.cycle_cut) = await asyncio.to_thread(
        _planned, org, read_at, edges, complete, max_depth
    )
    hashed: dict[str, str] = {}
    while not walks.done:
        found = await walks.page()
        for roots in _runs({root: len(found[root] or ()) for root in sorted(found)}):
            run = {root: found[root] for root in roots}
            if not await _write_flat(src, run, read_at, prove, hashed):
                ended.unread, ended.whole = True, False
                return ended
    await _proved(prove)
    if whole:
        set_query_tag("knowledge.identity.retire")
        ended.retired, _ = await _retire_keys(org, read_at)
        await retire(org, read_at)
    counted = await identity_stream.write_cap_keyed(
        org_key(org),
        read_at=read_at,
        cap=int(settings.knowledge_identity_max_groups_per_reader),
    )
    ended.whole = whole and counted
    return ended


# -- retirement -------------------------------------------------------------------------------

# What one phase of `retire` did: how many rows it wrote, and whether it finished.
Phase = tuple[int, bool]


async def retire(
    org: str, before: datetime, *, spent: Callable[[], bool] = identity_stream.never_spent
) -> int:
    """Retire what no turn listed since `before`, in pages of `PAGE`: empty the addresses
    and held groups of each such group row, then write `removed` over each such `active`
    or `deactivated` people row and over each `directory` alias no page proved since: one
    whose person's record no longer lists its address, whoever lists the address now
    (`alias_rows.directory_changes`). Each page reads its rows again right before its write
    and leaves one a turn listed, or an admin or a person changed, since its page picked
    it; an alias page's read and write hold the org's alias lease
    (`alias_rows.remove_unchanged`). Stops after the page that `spent` answers true for.
    How many rows it wrote."""
    done = 0
    for phase in (_retire_groups, _retire_people, _retire_aliases):
        written, finished = await phase(org, before, spent)
        done += written
        if not finished:
            break
    return done


async def _retire_groups(org: str, before: datetime, spent: Callable[[], bool]) -> Phase:
    """`retire`'s group rows: one with no address and no held group matches no group entry
    and flattens into none. How many it wrote, and whether it finished."""
    at = as_aware_utc(before)
    done, after = 0, ""
    while ids := await store.unlisted_groups(org, before, after=after, limit=PAGE):
        rows = [
            {**r, "emails": [], "member_groups": [], "complete": 0}
            for r in await store.groups_of(org, ids)
            if as_aware_utc(r["synced_at"]) < at
        ]
        await store.insert_groups(rows)
        done, after = done + len(rows), ids[-1]
        if len(ids) < PAGE:
            break
        if spent():
            return done, False
    return done, True


async def _retire_people(org: str, before: datetime, spent: Callable[[], bool]) -> Phase:
    """`retire`'s people rows."""
    at = as_aware_utc(before)
    done, after = 0, ""
    while rows := await store.unlisted_people(org, before, after=after, limit=PAGE):
        now = await store.people_of(org, [str(r["address_sha256"]) for r in rows])
        stale = [
            {**{c: n[c] for c in store.PEOPLE_COLUMNS}, "state": REMOVED}
            for r in rows
            if (n := now.get(str(r["address_sha256"]))) is not None
            and n["state"] in (ACTIVE, DEACTIVATED)
            and as_aware_utc(n["synced_at"]) < at
        ]
        await store.insert_people(stale)
        done, after = done + len(stale), str(rows[-1]["address_sha256"])
        if len(rows) < PAGE:
            break
        if spent():
            return done, False
    return done, True


async def _retire_aliases(org: str, before: datetime, spent: Callable[[], bool]) -> Phase:
    """`retire`'s directory aliases."""
    since = to_naive_utc(before)
    done, after = 0, ("", "")
    while page := await alias_rows.directory_aliases(org, after=after, limit=PAGE):
        stale = [a for a in page if a.proved_at is None or a.proved_at < since]
        done += await alias_rows.remove_unchanged(org, stale)
        after = (page[-1].person, page[-1].address)
        if len(page) < PAGE:
            break
        if spent():
            return done, False
    return done, True


@dataclass
class Orphaned:
    """What `retire_orphaned` did: whether it ran out of its budget before it finished, and
    how many orgs failed."""

    cut: bool = False
    failed: int = 0


async def retire_orphaned(budget: PassBudget, *, worker: str, actor: str) -> Orphaned:
    """Retire the evidence of each org whose designated source was removed: the inactive
    rows that still hold the option, an org at a time under the designation lease. With
    no source designated since, every org identity group, directory alias and people row
    is retired as a clear does; with one designated since, nothing is, since its first
    complete turn retires what its directory lacks. Then each such row is rewritten
    without the option under its sources lease, while it is still that inactive row, so
    no later pass reads it. Checked against `budget` between orgs and between pages; an
    org whose retirement fails is counted and the others go on."""
    result = Orphaned()
    rows = await source_store.retired_org_identity_sources(limit=ORPHANS_MAX)
    for org, group in itertools.groupby(rows, key=lambda r: r.org):
        if budget.exhausted():
            result.cut = True
            return result
        removed = list(group)
        with pipeline_actor(actor):
            set_worker_identity(worker, org=org)
            try:
                with query_tag("knowledge.identity.retire"):
                    finished = await _retire_org(org, removed, budget)
                if not finished:
                    result.cut = True
                    return result
            except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
                log.warning("knowledge.identity: an org's retirement failed: %s", type(e).__name__)
                result.failed += 1
    return result


async def stale_sources() -> int:
    """How many designated sources, in every org, ran no whole turn under the org's key
    within their bound: the last started longer ago than it, or none did and it has passed
    since their designation. Until a replacing source's first whole turn, the previous
    directory's memberships admit within their own bound. Read `ORPHANS_MAX` sources at a
    time."""
    now = utc_now()
    stale = 0
    after = ("", "", "")
    while rows := await source_store.designated_sources(after=after, limit=ORPHANS_MAX):
        states = await source_store.read_states_across(
            {(s.org, s.namespace, s.name): s.source_id for s in rows}
        )
        for src in rows:
            try:
                config, _items = decode_assigned_source(src)
            except AssignedSourceRefused:
                continue  # a registration this build does not read runs no turn here
            turn = _org_turn(states.get((src.org, src.namespace, src.name), {}))
            since = schedule.parsed_time(turn.read_at) or schedule.parsed_time(turn.designated_at)
            if since is None or (now - since).total_seconds() > assigned_bound_s(config):
                stale += 1
        if len(rows) < ORPHANS_MAX:
            break
        after = (rows[-1].org, rows[-1].namespace, rows[-1].name)
    return stale


async def _retire_org(org: str, removed: Sequence[KnowledgeSource], budget: PassBudget) -> bool:
    """`retire_orphaned` of one org; False when the budget ran out before it finished."""
    async with designation_lease(org):
        if await source_of(org) is None and not await _retire_all(org, spent=budget.exhausted):
            return False
        for src in removed:
            async with source_ops.sources_lease(src.org, src.namespace):
                held = await source_store.latest_source(src.org, src.namespace, src.name)
                if held is not None and held.version == src.version and not held.active:
                    await source_store.insert_source(_off(held))
    return True


# -- a user erasure ---------------------------------------------------------------------------


async def write_erased(org: str, addresses: Collection[str]) -> int:
    """Write `erased` people rows, at the top version, for each of `addresses`, so no turn
    row replaces them and every later write of a turn holds the addresses out: the first
    step of a user erasure. How many."""
    hashes = set()
    for address in addresses:
        try:
            hashes.add(address_hash(org, address))
        except ValueError:
            continue  # a blank spelling names no address
    at = to_whole_ms(utc_now())
    await store.insert_people(
        [
            {
                "org": org,
                "address_sha256": h,
                "state": ERASED,
                "has_account": 0,
                "synced_at": at,
                "version": TOP_VERSION,
            }
            for h in sorted(hashes)
        ]
    )
    return len(hashes)


async def rewrite_members(org: str, spellings: Collection[str]) -> int:
    """Write each live org identity membership row that names any of `spellings` again at a
    higher version without them, read past every committed write: the user erasure's
    rewrite, once the turns that read the keep-out lists before its `erased` rows have
    ended. It finds the rows a page of `PAGE` at a time by their keys and member counts,
    then reads them whole and writes them again in runs within the members one page of a
    turn sends (`_runs`): a row holds up to `GROUP_MEMBERS_MAX`, so a page of whole rows
    could hold millions. How many rows."""
    names = {s.lower() for s in spellings if s}
    done, after = 0, ("", "")
    while sizes := await store.naming_keys(org, names, after=after, limit=PAGE):
        for keys in _runs(sizes):
            done += await _rewrite_run(org, names, keys)
        if len(sizes) < PAGE:
            break
        after = next(reversed(sizes))
    return done


async def _rewrite_run(org: str, names: set[str], keys: Sequence[tuple[str, str]]) -> int:
    """`rewrite_members` of the rows of `keys`, read whole again: how many it rewrote."""
    rows = await store.members_naming(org, names, keys)
    rewritten: list[dict[str, Any]] = []
    for sid in sorted({str(r["source_id"]) for r in rows}):
        version = await group_store.version_for(org, ORG_NAMESPACE, sid)
        rewritten += [
            {**r, "members": [m for m in r["members"] if m not in names], "version": version}
            for r in rows
            if r["source_id"] == sid
        ]
    await group_store.insert(rewritten)
    return len(rows)


# -- group evidence ---------------------------------------------------------------------------


async def known_address(org: str, address_hashes: Collection[str]) -> set[str]:
    """Of `address_hashes` (`person_hash(org, "email", address)`), those an org identity
    people row holds in any state: a person the directory lists or listed, with or without
    an account, removed or erased. Raises when the table cannot be read, never answering
    none for an unread table."""
    return await store.known(org, address_hashes)


@dataclass(frozen=True)
class EvidenceGroup:
    """One group a source's lists name that the org identity source matches."""

    entry: str
    group_id: str
    matched_by: str  # "id" or "email"
    items: int
    members: int
    added: int


def evidence_hash(
    src: KnowledgeSource, evidence: GroupEvidence, designated: KnowledgeSource | None
) -> str:
    """The `preview_sha256` of declaring `evidence` on `src` while `designated` is the org's
    identity source: over the source's version, the change and the designated source,
    never a count, which ingestion moves between a preview and its confirm."""
    return widening.decision_hash(
        {
            "op": "knowledge.source.update",
            "field": "group_evidence",
            "org": src.org,
            "namespace": src.namespace,
            "name": src.name,
            "source_id": src.source_id,
            "version": src.version,
            "mode": evidence.mode,
            "authoritative_directory": evidence.authoritative_directory,
            "designated": None
            if designated is None
            else [designated.namespace, designated.name, designated.source_id],
        },
        grants=(),
    )


@dataclass(frozen=True)
class EvidencePreview:
    """What declaring a source's group evidence admits (`evidence_preview`)."""

    groups: list[EvidenceGroup]  # the most named first, at most the call's limit
    matched: int  # every match of an entry the source's copies name with a directory group
    designated: KnowledgeSource | None  # the org's identity source
    preview_sha256: str  # what a confirm sends (`evidence_hash`)


async def evidence_preview(
    src: KnowledgeSource, evidence: GroupEvidence, *, limit: int
) -> EvidencePreview:
    """What declaring `evidence` on `src` admits: each match of a group entry its copies'
    lists name with a group of the org identity source, by stable id or, from an
    authoritative directory, by one of its addresses, with how many copies name the entry,
    how many members the directory holds and how many of those the source's own evidence
    does not; at most `limit`, the most named first, and how many matches there are, each
    of which a confirm admits. The dry run of `org` is marked as a request that touches a
    mirror (503 when it cannot be, which no op call meets), whether or not the namespace has
    a mirror yet, so the mark tells nothing of what the namespace holds; its two statements
    over the mirror run as private work."""
    designated = await source_of(src.org)
    digest = evidence_hash(src, evidence, designated)
    if not evidence.org:
        return EvidencePreview([], 0, designated, digest)
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the source's copies cannot be read here")
    mirror = (
        await mirrors.live_mirror(src.org, src.namespace) if src.access == MIRRORED_ACCESS else ""
    )
    if not mirror:
        return EvidencePreview([], 0, designated, digest)
    with private_work():
        matches, matched = await store.evidence_matches(
            src.org, mirror, src.source_id, by_email=evidence.authoritative_directory, limit=limit
        )
        counts = await store.evidence_counts(
            src.org, mirror, src.source_id, [(entry, gid) for entry, gid, _how, _items in matches]
        )
    # A directory group retired between the two reads is left out.
    groups = [
        EvidenceGroup(entry, gid, how, items, *counts[entry, gid])
        for entry, gid, how, items in matches
        if (entry, gid) in counts
    ]
    return EvidencePreview(groups, matched, designated, digest)


__all__ = [
    "Answer",
    "EvidenceGroup",
    "EvidencePreview",
    "KeepOut",
    "KeepOutUnreadable",
    "Orphaned",
    "Page",
    "answer",
    "clear",
    "designate",
    "designation_lease",
    "direct_key",
    "end_turn",
    "evidence_hash",
    "evidence_preview",
    "keep_out",
    "known_address",
    "org_key",
    "retire",
    "retire_orphaned",
    "rewrite_members",
    "source_of",
    "stale_sources",
    "write_erased",
    "write_page",
]
