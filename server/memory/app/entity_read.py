"""The entity records' read API: resolve the entity addresses links name to records,
describe one record, and list the records joined to one by a verified key
(docs/architecture/entity-identity.md#resolving-a-mention).

Every read binds only the namespaces of the address's kind that the caller may read
(`authz.row_reach`, viewer): a record, alias, decision or suggestion row outside them is
never read or counted, and one whose grant cannot be verified is left out and noted
(`identity: entity_reach_unverified`). A record that cannot be read answers as missing.
The caller is the auth bound to the running call (`server.auth.context.current_auth_var`):
an op's caller, or the principal a worker binds before it resolves for that principal.
With none bound while sign-in is on, nothing is readable, so a pass that forgot to bind
its principal resolves nothing; with sign-in off, every namespace of the kind is.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import batched
from typing import Final, Literal

from server.auth.authz import readable_among
from server.auth.context import current_auth
from server.auth.machines import fleet_at_cached
from server.core import keyed_hash, namespace_write_marks
from server.core.ch import sequential_reads
from server.identity.app.namespace_ontology import kind_namespaces, load_entity_kinds
from server.knowledge.app.entity_link_reads import context_facets, entity_alias_rows
from server.knowledge.domain.addresses import EntityRef, key
from server.knowledge.domain.item_links import AliasReason
from server.memory.app import entity_key
from server.memory.domain.entity_kinds import (
    DECISION_OWNER,
    ENTITY_PAIRS_MIGRATION,
    EntityRecord,
    EntitySpec,
    address_of,
    parse_address,
    tie_break,
    verified_join,
)
from server.memory.domain.entity_suggest import PairRow
from server.memory.store import entity_pairs
from server.memory.store import entity_records as store
from server.memory.store.sql import read_your_writes_enabled
from server.observability import degradations, metrics
from server.settings import settings

log = logging.getLogger("server.memory.app.entity_read")

MAX_ADDRESSES: Final = 500  # not a setting: one resolve call's addresses; callers batch
TARGETS_MAX: Final = 10  # not a setting: the tied records one resolution names
JOINED_MAX: Final = 8  # not a setting: the records one record lists as joined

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
    # what chose the target: context:<attribute>, recency:<seconds> or decision:<id>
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


def node_state(resolution: Resolution) -> Literal["live", "unresolved"]:
    """The state an entity end shows: `live` when one record or a verified join answers
    it strongly, `unresolved` otherwise. Every link read takes an entity node's state
    from here, so the graph and a fetch never show two states for one link."""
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
    state: str
    retired_at: datetime | None
    origin: str
    joined: tuple[str, ...]


async def _readable(org: str, namespaces: Iterable[str]) -> list[str]:
    """The namespaces among `namespaces` the caller may read, by name; none when no
    caller is bound while sign-in is on. One whose grant could not be verified is left
    out and noted, naming no namespace."""
    if current_auth() is None and settings.auth_actually_required():
        return []
    return await readable_among(org, namespaces, unverified="entity_reach_unverified")


async def _kind_readable(org: str, kinds: Iterable[str]) -> dict[str, list[str]]:
    """kind -> the readable namespaces that hold the kind."""
    kinds = sorted(set(kinds))
    held = await asyncio.gather(*(kind_namespaces(org, k) for k in kinds))
    readable = set(await _readable(org, {ns for names in held for ns in names}))
    return {k: [ns for ns in names if ns in readable] for k, names in zip(kinds, held, strict=True)}


def _parsed(addresses: Iterable[str]) -> dict[str, EntityRef]:
    return {a: ref for a in addresses if (ref := parse_address(a)) is not None}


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


async def _found(
    org: str,
    refs: Mapping[str, EntityRef],
    readable: Mapping[str, Sequence[str]],
    *,
    sequential: bool,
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


async def _decide(
    org: str, found: Mapping[str, _Found], *, sequential: bool
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Apply the decisions in force between the records an address reached in one
    namespace: a `same` keeps its `keep` record alone of the two, naming the decision as
    the rule. Answers the `different` pairs by (namespace, kind). Per kind, one read per
    form field's worth of the records each address reached in a namespace, none before
    every replica can hold a decision."""
    wanted: dict[str, list[tuple[str, list[str]]]] = defaultdict(list)
    for f in found.values():
        for ns, targets in f.by_ns.items():
            if len(targets) > 1:
                wanted[f.ref.kind].append((ns, sorted(targets)))
    if not wanted or not await fleet_at_cached(ENTITY_PAIRS_MIGRATION):
        return {}
    with sequential_reads() if sequential else nullcontext():
        read = await asyncio.gather(
            *(entity_pairs.decisions_among(org, k, groups) for k, groups in wanted.items())
        )
    same: dict[tuple[str, str], list[PairRow]] = defaultdict(list)
    differents: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for rows in read:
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


def _tied(by_ns: Mapping[str, Mapping[str, _Target]]) -> Resolution:
    """Every record reached as a lead, by namespace then address, each address once."""
    ordered = list(dict.fromkeys(at for ns in sorted(by_ns) for at in sorted(by_ns[ns])))
    if len(ordered) > TARGETS_MAX:
        degradations.partial("identity", "entity_targets_capped")
    return Resolution(tuple(ordered[:TARGETS_MAX]), "lead", "tied")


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
    record its namespace's tie rule picks, `strong`, or the tie: the tie's context is
    `given`, else the owner's facet the rule names, read once for every tied link."""
    nss = sorted({ns for a in ties for ns in found[a].by_ns})
    loaded = await asyncio.gather(*(load_entity_kinds(org, ns) for ns in nss))
    kinds = dict(zip(nss, loaded, strict=True))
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
            [targets] = found[a].by_ns.values()
            spec = specs.get(a)
            pick = (
                tie_break([t.record for t in targets.values()], spec, context)
                if spec is not None
                else None
            )
            picked[spot] = (
                _strong(targets[pick.chosen.address], pick.rule)
                if pick is not None and pick.chosen is not None
                else _tied(found[a].by_ns)
            )
        out[(a, *owner)] = picked[spot]
    return out


async def _suggested(
    org: str,
    found: Mapping[str, _Found],
    names: Sequence[str],
    readable: Mapping[str, Sequence[str]],
) -> set[str]:
    """Those of the name-only addresses `names` an open suggestion names in a readable
    namespace: one read, none before every replica can hold a suggestion."""
    if not names or not await fleet_at_cached(ENTITY_PAIRS_MIGRATION):
        return set()
    kinds = sorted({found[a].ref.kind for a in names})
    nss = sorted({ns for k in kinds for ns in readable.get(k, ())})
    return set(await entity_pairs.open_suggestion_forms(org, nss, kinds, names))


async def holders(org: str, addresses: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Each of the entity `addresses` -> the namespaces, sorted, with a live record its
    alias rows or its own key reach; an address no live record answers is absent. No
    reach filter: the link target check calls it with no caller, and its answer never
    reaches one. One alias read and one key read per kind and MAX_ADDRESSES addresses."""
    canon = {a: address_of(ref.kind, ref.key) for a in addresses if (ref := parse_address(a))}
    refs = {c: ref for c in canon.values() if (ref := parse_address(c)) is not None}
    if not refs:
        return {}
    kinds = sorted({ref.kind for ref in refs.values()})
    held = await asyncio.gather(*(kind_namespaces(org, k) for k in kinds))
    every = dict(zip(kinds, held, strict=True))
    found: dict[str, tuple[str, ...]] = {}
    for part in batched(sorted(refs), MAX_ADDRESSES):
        reached = await _found(org, {a: refs[a] for a in part}, every, sequential=False)
        for a, f in reached.items():
            live = [
                ns
                for ns, ts in f.by_ns.items()
                if any(t.record.state == "live" for t in ts.values())
            ]
            if live:
                found[a] = tuple(sorted(live))
    return {a: found[c] for a, c in canon.items() if c in found}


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
       mentioning item's facet the rule names: a pick is `strong`, else each is a lead
       (`tied`); records in several namespaces always tie;
    5. an address no alias or record answers is a name-only mention: `suggested` when an
       open suggestion names it in a readable namespace, else `unresolved`.

    Each link counts once in `loom.entity.resolution`. One alias read, one key read and
    one decision read per kind, one context read and one suggestion read per
    MAX_ADDRESSES distinct addresses."""
    return await _resolve_links(org, links, None)


async def _resolve_links(
    org: str, links: Sequence[MentionRef], given: Mapping[str, str] | None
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
            )
    answers = []
    for link in links:
        a = canon.get(link.address)
        got = UNRESOLVED if a is None else out[(a, link.owner_namespace, link.owner_uri)]
        metrics.record_entity_resolution(got.outcome)
        answers.append(got)
    return answers


async def _resolve_part(
    org: str,
    refs: Mapping[str, EntityRef],
    links: Sequence[MentionRef],
    readable: Mapping[str, Sequence[str]],
    *,
    sequential: bool,
    given: Mapping[str, str] | None,
) -> dict[tuple[str, str, str], Resolution]:
    """`resolve_links` of at most MAX_ADDRESSES canonical addresses: (address, owner
    namespace, owner uri) of each of `links` -> its resolution."""
    found = await _found(org, refs, readable, sequential=sequential)
    differents = await _decide(org, found, sequential=sequential)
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
    for a in await _suggested(org, found, names, readable):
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
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"resolve takes at most {MAX_ADDRESSES} addresses")
    wanted = [a for a in dict.fromkeys(addresses) if parse_address(a) is not None]
    got = await _resolve_links(org, [MentionRef(a) for a in wanted], context or {})
    return dict(zip(wanted, got, strict=True))


async def describe(org: str, address: str, *, namespace: str | None = None) -> RecordView | None:
    """The record at `address` the caller may read: the one in `namespace` when given,
    else the one last changed among the namespaces of its kind. None when there is none
    or it cannot be read, which the caller answers as missing."""
    ref = parse_address(address)
    if ref is None:
        return None
    held = [ns for ns in await kind_namespaces(org, ref.kind) if namespace in (None, ns)]
    readable = {ref.kind: await _readable(org, held)}
    found = (await _records(org, readable, _keys([ref]))).get((ref.kind, ref.key))
    if not found:
        return None
    r = max(found, key=lambda r: (r.last_seen, r.namespace))
    joined = await _joined(org, [r])
    return RecordView(
        address=r.address,
        kind=r.kind,
        key=r.key,
        namespace=r.namespace,
        names=r.names,
        partition=r.partition,
        attributes=r.attributes,
        state=r.state,
        retired_at=r.retired_at,
        origin=r.origin,
        joined=joined.get((r.namespace, r.key), ()),
    )


async def _joined(
    org: str, records: Sequence[EntityRecord]
) -> dict[tuple[str, str], tuple[str, ...]]:
    """(namespace, key) of each of `records` -> the addresses of the other records of its
    namespace and kind that hold one of its match keys, the first JOINED_MAX by key: one
    read per kind, binding the namespaces of its records. The read serves the first
    JOINED_MAX + 1 holders of each match key in each namespace, the record itself among
    them at most once, so it holds every record's first JOINED_MAX others whatever the
    other keys' holders number. The caller read the records, so their namespaces are
    readable."""
    groups: dict[str, list[EntityRecord]] = defaultdict(list)
    for r in records:
        if r.match_keys:
            groups[r.kind].append(r)
    out: dict[tuple[str, str], tuple[str, ...]] = {}
    for kind, group in groups.items():
        holders = await store.by_match_keys(
            org,
            sorted({r.namespace for r in group}),
            kind,
            sorted({m for r in group for m in r.match_keys}),
            history_days=settings.knowledge_entity_catalog_history_days,
            limit=JOINED_MAX + 1,
        )
        for r in group:
            others = {
                h.address
                for m in r.match_keys
                for h in holders.get((r.namespace, m), ())
                if h.key != r.key
            }
            out[(r.namespace, r.key)] = tuple(sorted(others)[:JOINED_MAX])
    return out


async def joined(org: str, addresses: Sequence[str]) -> dict[str, list[str]]:
    """Per entity address, the records joined to the records it names by a verified
    key: the other records of the same namespace and kind holding one of its match keys.
    One hop only; an address with no readable record maps to []."""
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"joined takes at most {MAX_ADDRESSES} addresses")
    parsed = _parsed(addresses)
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
