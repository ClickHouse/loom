"""The entity records' read API: resolve entity addresses to records, describe one
record, and list the records joined to one by a verified key
(docs/architecture/entity-identity.md#resolving-an-entity-address).

Every read binds only the namespaces of the address's kind that the caller may read
(`authz.row_reach`, viewer): a record or alias row outside them is never read or counted,
and one whose grant cannot be verified is left out and noted
(`identity: entity_reach_unverified`). A record that cannot be read answers as missing.
The caller is the auth bound to the running call (`server.auth.context.current_auth_var`):
an op's caller, or the principal a worker binds before it resolves for that principal.
With none bound while sign-in is on, nothing is readable, so a pass that forgot to bind
its principal resolves nothing; with sign-in off, every namespace of the kind is.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from server.auth.authz import readable_among
from server.auth.context import current_auth
from server.identity.app.namespace_ontology import kind_namespaces
from server.knowledge.app.entity_link_reads import entity_alias_rows
from server.knowledge.domain.addresses import EntityRef, canonical, key
from server.knowledge.domain.item_links import AliasReason
from server.memory.domain.entity_kinds import EntityRecord, parse_address
from server.memory.store import entity_records as store
from server.observability import degradations
from server.settings import settings

MAX_ADDRESSES: Final = 500  # not a setting: one resolve call's addresses; callers batch
TARGETS_MAX: Final = 10  # not a setting: the tied records one resolution names
JOINED_MAX: Final = 8  # not a setting: the records one record lists as joined

Outcome = Literal["exact", "verified", "suggested", "tied", "unresolved"]


@dataclass(frozen=True)
class Resolution:
    # canonical record addresses, at most TARGETS_MAX: the first by address of a tie
    # past it, noted `identity: entity_targets_capped`; a key two namespaces hold ties,
    # its address named once
    targets: tuple[str, ...]
    strength: Literal["strong", "lead"] | None
    outcome: Outcome
    rule: str | None = None


UNRESOLVED: Final = Resolution((), None, "unresolved")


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


async def resolve(org: str, addresses: Sequence[str]) -> dict[str, Resolution]:
    """Each entity address among `addresses` resolved to the records it names: by its
    own key or a record's declared alias (`exact`), or by a record's lookup alias, the
    address of one of its verified match values (`verified`); several records, one key
    held in two readable namespaces included, are each a lead (`tied`, the first
    TARGETS_MAX by address), none `unresolved`. Another address is absent from the
    answer. ValueError past MAX_ADDRESSES."""
    if len(addresses) > MAX_ADDRESSES:
        raise ValueError(f"resolve takes at most {MAX_ADDRESSES} addresses")
    parsed = _parsed(addresses)
    if not parsed:
        return {}
    readable = await _kind_readable(org, (ref.kind for ref in parsed.values()))
    namespaces = sorted({ns for names in readable.values() for ns in names})
    by_key: dict[int, list[str]] = defaultdict(list)
    for a in parsed:
        by_key[key(org, a)].append(a)
    # address -> {(namespace, target ref): exact?}, the records its alias rows name
    aliased: dict[str, dict[tuple[str, EntityRef], bool]] = defaultdict(dict)
    for row in await entity_alias_rows(org, list(by_key), namespaces):
        target = parse_address(row.canonical_address)
        if target is None or row.namespace not in readable.get(target.kind, ()):
            continue
        exact = row.reason != AliasReason.LOOKUP_FORM
        spot = (row.namespace, target)
        for a in by_key.get(row.alias_key, ()):
            if canonical(a) == row.alias_address:  # not another address of the same key
                aliased[a][spot] = aliased[a].get(spot, False) or exact
    # Every namespace of a target's kind is read for its key; a record an alias row did
    # not name is left below.
    held = await _records(
        org,
        readable,
        _keys([*parsed.values(), *(t for spots in aliased.values() for _ns, t in spots)]),
    )
    out: dict[str, Resolution] = {}
    for a, ref in parsed.items():
        # (namespace, target address) -> whether its own key or a declared alias reached it
        targets = {(r.namespace, r.address): True for r in held.get((ref.kind, ref.key), ())}
        for (ns, t), exact in aliased[a].items():
            for r in held.get((t.kind, t.key), ()):
                if r.namespace == ns:
                    found = (ns, r.address)
                    targets[found] = targets.get(found, False) or exact
        out[a] = _outcome(targets)
    return out


def _outcome(targets: Mapping[tuple[str, str], bool]) -> Resolution:
    """The resolution of the records reached, each by its namespace and address: a key
    two namespaces hold is two records, so it ties."""
    if not targets:
        return UNRESOLVED
    if len(targets) > 1:
        addresses = sorted({address for _ns, address in targets})
        if len(addresses) > TARGETS_MAX:
            degradations.partial("identity", "entity_targets_capped")
        return Resolution(tuple(addresses[:TARGETS_MAX]), "lead", "tied")
    [((_ns, address), exact)] = targets.items()
    return Resolution((address,), "strong", "exact" if exact else "verified")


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
