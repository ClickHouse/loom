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
aliases: the one place an alias applies, since no participant stores a key from it;
`identify_tie` keys a tie its caller already read.

`addresses` serves each identity one person address, chosen at read among the person
records the caller can read, so an address never names a record outside the caller's
reach; `keys_of_address` turns an address back into the keys whose identities count it
among their candidates, the keys a filter by it matches. `identity_of` dispatches a value
a caller sent to the one of the two its form names. A call that looks up the
participants of several documents, each alone, shares a `HoldersMemo` between them.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Final

from server.auth import aliases
from server.core import instances, keyed_hash
from server.core.error_summary import error_summary
from server.identity.app.namespace_ontology import load_entity_kinds, person_kinds
from server.memory.app import entity_key, entity_read
from server.memory.domain.entity_kinds import names_entity_address, parse_address, verified_join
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
from server.memory.store import entity_records
from server.observability.metrics import record_person_address, record_person_identified
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: the keys an identity reaches through its holders, its own first; bounds
# the one hop
HOP_KEYS_MAX: Final = 2 * PERSON_KEYS_MAX


async def identities_open() -> bool:
    """True once every live replica runs PERSON_IDENTITY_MIGRATION, and so finds the
    participants that hold a person's keys in a speaker preview; read at most once per
    `instances.FLEET_CACHE_S` per process, False on any read error."""
    return await instances.fleet_at_cached(PERSON_IDENTITY_MIGRATION)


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
    # this line shows: a read that failed logged its own warning.
    if counts["keys_cut"]:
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
    try:
        found = await linked_keys(org, scope, wanted)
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


async def linked_keys(
    org: str, scope: IdentityScope, store_ids: Sequence[str]
) -> Mapping[str, tuple[str, ...]]:
    """Store id -> the keys of the person record each of `store_ids` names in the scope's
    identity stream, the read `identify` links a participant by; an id no record links is
    absent, and a namespace with no person kind reads no record. Raises on a failed read,
    which `identify` takes for no link."""
    kinds = await load_entity_kinds(org, scope.namespace)
    people = sorted(name for name, spec in kinds.items() if spec.person)
    if not people:
        return {}
    return await entity_records.store_id_records(
        org,
        scope.namespace,
        people,
        store_ids,
        origin=scope.origin,
        history_days=settings.knowledge_entity_catalog_history_days,
    )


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
    return await identify_tie(org, spellings, known=known)


async def identify_tie(org: str, spellings: Sequence[str], *, known: bool) -> PersonIdentity:
    """The person keys of a tie `aliases.verified_tie` read: those of its email-shaped
    spellings, with no basis. `()` when no account holds its subject verified (`known`
    False). Raises when the entity key cannot load."""
    if not known:
        return PersonIdentity()
    await entity_key.ensure()
    return PersonIdentity(email_keys(org, [s for s in spellings if keyed_hash.contains_contact(s)]))


async def identify_principals(
    org: str, subjects: Collection[str], *, include_inactive: bool = False
) -> dict[str, PersonIdentity]:
    """`identify_principal` of each of `subjects` at once: the keys of the subject itself,
    which `identify_principal` keys too, and of the handle and verified emails of the one
    account it names by its handle, a verified email or a verified alias
    (`aliases.verified_ties`). `PersonIdentity()` for a subject no account, or two, hold
    verified. One directory statement for the whole list, one more when it finds an alias
    and one for the handles found that were not asked. `include_inactive` keys a
    deactivated account too. Raises as `identify_principal` does."""
    ties = await aliases.verified_ties(org, subjects, include_inactive=include_inactive)
    if ties:
        await entity_key.ensure()
    found = dict.fromkeys(subjects, PersonIdentity())
    for subject, spellings in ties.items():
        contacts = [s for s in (subject, *spellings) if keyed_hash.contains_contact(s)]
        found[subject] = PersonIdentity(email_keys(org, contacts))
    return found


async def addresses(
    org: str, identities: Sequence[PersonIdentity], *, holders: HoldersMemo | None = None
) -> list[str | None]:
    """Each identity's person address for the caller, in order (`anchor`): the record
    first seen earliest among the served person records it may read (viewer, under the
    request's audience) that hold one of the identity's keys, or one key those records
    hold (one hop, never two). Holders of one key in one namespace and kind count only
    when they are one identity (`verified_join`), and none of a key more than HOLDERS_MAX
    records hold, so a reused or shared key resolves nobody; the kept end of a `same`
    decision outranks its other end. None for an identity with no key, with no readable
    holder (the quoted name stands), or shared, which depends on its own holders alone:
    more than HOLDERS_MAX candidates, or a key of its own more than HOLDERS_MAX records
    hold. One holders statement per chunk of keys, one more per chunk of the keys one hop
    on, and one decisions read per person kind, paged until it has every decision; raises
    on a failed read. With `holders`, the memo of the call this lookup is part of, the
    holders of a key another lookup of the call read are not read again. ValueError past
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
    keys = {k for i in keyed for k in identities[i].keys}
    index = await _HolderIndex.holding(org, pairs, keys, memo=holders)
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
    """What a filter by the person address `address` matches for the caller, the reverse
    of `addresses`: each key whose one-key identity is not shared and counts a readable
    record at the address among its candidates, sorted. Such an identity reaches the
    record through a key the record counts as a holder of, from that key itself or from
    any record holding it, counted or not, whose keys its hop takes; so the keys of those
    records are each read as `addresses` reads a one-key identity. None for an address of
    no person kind or with no readable record; a record that holds no key, or that no
    identity counts, gives no keys. Raises past IDENTITIES_MAX such keys, the identities
    one address read takes, and on a failed read."""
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
    here = records[0].address
    index = await _HolderIndex.holding(org, pairs, {k for r in records for k in r.person_keys})
    # before the decisions, `counted` takes every holder a `different` could still drop
    keys = sorted(
        {
            k
            for key, found in index.by_key.items()
            if any(h.address == here for h in index.counted(key))
            for h in found
            for k in h.person_keys
        }
    )
    if len(keys) > IDENTITIES_MAX:
        raise RuntimeError(
            f"{len(keys)} keys reach the person address, past the {IDENTITIES_MAX} one read takes"
        )
    await index.read(org, keys)
    await index.extend(org, [(k,) for k in keys])
    await index.decide(org)
    return PersonIdentity(
        tuple(
            k
            for k in keys
            if any(h.address == here for h in (index.candidates((k,)) or {}).values())
        )
    )


async def identity_of(
    org: str, value: str, *, include_inactive: bool = False
) -> PersonIdentity | None:
    """The person `value`, a caller's text, names verifiably: an email an account holds
    verified (`identify_principal`, `include_inactive` keying a deactivated account too),
    or a person address whose record the caller reads (`keys_of_address`); None for any
    other value. Raises when the lookup fails: each caller keeps its own answer to that."""
    if keyed_hash.CONTACT_RE.fullmatch(value):
        return await identify_principal(org, value, include_inactive=include_inactive)
    if names_entity_address(value):
        return await keys_of_address(org, value)
    return None


async def _person_pairs(org: str) -> list[tuple[str, str]]:
    """(namespace, kind) of each person kind of the org in a namespace the caller may
    read, the cap applied after the reach (`namespace_ontology.person_kinds`), with no
    read of them when no namespace is readable; a namespace whose grant cannot be verified
    is left out and noted (`identity: entity_reach_unverified`)."""
    if entity_read.nothing_readable():
        return []
    return list(await person_kinds(org, partial(entity_read.readable_namespaces, org)))


async def _read_holders(
    org: str, pairs: Sequence[tuple[str, str]], keys: Collection[str], history_days: int
) -> dict[str, list[Holder]]:
    """The served records of `pairs` holding each of `keys`, one past HOLDERS_MAX of each,
    so a key more records hold is told apart; a key no record holds is absent."""
    return await entity_records.person_holders(
        org, pairs, sorted(keys), history_days=history_days, pool=HOLDERS_MAX + 1
    )


# The reach one holders read serves: the org, the (namespace, kind) pairs the caller reads
# and the history window.
type _Reach = tuple[str, tuple[tuple[str, str], ...], int]
type _Held = dict[str, list[Holder]]


class HoldersMemo:
    """The holders of person keys the lookups of one call read (`addresses`), so a call
    that looks up the participants of several documents, each alone, reads each key's
    holders once: they depend on the key and the reader's reach, never on the identity or
    the document that asks. A lookup reads only the keys no lookup of the call has read
    or is reading, and awaits the reads under way of the rest. Held by the reach a read
    served (`_Reach`), so a lookup under any other reach reads its own. A failed read is
    forgotten, so a later lookup reads again.

    The call makes it and drops it, `release`d, once its lookups are over, so it holds no
    record past the call and an erasure need not wait for it as it waits for the process
    caches (`ttl_cache.ENTRY_LIFE_MAX_S`). It is never kept in a module or a cache."""

    def __init__(self) -> None:
        self._reads: dict[_Reach, dict[str, asyncio.Task[_Held]]] = {}

    async def holders(
        self, org: str, pairs: Sequence[tuple[str, str]], keys: Collection[str], history_days: int
    ) -> _Held:
        """`_read_holders` of `keys`, reading only those no lookup of the call read under
        the same reach. Each read runs in a task of its own and is awaited shielded: a
        lookup that is cancelled leaves it to the others that await it."""
        reads = self._reads.setdefault((org, tuple(sorted(set(pairs))), history_days), {})
        if unread := sorted(set(keys) - reads.keys()):
            task = asyncio.create_task(_read_holders(org, pairs, unread, history_days))
            reads.update(dict.fromkeys(unread, task))
            task.add_done_callback(partial(_forget_failed, reads))
        tasks = list(dict.fromkeys(reads[k] for k in keys))
        done = await asyncio.gather(*map(asyncio.shield, tasks))
        found = {k: held for got in done for k, held in got.items()}
        return {k: found[k] for k in keys if k in found}

    def release(self) -> None:
        """Cancel every read still running and drop what was read; called once the call's
        lookups are over."""
        for reads in self._reads.values():
            for task in set(reads.values()):
                task.cancel()
        self._reads.clear()


def _forget_failed(reads: dict[str, asyncio.Task[_Held]], task: asyncio.Task[_Held]) -> None:
    """Drop from `reads` the keys still mapped to `task` when it failed or was cancelled,
    so the next lookup reads them again, whether or not a lookup still awaited it; the
    error is retrieved here, so none is logged as never retrieved."""
    if task.cancelled() or task.exception() is not None:
        for k in [k for k, t in reads.items() if t is task]:
            del reads[k]


@dataclass
class _HolderIndex:
    """The served person records an address read found, by the key they hold, and the
    decisions in force between them. Built in this order: `holding` and `read` read the
    holders of keys, `extend` keeps each identity's hop and reads its holders, and
    `decide` reads the decisions, after which nothing more is read; then `candidates` and
    `address` answer for an identity `extend` was given. With `memo`, the holders are read
    through the call's `HoldersMemo`."""

    pairs: Sequence[tuple[str, str]]
    memo: HoldersMemo | None = None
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
    # key -> its counted holders, kept once `decide` ran and they can no longer change
    settled: dict[str, list[Holder]] | None = None

    @classmethod
    async def holding(
        cls,
        org: str,
        pairs: Sequence[tuple[str, str]],
        keys: Collection[str],
        *,
        memo: HoldersMemo | None = None,
    ) -> _HolderIndex:
        index = cls(pairs, memo)
        await index.read(org, keys)
        return index

    async def read(self, org: str, keys: Collection[str]) -> None:
        """Read the holders of the keys among `keys` not read yet."""
        fresh = set(keys) - self.asked
        self.asked |= fresh
        if not self.pairs or not fresh:
            return
        days = settings.knowledge_entity_catalog_history_days
        if self.memo is None:
            by_key = await _read_holders(org, self.pairs, fresh, days)
        else:
            by_key = await self.memo.holders(org, self.pairs, fresh, days)
        self.by_key |= by_key
        self.cut |= {k for k, found in by_key.items() if len(found) > HOLDERS_MAX}

    async def extend(self, org: str, identities: Sequence[tuple[str, ...]]) -> None:
        """Keep each identity's hop (the keys its own keys' holders hold) and read the
        holders of the keys in it that were not asked yet. Run before `decide`, so the hop
        also takes a holder a `different` drops, which `candidates` then leaves out."""
        for own in identities:
            if not self.cut.intersection(own):
                self.first_hop[own] = self.hop(own)
        await self.read(org, {k for hop in self.first_hop.values() for k in hop})

    async def decide(self, org: str) -> None:
        """Read the decisions in force between the holders that can count, those of the
        keys whose holders were all read (`entity_read.decisions_between`: one read per
        person kind, paged until it has every decision, since a decision left unread
        could join two people a `different` keeps apart; none before every replica can
        hold a decision)."""
        held: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for key, found in self.by_key.items():
            if key in self.cut:  # its holders never count (`counted`)
                continue
            for h in found:
                held[h.kind][h.namespace].add(h.address)
        groups = {
            kind: [(ns, sorted(ends)) for ns, ends in sorted(by_ns.items())]
            for kind, by_ns in held.items()
        }
        read = await entity_read.decisions_between(org, groups) or []
        for d in (d for rows in read for d in rows if d.pair_kind == "record_record"):
            if d.state == "different":
                self.differents.setdefault((d.namespace, d.kind), set()).add(d.ends)
            elif d.state == "same" and d.keep in d.ends:
                other = d.right if d.keep == d.left else d.left
                self.kept.setdefault((d.namespace, other), set()).add(d.keep)
        self.settled = {}

    def counted(self, key: str) -> list[Holder]:
        """The holders of `key` that count: in each namespace and kind, a lone holder, or
        holders that are one identity. None of a key whose holders were not all read.
        Before `decide`, every holder a `different` could still drop counts."""
        if self.settled is None:
            return self._counted(key)
        if key not in self.settled:
            self.settled[key] = self._counted(key)
        return self.settled[key]

    def _counted(self, key: str) -> list[Holder]:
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

    def candidates(self, keys: tuple[str, ...]) -> dict[tuple[str, str], Holder] | None:
        """The candidates of the identity holding `keys`, by (namespace, address): the
        counted holders of each key of its hop, which is taken again now the decisions are
        known, within its hop as `extend` read it, so a `different` that narrows it lets in
        no key its bound left out, even one another identity of the call read. A key one hop
        on whose holders were not all read adds none (`counted`). None when the identity is
        shared: a key of its own whose holders were not all read, or more than HOLDERS_MAX
        candidates."""
        if self.cut.intersection(keys):
            return None
        first = set(self.first_hop[keys])
        found = {
            (h.namespace, h.address): h
            for k in self.hop(keys)
            if k in first
            for h in self.counted(k)
        }
        return found if len(found) <= HOLDERS_MAX else None

    def address(self, keys: tuple[str, ...]) -> tuple[str | None, str]:
        """The address of the identity holding `keys` among its `candidates`, and its
        outcome: `resolved`, `unresolved` with no candidate, or `shared`."""
        candidates = self.candidates(keys)
        if candidates is None:
            return None, "shared"
        # an end any candidate is kept over stands for none
        kept = {
            other: keep
            for ns, other in candidates
            for keep in self.kept.get((ns, other), ())
            if (ns, keep) in candidates
        }
        chosen = anchor(list(candidates.values()), kept)
        return (chosen.address, "resolved") if chosen is not None else (None, "unresolved")


__all__ = [
    "HoldersMemo",
    "addresses",
    "identify",
    "identify_principal",
    "identify_principals",
    "identify_tie",
    "identities_open",
    "identity_of",
    "keys_of_address",
    "linked_keys",
]
