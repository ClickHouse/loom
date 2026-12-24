"""What a person's erasure removes of the entity plane: their records, the records one
hop joins to them, and the addresses a mention of them names
(docs/architecture/entity-identity.md#erasure). Reads only: the erasure's entity step
(`server.erasure.app.saga_steps.erase_entity_person`) deletes what the plan names.

The person's own records are those that held a person key of one of their emails in any
version, or were written under their user id. One hop joins to them the other holders of
one of their match keys in the same namespace and kind when the key is one identity
(`entity_kinds.verified_join`) and an own record is among those holders, and the other end
of an unrevoked `same` decision between one of them and another record. No hop starts from
a record a hop found, so a chain of decisions never reaches a stranger's record; the
decisions naming a joined record go with it. The addresses are each own record's address
and declared aliases, every alias address the planned records and the decisions on them
asserted, retracted ones too, and the mention address each `same` decision tied to a
planned record: what a mention link of the person names. A `same` that ties a mention to a
record outside the plan is someone else's, though a planned record has since taken the
mention's address: its rows, its pair's suggestion row and its alias stay. Each address is
the person's in one namespace, the record's, the owner's or the decision's: an entity
address names no namespace, and the same value in another namespace may be someone else's.
An address that a record outside the plan also holds there is not the person's either: a
mention of it may name that record, so only the rows tying it to the person go, the pair
rows naming a planned record's own address among them. A mention link names no namespace
and resolves through every namespace its reader can read that holds its kind, so it goes
by an address only when no record outside the plan holds that address in any such
namespace the erasure reaches. Under a namespace admin's confirmation the reads stay in
its reach, so an address that only a record outside the reach also holds counts as the
person's, and its mention links in the reach go.
The plan is read again on every run, from the records the step deletes last, so nothing
carries between runs.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from typing import Final

from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import fits
from server.core.errors import LoomServerError
from server.identity.app import namespace_ontology
from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import key as address_key
from server.memory.domain.entity_kinds import (
    DECISION_OWNER,
    VERIFIED_HOLDERS_MAX,
    EntityRecord,
    RecordRef,
    address_of,
    parse_address,
    verified_join,
)
from server.memory.domain.entity_suggest import PairRow
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from server.settings import settings

# not settings: past each bound the step fails closed rather than erase part of a person
PLAN_RECORDS_MAX: Final = 10_000  # a person's records, and the records joined to them
PLAN_PAIRS_MAX: Final = 100_000  # the pair row versions naming the planned records
PLAN_ADDRESSES_MAX: Final = 200_000  # the addresses the deletes bind
PLAN_KEPT_MAX: Final = 1_000  # the pair rows the pair deletes leave out, bound as one list

Owner = tuple[str, str]  # (namespace, owner_uri)
End = tuple[str, str]  # (namespace, address)
PairKey = tuple[str, str, str, str]  # (namespace, left address, right address, decision id)


@dataclass(frozen=True)
class PersonPlan:
    own: tuple[RecordRef, ...] = ()  # the person's records
    joined: tuple[RecordRef, ...] = ()  # the records one hop joins to them
    # Every address a mention of the person names, in the namespace where it is theirs,
    # and each planned record's own address, which the pair rows naming the record hold.
    ends: frozenset[End] = frozenset()
    # Each end no one else holds in its namespace, as (namespace, address key), sorted: the
    # alias rows keyed by it there are the person's.
    end_keys: tuple[tuple[str, int], ...] = ()
    # The key of each address of `ends` that no record outside the plan holds in any
    # namespace of the reach that holds its kind, sorted: what a mention link of the person
    # names in any namespace, since a mention resolves through every such namespace its
    # reader can read.
    address_keys: tuple[int, ...] = ()
    # The owners of the person's alias rows: each planned record's address and each
    # decision on one, `decision:<id>`, in its namespace.
    alias_owners: tuple[Owner, ...] = ()
    # The rows of each `same` decision that ties a mention to a record outside the plan, a
    # planned record having since taken the mention's address, and its pair's suggestion
    # row, decision id '', sorted: someone else's, so the pair deletes by address keep them.
    kept_rows: tuple[PairKey, ...] = ()


async def plan(
    org: str,
    contact_keys: Sequence[str],
    *,
    user_id: str | None,
    namespaces: Sequence[str] | None = None,
) -> PersonPlan:
    """The person's entity rows in every namespace of the org (`namespaces` None: a user
    erasure, an org-wide confirmation of a person's), or in `namespaces` alone, where
    every read binds them, so nothing outside is planned. LoomServerError past a plan
    bound. Decision statements, read in order: a short read erases part of a person."""
    if namespaces is not None and not namespaces:
        return PersonPlan()
    reach = None if namespaces is None else sorted(set(namespaces))
    with decision_reads(), sequential_reads():
        found = await records_store.person_refs(
            org, contact_keys, user_id, reach, limit=PLAN_RECORDS_MAX
        )
        _bounded(found, PLAN_RECORDS_MAX, "entity records")
        if not found:
            return PersonPlan()
        own = {(r.namespace, r.kind, r.key) for r in found}
        joined = await _joined_by_keys(org, own) - own
        rows = await _pairs_naming(org, own | joined)
        if more := _joined_by_decisions(rows, own) - own - joined:
            joined |= more
            _bounded(joined, PLAN_RECORDS_MAX, "joined records")
            # The rows naming a record a decision joined: its decisions and mentions go
            # with it, though no further record joins through them.
            rows = await _pairs_naming(org, more, rows)
        records = {(ns, address_of(kind, key)) for ns, kind, key in own | joined}
        owners, mentions, kept = _decided(rows, records)
        kept_rows = tuple(sorted(kept))
        if len(kept_rows) > PLAN_KEPT_MAX or not fits(kept_rows):
            raise LoomServerError(
                "the rows of decisions of others on the person's record addresses exceed "
                f"{PLAN_KEPT_MAX} or one form field; nothing was erased"
            )
        owners |= records
        aliases = await entity_link_reads.aliases_owned_by(
            org, sorted(owners), limit=PLAN_ADDRESSES_MAX
        )
        ends = {(r.namespace, a) for r in found for a in (address_of(r.kind, r.key), *r.aliases)}
        ends |= records | aliases | mentions
        _bounded(ends, PLAN_ADDRESSES_MAX, "entity addresses")
        keyed = {(ns, a): (ns, address_key(org, a)) for ns, a in ends}
        held, held_anywhere = await _held_elsewhere(org, keyed, own | joined, reach)
    # An address someone else holds in a namespace is not the person's there: the alias
    # rows keyed by it stay, and so does a mention link of it, wherever it is, since it may
    # resolve to the other holder. A planned record's own address stays an end all the
    # same: the pair rows naming the record go by it.
    mine = {end: k for end, k in keyed.items() if k not in held}
    return PersonPlan(
        own=tuple(sorted(own)),
        joined=tuple(sorted(joined)),
        ends=frozenset(mine.keys() | records),
        end_keys=tuple(sorted(set(mine.values()))),
        address_keys=tuple(sorted({k for _, k in mine.values()} - held_anywhere)),
        alias_owners=tuple(sorted(owners)),
        kept_rows=kept_rows,
    )


def _bounded(found: Collection[object], limit: int, what: str) -> None:
    if len(found) > limit:
        raise LoomServerError(f"the person's {what} exceed {limit}; nothing was erased")


async def _joined_by_keys(org: str, own: Set[RecordRef]) -> set[RecordRef]:
    """The records each match key of an own record joins to it as one identity in its
    namespace and kind (`verified_join`, an own record among the holders), judged over
    the holders the reads that join records serve: those live or retired within the
    history window. Each key's holders are read to one past VERIFIED_HOLDERS_MAX, which
    tells a shared key, so a key many records share costs no more than that."""
    wanted: dict[tuple[str, str], set[str]] = defaultdict(set)
    for r in await records_store.rows_of_refs(org, sorted(own)):
        wanted[(r.namespace, r.kind)].update(r.match_keys)
    namespaces: dict[str, set[str]] = defaultdict(set)  # kind -> the namespaces it is wanted in
    for ns, kind in wanted:
        namespaces[kind].add(ns)
    groups: dict[tuple[str, str, str], list[EntityRecord]] = {}
    for kind, nss in sorted(namespaces.items()):
        held = await records_store.by_match_keys(
            org,
            sorted(nss),
            kind,
            sorted({mk for ns in nss for mk in wanted[(ns, kind)]}),
            history_days=settings.knowledge_entity_catalog_history_days,
            limit=VERIFIED_HOLDERS_MAX + 1,
        )
        for (ns, mk), holders in held.items():
            if mk in wanted[(ns, kind)] and any(h.ref in own for h in holders):
                groups[(ns, kind, mk)] = holders
    differents = await _differents(org, groups)
    joined = {
        h.ref
        for (ns, kind, _), holders in groups.items()
        if verified_join(holders, differents.get((ns, kind), ()))
        for h in holders
    }
    _bounded(joined, PLAN_RECORDS_MAX, "joined records")
    return joined


async def _differents(
    org: str, groups: dict[tuple[str, str, str], list[EntityRecord]]
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """(namespace, kind) -> the ends of each `different` decision in force between two
    holders of a group that could be one identity: one read per namespace and kind."""
    ends: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (ns, kind, _), held in groups.items():
        if 2 <= len(held) <= VERIFIED_HOLDERS_MAX:
            ends[(ns, kind)].update(h.address for h in held)
    out: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for (ns, kind), addresses in ends.items():
        rows = await pairs_store.decisions_among(org, kind, [(ns, sorted(addresses))])
        out[(ns, kind)] = {r.ends for r in rows if r.state == "different"}
    return out


async def _pairs_naming(
    org: str, records: Iterable[RecordRef], read: Sequence[PairRow] = ()
) -> list[PairRow]:
    """Every version of the pair rows naming one of `records` in its own namespace, after
    the rows `read` already, each once."""
    refs = sorted(records)
    named = {(ns, address_of(kind, key)) for ns, kind, key in refs}
    found = await pairs_store.pairs_naming(
        org,
        sorted({ns for ns, _, _ in refs}),
        sorted({kind for _, kind, _ in refs}),
        sorted({a for _, a in named}),
        limit=PLAN_PAIRS_MAX,
    )
    # The read's own bound first: a row past it may be one the filter below drops.
    _bounded(found, PLAN_PAIRS_MAX, "entity pair rows")
    rows = {_version(r): r for r in read}
    for r in found:
        if (r.namespace, r.left) in named or (r.namespace, r.right) in named:
            rows.setdefault(_version(r), r)
    _bounded(rows, PLAN_PAIRS_MAX, "entity pair rows")
    return list(rows.values())


def _version(r: PairRow) -> tuple[str, str, str, str, str, int]:
    return (r.namespace, r.kind, r.left, r.right, r.decision_id, r.version)


def _joined_by_decisions(rows: Sequence[PairRow], own: Collection[RecordRef]) -> set[RecordRef]:
    """The records an unrevoked `same` between two records joins to an own record, judged
    on each decision's newest version of the pair rows `rows`."""
    mine = {(ns, address_of(kind, key)) for ns, kind, key in own}
    newest: dict[tuple[str, str, str, str, str], PairRow] = {}
    for r in rows:
        if r.decision_id and r.pair_kind == "record_record":
            key = (r.namespace, r.kind, r.left, r.right, r.decision_id)
            if key not in newest or r.version > newest[key].version:
                newest[key] = r
    same: set[RecordRef] = set()
    for r in newest.values():
        if r.state != "same" or r.revoked_at is not None:
            continue
        for end, other in ((r.left, r.right), (r.right, r.left)):
            if (r.namespace, end) in mine and (ref := parse_address(other)) is not None:
                same.add((r.namespace, ref.kind, ref.key))
    return same


def _decided(
    rows: Sequence[PairRow], records: Set[End]
) -> tuple[set[Owner], set[End], set[PairKey]]:
    """From every version of the pair rows naming the planned records, whose addresses are
    `records`: the owner `decision:<id>` of each decision on a planned record, and the
    mention end of each `same` on a mention and a planned record, revoked or not, in the
    decision's namespace; and the rows of the `same` decisions that keep a record outside
    the plan, a planned record having since taken their mention's address, with their
    pair's suggestion row, which they settle: someone else's. A mention that was only
    suggested is no one's yet."""
    owners: set[Owner] = set()
    mentions: set[End] = set()
    kept: set[PairKey] = set()
    for r in rows:
        if not r.decision_id:
            continue
        if r.pair_kind == "mention_record" and r.state == "same":
            if (r.namespace, r.keep) not in records:
                kept.update((r.namespace, r.left, r.right, d) for d in (r.decision_id, ""))
                continue
            mentions.add((r.namespace, r.left if r.keep == r.right else r.right))
        owners.add((r.namespace, f"{DECISION_OWNER}{r.decision_id}"))
    return owners, mentions, kept


async def _held_elsewhere(
    org: str,
    keyed: Mapping[End, tuple[str, int]],
    refs: Set[RecordRef],
    reach: Sequence[str] | None,
) -> tuple[set[tuple[str, int]], set[int]]:
    """Where the address of an end of `keyed` is someone else's: `(namespace, address
    key)` where a record outside the plan `refs` holds it in that namespace, by its key or
    by a live alias resolving the address to that record, or more records hold it than one
    identity has (VERIFIED_HOLDERS_MAX, a shared address to the reads); and the key of
    each address held so in any namespace of the reach, a record by its key only in a
    namespace that holds its kind, the only ones a mention resolves through, read past
    the process cache (`read_kind_namespaces`). A mention of it may name that record.
    LoomServerError past KIND_NAMESPACES_MAX such namespaces, whose cut list may leave
    out the other holder."""
    planned = {(ns, address_key(org, address_of(kind, key))) for ns, kind, key in refs}
    targets = await entity_link_reads.alias_targets(
        org, sorted({k for _, k in keyed.values()}), reach, per_key=VERIFIED_HOLDERS_MAX + 1
    )
    held = {
        (ns, k)
        for (ns, k), canon in targets.items()
        if len(canon) > VERIFIED_HOLDERS_MAX
        or any((ns, address_key(org, c)) not in planned for c in canon)
    }
    named = {(ns, ref.kind, ref.key) for ns, a in keyed if (ref := parse_address(a))}
    # A record under an end's kind and key in the end's own namespace: point reads.
    for r in await records_store.rows_of_refs(org, sorted(named - refs)):
        held.add((r.namespace, address_key(org, r.address)))
    anywhere = {k for _, k in held}
    # And in any namespace of the reach that holds the kind, on the sort key's prefix: one
    # past the most namespaces the plan holds a key in is enough to read an outside one,
    # though not every namespace that holds the key.
    per_key = 1 + max(Counter((kind, key) for _, kind, key in refs).values(), default=0)
    by_kind: dict[str, set[str]] = defaultdict(set)
    for _, kind, key in named:
        by_kind[kind].add(key)
    for kind, keys in sorted(by_kind.items()):
        held_in, cut = await namespace_ontology.read_kind_namespaces(org, kind)
        if cut:
            raise LoomServerError(
                f"the namespaces holding entity kind {kind} exceed "
                f"{namespace_ontology.KIND_NAMESPACES_MAX}; nothing was erased"
            )
        nss = held_in if reach is None else sorted(set(held_in) & set(reach))
        for ns, _, key in await records_store.refs_holding(
            org, nss, kind, sorted(keys), per_key=per_key
        ):
            if (ns, kind, key) not in refs:
                anywhere.add(address_key(org, address_of(kind, key)))
    return held, anywhere
