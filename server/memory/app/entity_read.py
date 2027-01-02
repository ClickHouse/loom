"""The entity records' read API: resolve the entity addresses links name to records,
find the record a read of an address serves and describe it, list the records joined to
one by a verified key, and give the live call a record's kind binds
(docs/architecture/entity-identity.md#resolving-a-mention).

Every read binds only the namespaces of the address's kind that the caller may read: a
statement bounded to the caller's reach finds them (`_caller_reach`), and the gate
decides each (`authz.CachedGate`, viewer). A record, alias, decision or suggestion row
outside them is never read or counted, and one whose grant cannot be verified is left out
and noted (`identity: entity_reach_unverified`). A record that cannot be read answers as
missing.
The caller is the auth bound to the running call (`server.auth.context.current_auth_var`):
an op's caller, or the principal a worker binds before it resolves for that principal.
With none bound while sign-in is on, nothing is readable, so a pass that forgot to bind
its principal resolves nothing; with sign-in off, every namespace of the kind is.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched
from typing import Any, Final, Literal, cast

from server.auth import reach
from server.auth.authz import CachedGate, row_reach
from server.auth.context import (
    current_auth,
    every_namespace_scope,
    readable_collections,
    reads_past_claims,
    resolve_my_namespaces,
)
from server.auth.directory import (
    ClassificationUnavailable,
    code_entries_once,
    directory,
    repositories_read_once,
)
from server.auth.fail_closed import (
    keeping_unverified,
    note_answered_unverified,
    noting_failures,
)
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable
from server.auth.service_accounts import inheriting_creator
from server.core import keyed_hash, namespace_write_marks, request_work
from server.core.background import gather_or_cancel
from server.core.ch import sequential_reads
from server.core.ch_params import one_of
from server.core.instances import fleet_at_cached
from server.core.principals import subject_in
from server.identity.app.namespace_ontology import (
    Scope,
    kind_namespace_pages,
    load_entity_kinds,
    readable_kind_namespaces,
    readable_person_kinds,
)
from server.knowledge.app.entity_link_reads import AliasRow, context_facets, entity_alias_rows
from server.knowledge.domain.addresses import EntityRef, key
from server.knowledge.domain.item_links import AliasReason
from server.memory.api.models_entity import RecordState
from server.memory.app import entity_key
from server.memory.domain.entity_kinds import (
    DECISION_OWNER,
    ENTITY_PAIRS_MIGRATION,
    EntityRecord,
    EntitySpec,
    LiveBinding,
    LiveCall,
    address_of,
    live_call,
    parse_address,
    tie_break,
    verified_join,
)
from server.memory.domain.entity_suggest import PairRow
from server.memory.store import entity_pairs
from server.memory.store import entity_records as store
from server.memory.store.sql import read_your_writes_enabled
from server.observability import degradations, metrics
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

MAX_ADDRESSES: Final = 500  # not a setting: one resolve call's addresses; callers batch
TARGETS_MAX: Final = 10  # not a setting: the tied records one resolution names
JOINED_MAX: Final = 8  # not a setting: the records one record lists as joined
# The request memos of what the caller reads of each entity kind (`_kind_readable`) and of
# the person kinds (`person_kinds`), by principal, reach, org and kind: a links read
# resolves its mentions and then reads their live calls, and a fetch serves its addresses
# in parts.
_KIND_READS: Final = "entity_read.kind_namespaces"
_PERSON_KINDS: Final = "entity_read.person_kinds"
# The request memo of the namespaces the caller may read of an org (`_caller_reach`), by
# principal, reach and org: the entity kinds and the person kinds of a request share it.
_REACHES: Final = "entity_read.reaches"

Outcome = Literal["exact", "verified", "suggested", "tied", "unresolved"]
# How an address reached a record: a decision alias, its own key or a declared alias, or
# a lookup alias (a verified key the record holds)
_Via = Literal["decision", "exact", "lookup"]
_VIA_RANK: Final[Mapping[str, int]] = {"lookup": 0, "exact": 1, "decision": 2}


@dataclass(frozen=True)
class Resolution:
    # canonical record addresses, at most TARGETS_MAX, by namespace then address: the
    # first of a tie past it, noted `identity: entity_targets_capped`; a key two
    # namespaces hold ties, its address named once
    targets: tuple[str, ...]
    strength: Literal["strong", "lead"] | None
    outcome: Outcome
    # what chose the target: context:<attribute>, recency:<seconds> or decision:<id>; for
    # a tie the rule breaks none of, the rules that removed a record from its leads,
    # comma-separated (`tie_break`)
    rule: str | None = None


UNRESOLVED: Final = Resolution((), None, "unresolved")
SUGGESTED: Final = Resolution((), None, "suggested")


@dataclass(frozen=True, slots=True)
class MentionRef:
    """An entity address a link names and the item that mentions it, whose facet named
    by the kind's tie rule is the tie's context; no owner gives none."""

    address: str
    owner_namespace: str = ""
    owner_uri: str = ""


@dataclass(frozen=True, slots=True)
class AssumedDecision:
    """A decision on two entity addresses a dry run resolves as if it were written, or with
    `revoked` as if it were revoked: its alias and its row are added to, or taken out of,
    what the reads answer, and its pair's suggestion row (`suggestion`, when there is one)
    reads as the commit leaves it, settled or open again. Nothing is written."""

    row: PairRow
    revoked: bool = False
    suggestion: PairRow | None = None

    @property
    def opens(self) -> bool:
        """Whether the pair's suggestion row is open once the commit is done: a decision
        settles it, and its revoke opens a settled one again."""
        s = self.suggestion
        return self.revoked and s is not None and s.state in ("open", "decided")

    @property
    def owner(self) -> str:
        """The owner of the alias the decision writes."""
        return f"{DECISION_OWNER}{self.row.decision_id}"

    def alias(self, org: str) -> AliasRow | None:
        """The alias a `same` on a name-only mention and a record writes: the mention's
        address names the record."""
        d = self.row
        if self.revoked or d.state != "same" or d.pair_kind != "mention_record":
            return None
        mention = d.right if d.keep == d.left else d.left
        return AliasRow(
            key(org, mention), d.namespace, mention, d.keep, self.owner, AliasReason.LOOKUP_FORM
        )


def node_state(resolution: Resolution) -> Literal["live", "unresolved"]:
    """The state an entity end shows: `live` when one record or a verified join answers
    it strongly, `unresolved` otherwise. Every links read sets an entity node's state
    from here once the answer's links are served (`item_links_read._with_entities`), so
    two reads never show two states for one link."""
    return "live" if resolution.strength == "strong" else "unresolved"


@dataclass(frozen=True, slots=True)
class _Target:
    record: EntityRecord
    via: _Via
    rule: str | None = None


@dataclass
class _Found:
    """The records one address reached: by namespace, then record address."""

    ref: EntityRef
    by_ns: dict[str, dict[str, _Target]] = field(default_factory=dict)
    # whether an alias row named the address, so it is no name-only mention
    aliased: bool = False


@dataclass(frozen=True)
class RecordView:
    """One record as a fetch serves it (not `models_entity.EntityView`, the name
    cluster's view)."""

    address: str
    kind: str
    key: str
    namespace: str
    names: tuple[str, ...]
    partition: str
    attributes: Mapping[str, str]
    state: RecordState
    retired_at: datetime | None
    origin: str
    joined: tuple[str, ...]
    # When a write first and last recorded the record.
    first_seen: datetime
    last_seen: datetime
    # The live call that reads the record's current state, from its kind's live binding:
    # served for the caller's own live read to make, never run or looked up here.
    live: LiveCall | None = None


def nothing_readable() -> bool:
    """Whether no caller is bound while sign-in is on, so that no namespace is readable."""
    return current_auth() is None and settings.auth_actually_required()


@dataclass(frozen=True)
class _Read:
    """What the caller reads of an org's entity kinds: `rows`, at most
    KIND_NAMESPACES_MAX, whether more it reads follow (`capped`), whether a namespace
    was left out because its reach could not be verified (`unverified`), and the
    namespaces the request's audience cut of those the read found (`cuts`)."""

    rows: tuple[Any, ...]
    capped: bool
    unverified: bool
    cuts: reach.Cuts

    def noted(self) -> tuple[Any, ...]:
        """`rows`, the read's notes made: `identity: entity_namespaces_capped` and
        `identity: entity_reach_unverified`, naming no namespace, and its audience cuts
        (`reach.note_cuts`), so every call that takes the read notes them."""
        if self.capped:
            degradations.partial("identity", "entity_namespaces_capped")
        if self.unverified:
            degradations.partial("identity", "entity_reach_unverified")
        reach.note_cuts(self.cuts)
        return self.rows


@dataclass(frozen=True)
class _Scope:
    """The namespaces a caller may read in an org, as a statement of its entity kinds
    binds them (`_reach_scope`): `scope` None when it reads none; `org_wide` for every
    namespace of the org but those an org-wide read leaves out, which requests share
    (`namespace_ontology.readable_kind_namespaces(cached=True)`); `unverified` when a
    read the scope needed failed, which leaves some out."""

    scope: Scope | None
    org_wide: bool = False
    unverified: bool = False


@dataclass
class _Reach:
    """The caller's reach for a read of `org`'s entity kinds: `bounds`, the namespaces a
    statement is bound to, and `gate`, which decides each namespace the statement finds
    under the request's audience (`authz.row_reach` with no caller bound); `unverified`
    once a namespace it may read was left out because a read its reach needed failed."""

    org: str
    bounds: _Scope
    gate: CachedGate | None
    unverified: bool = False

    async def readable(self, names: list[str]) -> list[str]:
        """Those of `names` the gate lets the caller read, in order. A namespace the
        audience cuts is noted as cut here, where the statement found the kind in it."""
        kept = []
        for ns in names:
            if self.gate is None:
                verdict = await row_reach(self.org, ns)
            else:
                verdict = await self.gate.verdict(ns, Role.VIEWER)
            self.unverified |= verdict is None
            if verdict:
                kept.append(ns)
        return kept

    async def kind_namespaces(self, kind: str) -> tuple[tuple[str, ...], bool]:
        if self.bounds.scope is None:
            return (), False
        return await readable_kind_namespaces(
            self.org, kind, self.bounds.scope, self.readable, cached=self.bounds.org_wide
        )

    async def person_kinds(self) -> tuple[tuple[tuple[str, str], ...], bool]:
        if self.bounds.scope is None:
            return (), False
        return await readable_person_kinds(
            self.org, self.bounds.scope, self.readable, cached=self.bounds.org_wide
        )


async def _caller_reach(org: str) -> _Reach:
    """The bound caller's `_Reach` in `org`: its `_reach_scope`, read once per request
    (`request_work.memo`), so the entity kinds and the person kinds of a request share it,
    and a gate of its own."""
    memo = request_work.memo(_REACHES)
    key = _memo_key(org)
    if key not in memo:
        memo[key] = await _reach_scope(org)
    bounds: _Scope = memo[key]
    auth = current_auth()
    gate = None if auth is None else CachedGate(auth, org)
    return _Reach(org, bounds, gate, bounds.unverified)


async def _reach_scope(org: str) -> _Scope:
    """What the bound caller may read of `org`, with sign-in on or off, as if no audience
    narrowed the request: the final gate decides each namespace a statement finds under
    the audience, and notes a cut only for one that holds the kind (`_Reach.readable`).

    - a caller that reads no further than its claims and grants: the namespaces its gate
      admits of those it may read (`_member_namespaces`), and those its audience cut,
      held off the request (`reach.withheld_held`), listed;
    - a caller that reads past its claims in its own org (`context.reads_past_claims`: an
      org admin's reach, a flat `*` claim), and with sign-in off no caller: every
      namespace of the org but those an org-wide read leaves out, built for the caller
      alone (`reach.caller_only`), whose audience term would cut namespaces of no kind
      (`context.every_namespace_scope`). When the namespace label state, the restricted
      namespaces or the repositories it hides cannot be read, none, noted.

    The scope binds the namespaces the caller may read, never the org's others, so what
    it finds, and the cap it is held to, do not depend on namespaces the caller does not
    read."""
    auth = current_auth()
    if auth is not None and not (auth.org == org and reads_past_claims(auth)):
        with reach.withheld_held() as cuts:
            names, unverified = await _member_namespaces(auth, org, CachedGate(auth, org))
        listed = sorted({*names, *cuts})
        if not listed:
            return _Scope(None, unverified=unverified)
        term, params = one_of("namespace", listed, "kind_reach")
        return _Scope((f" AND {term}", params), unverified=unverified)
    try:
        with reach.caller_only(reach.current()):
            view = await every_namespace_scope(org)
    except LabelStateUnavailable:
        note_answered_unverified()
        return _Scope(None, unverified=True)
    if not view.accessible:
        # with no audience, only a hidden set that cannot be told (`["*"]`)
        return _Scope(None, unverified=True)
    return _Scope((view.where, view.params), org_wide=True)


async def _member_namespaces(auth: AuthInfo, org: str, gate: CachedGate) -> tuple[list[str], bool]:
    """The namespaces of `org` a caller that reads no further than its claims and grants
    may read, as `gate` admits them, sorted, and whether a read they need failed, which
    leaves some out: those it reads by its claim, its grants, its collections, a bot
    run's working namespaces and the branches that take their readers
    (`context.resolve_my_namespaces`, handed the collections read first), and, of those
    the gate admits past them, the ones it admits: the code namespaces anyone in the org
    reads (`directory().org_readable_code_namespaces`), the configured code entries its
    own grant names or that of the creator it reads through (a delegated token's, or a
    service account's that inherits its creator's grants,
    `service_accounts.inheriting_creator`), which a scoped or delegated token reads
    whatever its claim names, and the branches that take their readers. Every one is
    asked of `gate`, which holds the cached grant maps."""
    shares = await readable_collections(org)
    mine, unverified = await noting_failures(
        resolve_my_namespaces(org, shares=None if shares is None else list(shares))
    )
    names = set(mine)
    more = set(shares or ())
    creator = auth.creator
    if not creator:
        inherited, unread = await noting_failures(inheriting_creator(org, subject_in(auth, org)))
        creator, unverified = inherited or "", unverified or unread
    for subject in [None, *([creator] if creator else [])]:
        for ns, rank in (await gate.grants(subject)).ranks.items():
            if rank and directory().code_entry(org, ns) is not None:
                more.add(ns)
    try:
        more |= await directory().org_readable_code_namespaces(org)
    except ClassificationUnavailable:
        unverified = True
    for branches in directory().inheriting_branches(org, sorted(more)).values():
        more.update(branches)
    for ns in sorted(more - names):
        verdict = await gate.verdict(ns, Role.VIEWER)
        unverified |= verdict is None
        if verdict:
            names.add(ns)
    return sorted(names), unverified


def _memo_key(org: str) -> tuple[object, ...]:
    """The key of the caller's reads of `org`'s entity kinds in the request memo: its
    principal, the reach the request is bound to, and the org."""
    return (current_auth(), reach.current(), org)


async def _kind_readable(org: str, kinds: Iterable[str]) -> dict[str, list[str]]:
    """kind -> the namespaces that hold the kind the caller may read, by name, at most
    KIND_NAMESPACES_MAX, the cap applied after the reach (`_caller_reach`); each kind is
    read once per request (`request_work.memo`), and its notes made at every call. None,
    with no read, when no namespace is readable."""
    kinds = sorted(set(kinds))
    if nothing_readable():
        return {k: [] for k in kinds}
    memo = request_work.memo(_KIND_READS)
    key = _memo_key(org)
    missing = [k for k in kinds if (*key, k) not in memo]
    if missing:
        with repositories_read_once(), code_entries_once(), keeping_unverified():
            caller = await _caller_reach(org)

            async def read(kind: str) -> tuple[tuple[str, ...], bool, reach.Cuts]:
                with reach.cuts_seen() as cuts:
                    names, capped = await caller.kind_namespaces(kind)
                return names, capped, cuts

            got = await asyncio.gather(*(read(k) for k in missing))
        for k, (names, capped, cuts) in zip(missing, got, strict=True):
            memo[(*key, k)] = _Read(names, capped, caller.unverified, cuts)
    return {k: list(memo[(*key, k)].noted()) for k in kinds}


async def person_kinds(org: str) -> list[tuple[str, str]]:
    """(namespace, kind) of each person kind of the org in a namespace the caller may read,
    by namespace and kind, at most KIND_NAMESPACES_MAX, the cap applied after the reach
    (`_caller_reach`); read once per request, its notes made at every call. None, with no
    read, when no namespace is readable."""
    if nothing_readable():
        return []
    memo = request_work.memo(_PERSON_KINDS)
    key = _memo_key(org)
    if key not in memo:
        with repositories_read_once(), code_entries_once(), keeping_unverified():
            caller = await _caller_reach(org)
            with reach.cuts_seen() as cuts:
                kinds, capped = await caller.person_kinds()
        memo[key] = _Read(kinds, capped, caller.unverified, cuts)
    return list(memo[key].noted())


def _bounded(addresses: Sequence[str]) -> dict[str, EntityRef]:
    """Each entity address of `addresses` -> its parts, in the order first sent; another
    address is left out. ValueError past MAX_ADDRESSES."""
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"at most {MAX_ADDRESSES} entity addresses per read")
    return {a: ref for a in addresses if (ref := parse_address(a)) is not None}


async def _readable_refs(
    org: str, addresses: Sequence[str]
) -> tuple[dict[str, EntityRef], dict[str, list[str]]]:
    """Each entity address of `addresses` -> its parts (`_bounded`), and each of their
    kinds -> the namespaces holding it the caller may read. ValueError past
    MAX_ADDRESSES."""
    parsed = _bounded(addresses)
    if not parsed:
        return {}, {}
    return parsed, await _kind_readable(org, (ref.kind for ref in parsed.values()))


async def _picked(
    org: str, refs: Mapping[str, EntityRef], readable: Mapping[str, Sequence[str]]
) -> dict[str, EntityRecord]:
    """Each address of `refs` -> the record a read of it serves among its kind's
    `readable` namespaces (`_last_changed`); one with none is absent. One key read per kind."""
    held = await _records(org, readable, _keys(refs.values()))
    return {
        a: _last_changed(found)
        for a, ref in refs.items()
        if (found := held.get((ref.kind, ref.key)))
    }


async def _records(
    org: str, readable: Mapping[str, Sequence[str]], keys: Mapping[str, Iterable[str]]
) -> dict[tuple[str, str], list[EntityRecord]]:
    """(kind, key) -> the served records of each kind's `keys` in its `readable`
    namespaces, one per namespace: one key read per kind."""
    out: dict[tuple[str, str], list[EntityRecord]] = defaultdict(list)
    for kind, ks in keys.items():
        for r in await store.by_keys(
            org,
            readable.get(kind, ()),
            kind,
            list(ks),
            history_days=settings.knowledge_entity_catalog_history_days,
        ):
            out[(kind, r.key)].append(r)
    return out


def _keys(refs: Iterable[EntityRef]) -> dict[str, set[str]]:
    """kind -> the keys of `refs` of that kind."""
    out: dict[str, set[str]] = defaultdict(set)
    for ref in refs:
        out[ref.kind].add(ref.key)
    return out


async def _recent_writes(org: str, namespaces: list[str]) -> bool:
    """Whether a namespace among `namespaces` landed its identity key, as a decision does,
    within the read-your-writes window, so the alias and decision reads read with
    sequential consistency; an unread mark counts as one."""
    if not namespaces or not read_your_writes_enabled():
        return False
    try:
        landed = await namespace_write_marks.identity_keys_within(
            org, namespaces, float(settings.ch_read_your_writes_window_s)
        )
    except Exception as e:  # noqa: BLE001 — an unread mark reads sequentially, never fails
        log.debug("identity keys unread: %s", type(e).__name__)
        return True
    return bool(landed)


def _via(owner_uri: str, reason: str) -> tuple[_Via, str | None]:
    """How an alias row reaches its record, and the decision that chose it."""
    if owner_uri.startswith(DECISION_OWNER):
        return "decision", owner_uri
    return ("lookup" if reason == AliasReason.LOOKUP_FORM else "exact"), None


def _assumed_aliases(
    org: str,
    rows: list[AliasRow],
    assume: Sequence[AssumedDecision],
    namespaces: Collection[str],
) -> list[AliasRow]:
    """`rows` with each assumed decision's alias added in a readable namespace, or taken
    out when it is assumed revoked."""
    if not assume:
        return rows
    gone = {d.owner for d in assume}
    out = [r for r in rows if r.owner_uri not in gone]
    out += [
        alias
        for d in assume
        if (alias := d.alias(org)) is not None and alias.namespace in namespaces
    ]
    return out


async def _found(
    org: str,
    refs: Mapping[str, EntityRef],
    readable: Mapping[str, Sequence[str]],
    *,
    sequential: bool,
    assume: Sequence[AssumedDecision] = (),
) -> dict[str, _Found]:
    """Each canonical address of `refs` -> the records its alias rows and its own key
    reach in the readable namespaces, those a decision alias chose alone in theirs: one
    alias read and one key read per kind."""
    namespaces = sorted({ns for names in readable.values() for ns in names})
    by_key: dict[int, list[str]] = defaultdict(list)
    for a in refs:
        by_key[key(org, a)].append(a)
    with sequential_reads() if sequential else nullcontext():
        rows = await entity_alias_rows(org, list(by_key), namespaces)
    rows = _assumed_aliases(org, rows, assume, namespaces)
    found = {a: _Found(ref) for a, ref in refs.items()}
    # address -> {(namespace, target ref): (via, rule)}
    aliased: dict[str, dict[tuple[str, EntityRef], tuple[_Via, str | None]]] = defaultdict(dict)
    for row in rows:
        target = parse_address(row.canonical_address)
        if target is None or row.namespace not in readable.get(target.kind, ()):
            continue
        how = _via(row.owner_uri, row.reason)
        spot = (row.namespace, target)
        for a in by_key.get(row.alias_key, ()):
            if a != row.alias_address:  # another address of the same key
                continue
            found[a].aliased = True
            had = aliased[a].get(spot)
            if had is None or _VIA_RANK[how[0]] > _VIA_RANK[had[0]]:
                aliased[a][spot] = how
    # Every namespace of a target's kind is read for its key; a record an alias row did
    # not name is left below.
    held = await _records(
        org,
        readable,
        _keys([*refs.values(), *(t for spots in aliased.values() for _ns, t in spots)]),
    )
    for a, f in found.items():
        for r in held.get((f.ref.kind, f.ref.key), ()):
            f.by_ns.setdefault(r.namespace, {})[r.address] = _Target(r, "exact")
        for (ns, t), (via, rule) in aliased[a].items():
            for r in held.get((t.kind, t.key), ()):
                if r.namespace != ns:
                    continue
                targets = f.by_ns.setdefault(ns, {})
                was = targets.get(r.address)
                if was is None or _VIA_RANK[via] > _VIA_RANK[was.via]:
                    targets[r.address] = _Target(r, via, rule)
        for ns, targets in f.by_ns.items():
            chosen = {at: t for at, t in targets.items() if t.via == "decision"}
            if chosen:  # a decision answers for its namespace
                f.by_ns[ns] = chosen
    return found


async def decisions_between(
    org: str,
    groups: Mapping[str, Sequence[tuple[str, Sequence[str]]]],
    *,
    sequential: bool = False,
) -> list[list[PairRow]] | None:
    """The unrevoked decisions between the ends of `groups`, kind -> its groups, each a
    namespace and the addresses whose decisions there are asked: a list per kind in kind
    order, one `decisions_among` read each, run side by side until one fails, with the row
    reads' sequential consistency when `sequential`. None before every replica can hold a
    decision."""
    if not groups:
        return []
    if not await fleet_at_cached(ENTITY_PAIRS_MIGRATION):
        return None
    with sequential_reads() if sequential else nullcontext():
        return await gather_or_cancel(
            *(entity_pairs.decisions_among(org, k, groups[k]) for k in sorted(groups))
        )


async def _decide(
    org: str,
    found: Mapping[str, _Found],
    *,
    sequential: bool,
    assume: Sequence[AssumedDecision] = (),
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Apply the decisions in force between the records an address reached in one
    namespace, with the assumed ones added or taken out: a `same` keeps its `keep` record
    alone of the two, naming the decision as the rule. Answers the `different` pairs by
    (namespace, kind). Per kind, one `decisions_between` read of the records each address
    reached in a namespace, none before every replica can hold a decision."""
    wanted: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for f in found.values():
        for ns, targets in f.by_ns.items():
            if len(targets) > 1:
                wanted[f.ref.kind].append((ns, sorted(targets)))
    read = await decisions_between(org, wanted, sequential=sequential)
    if read is None:
        return {}
    gone = {d.row.decision_id for d in assume}
    rows = [d for part in read for d in part if d.decision_id not in gone]
    rows += [d.row for d in assume if not d.revoked and d.row.kind in wanted]
    same: dict[tuple[str, str], list[PairRow]] = defaultdict(list)
    differents: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for d in rows:
        if d.state == "same" and d.keep in d.ends:
            same[(d.namespace, d.kind)].append(d)
        elif d.state == "different":
            differents[(d.namespace, d.kind)].add(d.ends)
    for decisions in same.values():
        decisions.sort(key=lambda d: (d.decided_at or datetime.min, d.decision_id))
    for f in found.values():
        for ns, targets in f.by_ns.items():
            for d in same.get((ns, f.ref.kind), ()):
                if d.left in targets and d.right in targets:
                    targets.pop(d.right if d.keep == d.left else d.left)
                    targets[d.keep] = replace(targets[d.keep], rule=f"decision:{d.decision_id}")
    return differents


def _holds_under_one_key(org: str, value: str, records: Sequence[EntityRecord]) -> bool:
    """Whether every record holds `value` under one match key name: two records holding
    it under different keys are not one identity."""
    common: set[str] | None = None
    for r in records:
        names = {m.partition(":")[0] for m in r.match_keys}
        held = {n for n in names if keyed_hash.match_key(org, n, value) in r.match_keys}
        common = held if common is None else common & held
        if not common:
            return False
    return bool(common)


async def _joins(
    org: str,
    found: Mapping[str, _Found],
    differents: Mapping[tuple[str, str], set[tuple[str, str]]],
) -> set[str]:
    """The addresses whose records, every one a lookup holder of its value in one
    namespace, are one identity: `verified_join` holds for them, and each holds the value
    under the same match key. None while the entity hash key cannot be loaded, noted
    `entity_key_unavailable`: the holders stay a tie."""
    candidates: dict[str, list[EntityRecord]] = {}
    for a, f in found.items():
        if len(f.by_ns) != 1:
            continue
        [(ns, targets)] = f.by_ns.items()
        records = [t.record for t in targets.values()]
        if (
            len(records) > 1
            and all(t.via == "lookup" for t in targets.values())
            and verified_join(records, differents.get((ns, f.ref.kind), set()))
        ):
            candidates[a] = records
    if not candidates:
        return set()
    try:
        await entity_key.ensure()
    except keyed_hash.EntityKeyUnavailable:
        degradations.partial("identity", "entity_key_unavailable")
        return set()
    return {
        a
        for a, records in candidates.items()
        if _holds_under_one_key(org, found[a].ref.key, records)
    }


def _tied(by_ns: Mapping[str, Collection[str]], rule: str | None = None) -> Resolution:
    """Each record address of `by_ns` (namespace -> addresses) as a lead, by namespace
    then address, each address once."""
    ordered = list(dict.fromkeys(at for ns in sorted(by_ns) for at in sorted(by_ns[ns])))
    if len(ordered) > TARGETS_MAX:
        degradations.partial("identity", "entity_targets_capped")
    return Resolution(tuple(ordered[:TARGETS_MAX]), "lead", "tied", rule)


def _strong(t: _Target, rule: str | None) -> Resolution:
    return Resolution(
        (t.record.address,), "strong", "verified" if t.via == "lookup" else "exact", rule
    )


async def _contexts(
    org: str,
    links: Sequence[MentionRef],
    fields: Mapping[str, str],
) -> dict[tuple[str, str], Mapping[str, str]]:
    """(owner namespace, owner uri) of each of `links` whose address's tie rule names a
    context (`fields`, address -> attribute) -> its facets of those attributes: one read,
    none when no tie needs a context."""
    owners = sorted(
        {
            (link.owner_namespace, link.owner_uri)
            for link in links
            if link.address in fields and link.owner_namespace and link.owner_uri
        }
    )
    if not owners:
        return {}
    return dict(await context_facets(org, owners, sorted(set(fields.values()))))


async def _break_ties(
    org: str,
    found: Mapping[str, _Found],
    ties: Collection[str],
    links: Sequence[MentionRef],
    given: Mapping[str, str] | None,
) -> dict[tuple[str, str, str], Resolution]:
    """(address, owner namespace, owner uri) of each link to a tied address -> the
    record its namespace's tie rule picks, `strong`, or the tie: the leads the rule keeps
    of the records the caller reaches there, all of them when the kind has no spec there.
    The tie's context is `given`, else the owner's facet the rule names, read once for
    every tied link."""
    kinds = await _specs(org, (ns for a in ties for ns in found[a].by_ns))
    specs: dict[str, EntitySpec] = {}
    for a in ties:
        [ns] = found[a].by_ns
        if (spec := kinds[ns].get(found[a].ref.kind)) is not None:
            specs[a] = spec
    fields = {a: c for a, spec in specs.items() if (c := spec.tie_rule.context) is not None}
    facets = {} if given is not None else await _contexts(org, links, fields)
    picked: dict[tuple[str, str | None], Resolution] = {}
    out: dict[tuple[str, str, str], Resolution] = {}
    for link in links:
        a = link.address
        if a not in ties:
            continue
        owner = (link.owner_namespace, link.owner_uri)
        context = given if given is not None else facets.get(owner, {})
        field = fields.get(a)
        spot = (a, context.get(field) if field is not None else None)
        if spot not in picked:
            [(ns, targets)] = found[a].by_ns.items()
            spec = specs.get(a)
            if spec is None:
                picked[spot] = _tied(found[a].by_ns)
            else:
                pick = tie_break([t.record for t in targets.values()], spec, context)
                picked[spot] = (
                    _strong(targets[pick.chosen.address], pick.rule)
                    if pick.chosen is not None
                    else _tied({ns: [r.address for r in pick.leads]}, pick.rule)
                )
        out[(a, *owner)] = picked[spot]
    return out


async def _suggested(
    org: str,
    found: Mapping[str, _Found],
    names: Sequence[str],
    readable: Mapping[str, Sequence[str]],
    assume: Sequence[AssumedDecision] = (),
) -> set[str]:
    """Those of the name-only addresses `names` an open suggestion names in a readable
    namespace, the assumed decisions' suggestion rows read as their commits leave them:
    one read, none before every replica can hold a suggestion."""
    if not names or not await fleet_at_cached(ENTITY_PAIRS_MIGRATION):
        return set()
    kinds = sorted({found[a].ref.kind for a in names})
    nss = sorted({ns for k in kinds for ns in readable.get(k, ())})
    settled = [d.suggestion for d in assume if d.suggestion is not None]
    out = await entity_pairs.open_suggestion_forms(
        org, nss, kinds, names, skip=[(s.namespace, s.kind, s.left, s.right) for s in settled]
    )
    for d in assume:
        if d.opens and d.row.namespace in readable.get(d.row.kind, ()):
            out.update(a for a in d.row.ends if a in names)
    return out


async def holders(org: str, addresses: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Each of the entity `addresses` -> the namespaces, sorted, with a live record its
    alias rows or its own key reach; an address no live record answers is absent. No
    reach filter: the link target check calls it with no caller, and its answer never
    reaches one. Every namespace of each kind is read, with no cut
    (`namespace_ontology.kind_namespace_pages`): one alias read and one key read per page
    of the kind's namespaces and MAX_ADDRESSES of its addresses."""
    canon = {a: address_of(ref.kind, ref.key) for a in addresses if (ref := parse_address(a))}
    refs = {c: ref for c in canon.values() if (ref := parse_address(c)) is not None}
    by_kind: dict[str, list[str]] = defaultdict(list)
    for a in sorted(refs):
        by_kind[refs[a].kind].append(a)
    live: dict[str, set[str]] = defaultdict(set)
    for kind, held in sorted(by_kind.items()):
        async for page in kind_namespace_pages(org, kind):
            for part in batched(held, MAX_ADDRESSES):
                reached = await _found(
                    org, {a: refs[a] for a in part}, {kind: page}, sequential=False
                )
                for a, f in reached.items():
                    live[a].update(
                        ns
                        for ns, ts in f.by_ns.items()
                        if any(t.record.state == "live" for t in ts.values())
                    )
    return {a: tuple(sorted(live[c])) for a, c in canon.items() if live.get(c)}


async def resolve_links(org: str, links: Sequence[MentionRef]) -> list[Resolution]:
    """The resolution of each of `links`, aligned with them
    (docs/architecture/entity-identity.md#resolving-a-mention):

    1. a decision alias of the address answers alone in its namespace, `exact`, its rule
       `decision:<id>`; a declared alias or the record key gives `exact`; a lookup alias,
       a record holding the value as a verified key, gives `verified`;
    2. a `same` decision between two records reached keeps its `keep` record;
    3. lookup holders in one namespace that `verified_join` admits, holding the value
       under one match key, are each `strong`, `verified`;
    4. several records in one namespace go to the kind's tie rule, its context the
       mentioning item's facet the rule names: a pick is `strong`, else each record the
       rule keeps is a lead (`tied`), its rule the rules that removed the others;
       records in several namespaces always tie, every one a lead;
    5. an address no alias or record answers is a name-only mention: `suggested` when an
       open suggestion names it in a readable namespace, else `unresolved`.

    Each link counts once in `loom.entity.resolution`. One alias read, one key read and
    one decision read per kind, one context read and one suggestion read per
    MAX_ADDRESSES distinct addresses."""
    return _counted(await _resolve_links(org, links, None))


async def preview_links(
    org: str, links: Sequence[MentionRef], change: AssumedDecision
) -> list[tuple[Resolution, Resolution]]:
    """Each of `links` resolved now and as if `change` were written or revoked, the dry
    run of `entity.decide`: the code that answers the read after the commit answers the
    preview. The two resolutions read at once, and neither counts in
    `loom.entity.resolution`, which counts served links."""
    now, then = await asyncio.gather(
        _resolve_links(org, links, None), _resolve_links(org, links, None, (change,))
    )
    return list(zip(now, then, strict=True))


def _counted(answers: list[Resolution]) -> list[Resolution]:
    for outcome, n in Counter(got.outcome for got in answers).items():
        metrics.record_entity_resolution(outcome, n)
    return answers


async def _resolve_links(
    org: str,
    links: Sequence[MentionRef],
    given: Mapping[str, str] | None,
    assume: Sequence[AssumedDecision] = (),
) -> list[Resolution]:
    canon: dict[str, str] = {}  # link address -> its canonical form
    refs: dict[str, EntityRef] = {}
    for link in links:
        ref = parse_address(link.address)
        if ref is not None:
            canon[link.address] = address_of(ref.kind, ref.key)
            refs[canon[link.address]] = ref
    out: dict[tuple[str, str, str], Resolution] = {}
    if refs:
        readable = await _kind_readable(org, (ref.kind for ref in refs.values()))
        namespaces = sorted({ns for names in readable.values() for ns in names})
        sequential = await _recent_writes(org, namespaces)
        for part in batched(sorted(refs), MAX_ADDRESSES):
            mine = set(part)
            part_links = [
                MentionRef(canon[link.address], link.owner_namespace, link.owner_uri)
                for link in links
                if canon.get(link.address) in mine
            ]
            out |= await _resolve_part(
                org,
                {a: refs[a] for a in part},
                part_links,
                readable,
                sequential=sequential,
                given=given,
                assume=assume,
            )
    answers = []
    for link in links:
        a = canon.get(link.address)
        answers.append(UNRESOLVED if a is None else out[(a, link.owner_namespace, link.owner_uri)])
    return answers


async def _resolve_part(
    org: str,
    refs: Mapping[str, EntityRef],
    links: Sequence[MentionRef],
    readable: Mapping[str, Sequence[str]],
    *,
    sequential: bool,
    given: Mapping[str, str] | None,
    assume: Sequence[AssumedDecision] = (),
) -> dict[tuple[str, str, str], Resolution]:
    """`resolve_links` of at most MAX_ADDRESSES canonical addresses: (address, owner
    namespace, owner uri) of each of `links` -> its resolution."""
    found = await _found(org, refs, readable, sequential=sequential, assume=assume)
    differents = await _decide(org, found, sequential=sequential, assume=assume)
    joins = await _joins(org, found, differents)
    settled: dict[str, Resolution] = {}
    ties: set[str] = set()
    names: list[str] = []
    for a, f in found.items():
        targets = next(iter(f.by_ns.values()), {})
        if not f.by_ns:
            settled[a] = UNRESOLVED
            if not f.aliased:
                names.append(a)
        elif len(f.by_ns) > 1:
            settled[a] = _tied(f.by_ns)
        elif a in joins:
            settled[a] = Resolution(tuple(sorted(targets)), "strong", "verified")
        elif len(targets) == 1:
            [t] = targets.values()
            settled[a] = _strong(t, t.rule)
        else:
            ties.add(a)
    for a in await _suggested(org, found, names, readable, assume):
        settled[a] = SUGGESTED
    out = {
        (link.address, link.owner_namespace, link.owner_uri): settled[link.address]
        for link in links
        if link.address in settled
    }
    if ties:
        out |= await _break_ties(org, found, ties, links, given)
    return out


async def resolve(
    org: str, addresses: Sequence[str], context: Mapping[str, str] | None = None
) -> dict[str, Resolution]:
    """`resolve_links` of addresses no item mentions, each entity address among
    `addresses` -> its resolution, a tie broken on `context` as given (none read);
    another address is absent from the answer. ValueError past MAX_ADDRESSES."""
    wanted = list(_bounded(addresses))
    got = _counted(await _resolve_links(org, [MentionRef(a) for a in wanted], context or {}))
    return dict(zip(wanted, got, strict=True))


def _last_changed(found: Iterable[EntityRecord]) -> EntityRecord:
    """Of the readable records of one address, the one a read serves: the one last
    changed, by namespace on a tie."""
    return max(found, key=lambda r: (r.last_seen, r.namespace))


@dataclass(frozen=True, slots=True)
class Served:
    """The record a read of an address serves, and the live call its kind binds in the
    record's namespace."""

    record: EntityRecord
    live: LiveCall | None


async def served_records(org: str, addresses: Sequence[str]) -> dict[str, Served]:
    """Each entity address of `addresses` -> the record a read of it serves the caller:
    of its records in the namespaces of its kind the caller may read, the one last
    changed (`_last_changed`), with its live call. An address with no readable record is
    absent. One key read per kind, and each serving namespace's specs from the namespace
    cache. ValueError past MAX_ADDRESSES."""
    parsed, readable = await _readable_refs(org, addresses)
    picked = await _picked(org, parsed, readable)
    specs = await _specs(org, (r.namespace for r in picked.values()))
    return {a: Served(r, _call(specs, r)) for a, r in picked.items()}


async def describe_served(org: str, served: Served) -> RecordView:
    """The record `served` holds as a fetch serves it, with the records joined to it and
    its kind's live call."""
    r = served.record
    joined = await _joined(org, [r])
    return RecordView(
        address=r.address,
        kind=r.kind,
        key=r.key,
        namespace=r.namespace,
        names=r.names,
        partition=r.partition,
        attributes=r.attributes,
        state=cast(RecordState, r.state),
        retired_at=r.retired_at,
        origin=r.origin,
        joined=joined.get((r.namespace, r.key), ()),
        first_seen=r.first_seen,
        last_seen=r.last_seen,
        live=served.live,
    )


async def live_calls(org: str, addresses: Sequence[str]) -> dict[str, LiveCall]:
    """Each entity address of `addresses` -> the live call `served_records` carries for
    it: that of the record it serves, where the kind of that record's namespace binds
    one. An address with no readable record, or whose record's kind binds none, is
    absent. Each kind's specs are read from the namespace cache, and the key read is made
    only for the addresses of a kind a readable namespace binds a live call to: one per
    kind. ValueError past MAX_ADDRESSES."""
    parsed, readable = await _readable_refs(org, addresses)
    specs = await _specs(org, (ns for names in readable.values() for ns in names))
    bound = {
        a: ref
        for a, ref in parsed.items()
        if any(_binding(specs[ns], ref.kind) for ns in readable[ref.kind])
    }
    picked = await _picked(org, bound, readable)
    return {a: call for a, r in picked.items() if (call := _call(specs, r)) is not None}


async def _specs(org: str, namespaces: Iterable[str]) -> dict[str, Mapping[str, EntitySpec]]:
    """namespace -> its entity kinds, each from the namespace cache."""
    nss = sorted(set(namespaces))
    loaded = await asyncio.gather(*(load_entity_kinds(org, ns) for ns in nss))
    return dict(zip(nss, loaded, strict=True))


def _binding(kinds: Mapping[str, EntitySpec], kind: str) -> LiveBinding | None:
    spec = kinds.get(kind)
    return spec.live if spec is not None else None


def _call(specs: Mapping[str, Mapping[str, EntitySpec]], r: EntityRecord) -> LiveCall | None:
    """The live call of `r`, where its kind binds one in its namespace."""
    binding = _binding(specs[r.namespace], r.kind)
    return live_call(binding, r.key) if binding is not None else None


async def _decided_joins(
    org: str, kind: str, group: Sequence[EntityRecord]
) -> tuple[dict[tuple[str, str], set[str]], dict[tuple[str, str], set[str]]]:
    """(namespace, address) of each of `group` -> the records a `same` decision in force
    joins it to that the record read still serves (one retired past the window or removed
    is none), and those a `different` keeps apart from it: one decision read per
    namespace of `group`, and one key read of the partners outside `group`, none before
    every replica can hold a decision. A decision names its two ends only, so one `same`
    on (A, B) and another on (B, C) never join A to C."""
    same: dict[tuple[str, str], set[str]] = defaultdict(set)
    different: dict[tuple[str, str], set[str]] = defaultdict(set)
    if not await fleet_at_cached(ENTITY_PAIRS_MIGRATION):
        return same, different
    ends: dict[str, list[str]] = defaultdict(list)
    for r in group:
        ends[r.namespace].append(r.address)
    with sequential_reads() if await _recent_writes(org, sorted(ends)) else nullcontext():
        rows = await entity_pairs.record_decisions_naming(org, kind, ends)
    for d in rows:
        held = same if d.state == "same" else different
        held[(d.namespace, d.left)].add(d.right)
        held[(d.namespace, d.right)].add(d.left)
    served = {(r.namespace, r.address) for r in group}
    partners = {(ns, a) for (ns, _), held in same.items() for a in held} - served
    keys = sorted({ref.key for _, a in partners if (ref := parse_address(a)) is not None})
    if keys:
        found = await store.by_keys(
            org,
            sorted({ns for ns, _ in partners}),
            kind,
            keys,
            history_days=settings.knowledge_entity_catalog_history_days,
        )
        served |= {(r.namespace, r.address) for r in found}
    kept = {spot: {a for a in held if (spot[0], a) in served} for spot, held in same.items()}
    return kept, different


async def _joined(
    org: str, records: Sequence[EntityRecord]
) -> dict[tuple[str, str], tuple[str, ...]]:
    """(namespace, key) of each of `records` -> the addresses of the other records of its
    namespace and kind that hold one of its match keys or that a `same` decision in force
    joins it to, less those a `different` keeps apart, the first JOINED_MAX by address:
    one holder read per kind, binding the namespaces of its records, and one decision read
    per namespace of them (`_decided_joins`). The holder read serves the first
    JOINED_MAX + 1 holders of each match key in each namespace, the record itself among
    them at most once, so it holds every record's first JOINED_MAX others whatever the
    other keys' holders number. The caller read the records, so their namespaces are
    readable."""
    groups: dict[str, list[EntityRecord]] = defaultdict(list)
    for r in records:
        groups[r.kind].append(r)
    out: dict[tuple[str, str], tuple[str, ...]] = {}
    for kind, group in groups.items():
        keyed = [r for r in group if r.match_keys]
        holders = (
            await store.by_match_keys(
                org,
                sorted({r.namespace for r in keyed}),
                kind,
                sorted({m for r in keyed for m in r.match_keys}),
                history_days=settings.knowledge_entity_catalog_history_days,
                limit=JOINED_MAX + 1,
            )
            if keyed
            else {}
        )
        same, different = await _decided_joins(org, kind, group)
        for r in group:
            spot = (r.namespace, r.address)
            others = {
                h.address
                for m in r.match_keys
                for h in holders.get((r.namespace, m), ())
                if h.key != r.key
            }
            others = (others | same.get(spot, set())) - different.get(spot, set())
            out[(r.namespace, r.key)] = tuple(sorted(others)[:JOINED_MAX])
    return out


async def joined(org: str, addresses: Sequence[str]) -> dict[str, list[str]]:
    """Per entity address, the records joined to the records it names: the other records
    of the same namespace and kind holding one of its match keys or joined to it by a
    `same` decision in force, less those a `different` keeps apart. One hop only; an
    address with no readable record maps to []."""
    parsed = _bounded(addresses)
    if not parsed:
        return {}
    readable = await _kind_readable(org, (ref.kind for ref in parsed.values()))
    held = await _records(org, readable, _keys(parsed.values()))
    links = await _joined(org, [r for found in held.values() for r in found])
    return {
        a: sorted(
            {
                j
                for r in held.get((ref.kind, ref.key), ())
                for j in links.get((r.namespace, r.key), ())
            }
        )
        for a, ref in parsed.items()
    }
