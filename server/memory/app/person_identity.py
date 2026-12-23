"""Person identities, drawn at write (docs/architecture/entity-identity.md#person-identities).

`identify` gives each turn-map participant the person keys of its own identifiers alone:
its email when the composer says the upstream attests it, and, inside the writing
source's scope, the contact keys of the person record its own upstream account id names
in that source's identity stream. A name, a turn label, an unverified email and a
directory alias are never read, so the speaker erasure, which matches a participant by
its own identifiers, takes every key with the participant. A turn map is never refused or
deferred for its identities: what cannot be read is counted and left out, and the
item's next write stamps it again.

`identify_principal` gives an account the keys of its verified spellings and verified
aliases: the one place an alias applies, since no participant stores a key from it.

`addresses` serves each identity one person address, chosen at read among the person
records the caller can read, so an address never names a record outside the caller's
reach; `keys_of_address` turns a served address back into the keys a filter by it
matches.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from server.auth import aliases, machines
from server.core import keyed_hash
from server.core.error_summary import error_summary
from server.identity.app.namespace_ontology import load_entity_kinds, person_kinds
from server.memory.app import entity_key, entity_read
from server.memory.domain.entity_kinds import parse_address, verified_join
from server.memory.domain.person_identity import (
    HOLDERS_MAX,
    IDENTITIES_MAX,
    PERSON_IDENTITY_MIGRATION,
    PERSON_KEYS_MAX,
    Holder,
    IdentityScope,
    ParticipantRef,
    PersonIdentity,
    anchor,
    email_keys,
    identity_keys,
)
from server.memory.store import entity_pairs, entity_records
from server.observability.metrics import record_person_address, record_person_identified
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the keys an identity reaches through its holders, its own first; bounds
# the one hop
HOP_KEYS_MAX: Final = 2 * PERSON_KEYS_MAX


async def identities_open() -> bool:
    """True once every live replica runs PERSON_IDENTITY_MIGRATION, and so finds the
    participants that hold a person's keys in a speaker preview; read at most once per
    `machines.FLEET_CACHE_S` per process, False on any read error."""
    return await machines.fleet_at_cached(PERSON_IDENTITY_MIGRATION)


async def identify(
    org: str,
    refs: Sequence[ParticipantRef],
    *,
    scope: IdentityScope | None,
    linked: dict[str, tuple[str, ...]] | None = None,
) -> list[PersonIdentity]:
    """Each participant's person identity, in order: the key of its email when
    `email_verified`, then, with a `scope`, the keys of the record its own upstream id
    names in the scope's identity stream, at most PERSON_KEYS_MAX. A participant with
    neither is `()` and reads nothing. Every identity is `()` until the fleet runs
    PERSON_IDENTITY_MIGRATION, or while the entity key cannot load; a failed record read
    leaves the emails' keys. `linked` is the store id -> record keys of the scope its
    caller keeps across calls (a sync turn's): an id it holds is not read again, and each
    id read is added, () for one no record links. ValueError past IDENTITIES_MAX refs:
    callers batch."""
    if len(refs) > IDENTITIES_MAX:
        raise ValueError(f"identify takes at most {IDENTITIES_MAX} participants, not {len(refs)}")
    asked = [
        i
        for i, r in enumerate(refs)
        if (r.email_verified and r.email) or (scope is not None and r.linkable)
    ]
    out = [PersonIdentity()] * len(refs)
    counts: Counter[str] = Counter(none=len(refs) - len(asked))
    held = await _held_back() if asked else ""
    if held:
        counts[held] += len(asked)
    elif asked:
        linked = {} if linked is None else linked
        unread: set[str] = set()
        if scope is not None:
            ids = {refs[i].store_id for i in asked if refs[i].linkable}
            unread = await _link(org, scope, ids, linked)
        for i in asked:
            r = refs[i]
            links = r.linkable and scope is not None
            own = email_keys(org, [r.email]) if r.email_verified else ()
            found = linked.get(r.store_id, ()) if links else ()
            keys, cut = identity_keys(own, found)
            basis = frozenset(b for b, by in (("email", own), ("upstream_id", found)) if by)
            out[i] = PersonIdentity(keys, basis)
            counts.update(basis)
            counts["keys_cut"] += cut
            if links and r.store_id in unread:
                counts["unavailable"] += 1
            elif not basis:
                counts["none"] += 1
    for name in ("email", "upstream_id", "none", "fleet_wait", "unavailable"):
        if counts[name]:
            record_person_identified(basis=name, n=counts[name])
    # The metric counts the bases; a call logs its counts only when it cut keys, which only
    # this line shows, or could not read, so a sync of many items logs no line per item.
    if counts["keys_cut"] or counts["unavailable"]:
        figures = ", ".join(f"{k}={n}" for k, n in sorted(counts.items()) if n)
        log.info("person identities of %d participants in %s: %s", len(refs), org, figures)
    return out


async def _held_back() -> str:
    """Why no participant is identified, '' when they are: `fleet_wait` until every live
    replica runs PERSON_IDENTITY_MIGRATION or while their heartbeats cannot be read,
    `unavailable` while the entity key cannot load."""
    if not await identities_open():
        return "fleet_wait"
    try:
        await entity_key.ensure()
    except Exception as e:  # noqa: BLE001 — an unloaded entity key must not fail a turn-map write
        log.warning("person identities: the entity hash key is not loaded: %s", error_summary(e))
        return "unavailable"
    return ""


async def _link(
    org: str, scope: IdentityScope, store_ids: set[str], linked: dict[str, tuple[str, ...]]
) -> set[str]:
    """Reads into `linked` the keys of the person record the scope's identity stream keyed
    by each of `store_ids` it lacks, () for one no record links; the ids whose read
    failed, which it leaves out. A namespace with no person kind reads no record."""
    wanted = sorted(store_ids - linked.keys())
    if not wanted:
        return set()
    found: Mapping[str, tuple[str, ...]] = {}
    try:
        kinds = await load_entity_kinds(org, scope.namespace)
        if people := sorted(name for name, spec in kinds.items() if spec.person):
            found = await entity_records.store_id_records(
                org,
                scope.namespace,
                people,
                wanted,
                origin=scope.origin,
                history_days=settings.knowledge_entity_catalog_history_days,
            )
    except Exception as e:  # noqa: BLE001 — a record read must not fail a turn-map write
        log.warning(
            "person identities: the records of %s/%s unread: %s",
            org,
            scope.namespace,
            error_summary(e),
        )
        return set(wanted)
    linked.update((i, found.get(i, ())) for i in wanted)
    return set()


async def identify_principal(
    org: str, subject: str, *, include_inactive: bool = False
) -> PersonIdentity:
    """The person keys of the account `subject` names by its handle, a verified email or a
    verified alias: the keys of every email-shaped spelling the directory ties to it
    (`aliases.verified_tie`), with no basis, since nothing counts them. `()` when no
    account holds `subject` verified, since a sent email is only a claim; links no
    upstream id. `include_inactive` keys a deactivated account too. Raises when the
    directory cannot be read or the entity key cannot load: a caller that admits by the
    keys refuses."""
    spellings, known = await aliases.verified_tie(org, subject, include_inactive=include_inactive)
    if not known:
        return PersonIdentity()
    await entity_key.ensure()
    return PersonIdentity(email_keys(org, [s for s in spellings if keyed_hash.contains_contact(s)]))


async def addresses(org: str, identities: Sequence[PersonIdentity]) -> list[str | None]:
    """Each identity's person address for the caller, in order (`anchor`): the record
    first seen earliest among the served person records it may read (viewer, under the
    request's audience) that hold one of the identity's keys, or one key those records
    hold (one hop, never two). Holders of one key in one namespace and kind count only
    when they are one identity (`verified_join`), so a reused key resolves nobody, and the
    kept end of a `same` decision outranks its other end. None for an identity with no
    key, with no readable holder (the quoted name stands) or with more than HOLDERS_MAX
    (shared), which depends on its own holders alone. One holders statement per chunk of
    keys, one more per chunk of the keys one hop on and one decision statement per person
    kind; raises on a failed read and on a decision read at its bound. ValueError past
    IDENTITIES_MAX identities: callers batch."""
    if len(identities) > IDENTITIES_MAX:
        raise ValueError(
            f"addresses takes at most {IDENTITIES_MAX} identities, not {len(identities)}"
        )
    out: list[str | None] = [None] * len(identities)
    keyed = [i for i, identity in enumerate(identities) if identity.keys]
    if not keyed:
        return out
    pairs = await _person_pairs(org)
    index = await _HolderIndex.holding(org, pairs, {k for i in keyed for k in identities[i].keys})
    await index.extend(org, [identities[i].keys for i in keyed])
    await index.decide(org)
    outcomes: Counter[str] = Counter()
    for i in keyed:
        out[i], outcome = index.address(identities[i].keys)
        outcomes[outcome] += 1
    for outcome, n in outcomes.items():
        record_person_address(outcome=outcome, n=n)
    return out


async def keys_of_address(org: str, address: str) -> PersonIdentity | None:
    """What a filter by the person address `address` matches for the caller: the keys
    whose identities count a served record at the address, in the person-kind namespaces
    it may read, among their candidates as `addresses` reads them, sorted
    (`_HolderIndex.keys_reaching`). A key too many records hold, or one a reused address
    shares, is left out, as is any past the hop's HOP_KEYS_MAX. None for an address of no
    person kind or with no readable record; a record that holds no key gives no keys."""
    ref = parse_address(address)
    if ref is None:
        return None
    pairs = await _person_pairs(org)
    nss = [ns for ns, kind in pairs if kind == ref.kind]
    if not nss:
        return None
    records = await entity_records.by_keys(
        org, nss, ref.kind, [ref.key], history_days=settings.knowledge_entity_catalog_history_days
    )
    if not records:
        return None
    own = sorted({k for r in records for k in r.person_keys})
    index = await _HolderIndex.holding(org, pairs, own)
    # a key whose holders were not all read counts nobody, so the hop goes on from the rest
    uncut = tuple(k for k in own if k not in index.cut)
    await index.extend(org, [uncut])
    await index.decide(org)
    return PersonIdentity(tuple(index.keys_reaching(records[0].address, uncut)))


async def _person_pairs(org: str) -> list[tuple[str, str]]:
    """(namespace, kind) of each person kind of the org in a namespace the caller may
    read; a namespace whose grant cannot be verified is left out and noted
    (`identity: entity_reach_unverified`)."""
    kinds = await person_kinds(org)
    if not kinds:
        return []
    readable = set(await entity_read.readable_namespaces(org, {ns for ns, _ in kinds}))
    return [(ns, kind) for ns, kind in kinds if ns in readable]


@dataclass
class _HolderIndex:
    """The served person records an address read found, by the key they hold, and the
    decisions in force between them."""

    pairs: Sequence[tuple[str, str]]
    # keys whose holders were read
    asked: set[str] = field(default_factory=set)
    by_key: dict[str, list[Holder]] = field(default_factory=dict)
    # keys more than HOLDERS_MAX records hold, which were not all read
    cut: set[str] = field(default_factory=set)
    # an identity's keys -> its hop as `extend` read it, before the decisions
    first_hop: dict[tuple[str, ...], list[str]] = field(default_factory=dict)
    # (namespace, kind) -> the ends of each `different` in force there
    differents: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    # (namespace, other end) -> the kept ends of the `same` decisions in force there: one
    # end can lose to several
    kept: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    @classmethod
    async def holding(
        cls, org: str, pairs: Sequence[tuple[str, str]], keys: Collection[str]
    ) -> _HolderIndex:
        index = cls(pairs)
        await index._read(org, keys)
        return index

    async def _read(self, org: str, keys: Collection[str]) -> None:
        self.asked |= set(keys)
        if not self.pairs or not keys:
            return
        by_key = await entity_records.person_holders(
            org,
            self.pairs,
            sorted(keys),
            history_days=settings.knowledge_entity_catalog_history_days,
            pool=HOLDERS_MAX + 1,
        )
        self.by_key |= by_key
        self.cut |= {k for k, found in by_key.items() if len(found) > HOLDERS_MAX}

    async def extend(self, org: str, identities: Sequence[tuple[str, ...]]) -> None:
        """Keep each identity's hop (the keys its own keys' holders hold) and read the
        holders of the keys in it that were not asked yet. Run before `decide`, so the hop
        also takes a holder a `different` drops, which `address` then leaves out."""
        for own in identities:
            if not self.cut.intersection(own):
                self.first_hop[own] = self.hop(own)
        await self._read(org, {k for hop in self.first_hop.values() for k in hop} - self.asked)

    async def decide(self, org: str) -> None:
        """Read the decisions in force between the holders that can count, those of the
        keys whose holders were all read (`entity_read.decisions_between`: one statement
        per person kind, none before every replica can hold a decision). Raises when a
        kind's read reaches its bound: a decision left unread could join two people a
        `different` keeps apart."""
        ends: dict[str, tuple[set[str], set[str]]] = {}
        for key, found in self.by_key.items():
            if key in self.cut:  # its holders never count (`counted`)
                continue
            for h in found:
                nss, addresses = ends.setdefault(h.kind, (set(), set()))
                nss.add(h.namespace)
                addresses.add(h.address)
        read = await entity_read.decisions_between(org, ends) or []
        if any(len(rows) >= entity_pairs.DECISIONS_READ_MAX for rows in read):
            raise RuntimeError(
                "the decisions between the person records read reach "
                f"{entity_pairs.DECISIONS_READ_MAX}, the most one read serves"
            )
        for d in (d for rows in read for d in rows if d.pair_kind == "record_record"):
            if d.state == "different":
                self.differents.setdefault((d.namespace, d.kind), set()).add(d.ends)
            elif d.state == "same" and d.keep in d.ends:
                other = d.right if d.keep == d.left else d.left
                self.kept.setdefault((d.namespace, other), set()).add(d.keep)

    def counted(self, key: str) -> list[Holder]:
        """The holders of `key` that count: in each namespace and kind, a lone holder, or
        holders that are one identity. None of a key whose holders were not all read."""
        if key in self.cut:
            return []
        groups: dict[tuple[str, str], list[Holder]] = defaultdict(list)
        for h in self.by_key.get(key, ()):
            groups[(h.namespace, h.kind)].append(h)
        return [
            h
            for spot, found in groups.items()
            if len(found) == 1 or verified_join(found, self.differents.get(spot, ()))
            for h in found
        ]

    def hop(self, keys: Sequence[str]) -> list[str]:
        """`keys`, then those their counted holders hold, each once, at most HOP_KEYS_MAX."""
        reached = sorted({k for key in keys for h in self.counted(key) for k in h.person_keys})
        return list(dict.fromkeys([*keys, *reached]))[:HOP_KEYS_MAX]

    def keys_reaching(self, here: str, own: tuple[str, ...]) -> list[str]:
        """The keys whose identities count the record at `here`, which holds `own`, among
        their candidates as `address` reads them, sorted, within `own`'s hop as `extend`
        read it: each key of `own` that the record counts as a holder of, and each key
        that a holder counted beside it for one of those counts as a holder of, since the
        hop of an identity holding that key takes the holder's keys."""
        holding = {
            k: {(h.namespace, h.address) for h in self.counted(k)}
            for k in self.first_hop.get(own, own)
        }
        beside: set[tuple[str, str]] = set()
        for k in own:
            if any(address == here for _, address in holding.get(k, ())):
                beside |= holding[k]
        return sorted(k for k, spots in holding.items() if spots & beside)

    def address(self, keys: tuple[str, ...]) -> tuple[str | None, str]:
        """The address of the identity holding `keys`, and its outcome: `resolved`,
        `unresolved` with no counted holder, or `shared` past HOLDERS_MAX holders or with
        a key whose holders were not all read. The hop is taken again now the decisions
        are known, within the identity's own hop as `extend` read it (its keys alone when
        `extend` skipped it): a `different` that narrows it lets in no key its bound left
        out, even one another identity of the call read."""
        first = set(self.first_hop.get(keys, keys))
        hopped = [k for k in self.hop(keys) if k in first]
        if self.cut.intersection(hopped):
            return None, "shared"
        candidates = {(h.namespace, h.address): h for k in hopped for h in self.counted(k)}
        if len(candidates) > HOLDERS_MAX:
            return None, "shared"
        # an end any candidate is kept over stands for none
        kept = {
            other: keep
            for (ns, other), keeps in self.kept.items()
            if (ns, other) in candidates
            for keep in keeps
            if (ns, keep) in candidates
        }
        chosen = anchor(list(candidates.values()), kept)
        return (chosen.address, "resolved") if chosen is not None else (None, "unresolved")


__all__ = ["addresses", "identify", "identify_principal", "identities_open", "keys_of_address"]
