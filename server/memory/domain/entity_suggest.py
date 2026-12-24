"""What the entity suggestion pass proposes
(docs/architecture/entity-identity.md#the-suggestion-pass).

A pair joins two entity addresses for a namespace admin to decide on: a name-only mention
and a record whose names score at least the kind's `suggest_min_score` against the
mention's value (`mention_record`), or two records (`record_record`) whose names score
so with no match key in common, or that share a match key without being one identity
(`entity_kinds.verified_join`): a reused key, or more holders than the bound. A pair is
planned only between a mention and a record, or between a record and a record it shares a
name key or a match key with, never from two other pairs, so suggestions never chain.

Pure: no I/O.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.discussion import normalize_name
from server.memory.domain.entity_blocking import query_keys, token_keys
from server.memory.domain.entity_kinds import (
    NAME_WORD,
    EntityRecord,
    EntitySpec,
    pair_ends,
    parse_address,
    verified_join,
)
from server.memory.domain.entity_score import FormCache, candidates

POOL_MAX: Final = 500  # not a setting: the records read to score one mention or record
PAIRS_PER_PASS_MAX: Final = 2_000  # not a setting: one namespace's window of a pass
# not a setting: the rows per end a page of a read by ends serves, of open and shut pairs
# alike; a read pages on past a full page, so it cuts no row
PAIRS_PER_END_PAGE: Final = 50
# not a setting: how long a dropped suggestion keeps its pair from opening again; past it
# the pair may open again from new evidence
DROPPED_KEEP_DAYS: Final = 90
# not a setting: a clock margin, how far a row's version may trail when it becomes
# visible (a slow insert, a replica behind); a window reads no newer row, which waits
# for the next pass
SETTLE_SECONDS: Final = 120

# The actor of every suggestion row the pass writes.
ACTOR: Final = "process:entity-resolution"

PairKind = Literal["mention_record", "record_record"]


def name_query_keys(names: Iterable[str]) -> list[str]:
    """The stored name keys (`entity_kinds.record_name_keys`) a record filed under one of
    `names` may hold: each name's blocking keys, and the name, its parts and its words
    (`NAME_WORD`) each as a whole name and as a part, so "Lovelace,Ada" finds "Ada
    Lovelace" and the other way round. The scorer decides."""
    out: set[str] = set()
    for name in names:
        n = normalize_name(name)
        out.update(f"{q.kind}:{q.key}" for q in query_keys(n))
        for t in (*token_keys(n), *NAME_WORD.findall(n)):
            out.update((f"w:{t}", f"t:{t}"))
    return sorted(out)


@dataclass(frozen=True, slots=True)
class PairEvidence:
    """A planned pair: its canonical ends, lesser first, and what suggests it. `mention`
    is a `mention_record` pair's mention end."""

    kind: str
    left: str
    right: str
    pair_kind: PairKind
    name_score: float
    shared_keys: tuple[str, ...] = ()
    person_keys: tuple[str, ...] = ()
    mention: str = ""

    @property
    def ends(self) -> tuple[str, str]:
        return (self.left, self.right)

    def other(self, end: str) -> str:
        return self.right if end == self.left else self.left


@dataclass(frozen=True, slots=True)
class PairRow:
    """A stored row of `loom.entity_pairs` as a read serves it: a pair's suggestion row
    (`decision_id` '') or one of its decisions."""

    namespace: str
    kind: str
    left: str
    right: str
    decision_id: str
    pair_kind: str
    state: str
    name_score: float
    shared_keys: tuple[str, ...]
    co_mentions: int
    person_keys: tuple[str, ...]
    keep: str
    reason: str
    opened_at: datetime
    decided_at: datetime | None
    revoked_at: datetime | None
    version: int
    # A decision row's principals and class, read only where a decision is served or
    # written again; '' on every other read.
    actor: str = ""
    source_class: str = ""
    revoked_by: str = ""
    revoke_reason: str = ""

    @property
    def ends(self) -> tuple[str, str]:
        return (self.left, self.right)

    @property
    def in_force(self) -> bool:
        """A decision row not revoked."""
        return bool(self.decision_id) and self.revoked_at is None


@dataclass(frozen=True, slots=True)
class PairCut:
    """A suggestion row to age out: every version of it up to `version`."""

    kind: str
    left: str
    right: str
    version: int


def _pair(
    kind: str,
    a: str,
    b: EntityRecord,
    pair_kind: PairKind,
    score: float,
    shared: Sequence[str] = (),
    person_keys: Sequence[str] = (),
    mention: str = "",
) -> PairEvidence:
    left, right = pair_ends(a, b.address)
    return PairEvidence(
        kind,
        left,
        right,
        pair_kind,
        score,
        tuple(sorted(set(shared))),
        tuple(sorted(set(person_keys))),
        mention,
    )


def plan_mention(
    mention: str,
    kind: str,
    spec: EntitySpec,
    pool: Sequence[EntityRecord],
    *,
    limit: int,
    closed: Collection[str] = (),
    forms: FormCache | None = None,
) -> list[PairEvidence]:
    """The pairs of the name-only `mention` (`entity:<kind>/<value>`): the records of
    `pool` whose names score at least the kind's floor against the value, best first, at
    most `limit`. A record of `closed`, the addresses whose pair with the mention a
    decision or a decided or dropped suggestion holds shut, is passed over before the
    cut, so it takes none of the places. The mention end is the mention's own address."""
    ref = parse_address(mention)
    if ref is None:
        return []
    if closed:
        pool = [r for r in pool if r.address not in closed]
    found = candidates([ref.key], pool, limit=limit, floor=spec.suggest_min_score, forms=forms)
    own = canonical(mention)
    return [
        _pair(
            kind,
            own,
            c.record,
            "mention_record",
            c.score,
            person_keys=c.record.person_keys,
            mention=own,
        )
        for c in found
    ]


def plan_record(
    record: EntityRecord,
    kind: str,
    spec: EntitySpec,
    name_pool: Sequence[EntityRecord],
    key_holders: Mapping[str, Sequence[EntityRecord]],
    *,
    limit: int,
    forms: FormCache | None = None,
) -> list[PairEvidence]:
    """The pairs of `record`: each record of `name_pool` whose names score at least the
    kind's floor with no match key in common (best first, at most `limit`), and for each
    of its match keys whose holders (`key_holders`, the record among them) are not one
    identity, each other holder, those of the record's own origin first, then by name
    score, at most `limit` a key. A pair names every match key both its records hold
    whose holders are not one identity, so it states the same keys whichever record
    planned it."""
    cache = forms or FormCache()
    own = set(record.match_keys)
    shares = {
        r.address: sorted(own & set(r.match_keys))
        for r in name_pool
        if r.address != record.address and own & set(r.match_keys)
    }
    twins = candidates(
        record.names,
        [r for r in name_pool if r.address != record.address and r.address not in shares],
        limit=limit,
        floor=spec.suggest_min_score,
        forms=cache,
    )
    found: dict[str, PairEvidence] = {}
    for c in twins:
        found[c.record.address] = _pair(
            kind,
            record.address,
            c.record,
            "record_record",
            c.score,
            person_keys=(*record.person_keys, *c.record.person_keys),
        )
    # the record's match keys whose holders are not one identity
    unjoined: set[str] = set()
    others: dict[str, EntityRecord] = {}
    for mk in record.match_keys:
        holders = list(key_holders.get(mk, ()))
        if all(h.address != record.address for h in holders):
            holders.append(record)
        if verified_join(holders):
            continue
        unjoined.add(mk)
        rest = [h for h in holders if h.address != record.address]
        rest.sort(
            key=lambda h: (
                h.origin != record.origin,
                -cache.score(record, h),
                h.address,
            )
        )
        others |= {h.address: h for h in rest[:limit]}
    for address, h in others.items():
        found[address] = _pair(
            kind,
            record.address,
            h,
            "record_record",
            cache.score(record, h),
            [mk.partition(":")[0] for mk in unjoined.intersection(h.match_keys)],
            (*record.person_keys, *h.person_keys),
        )
    return sorted(found.values(), key=lambda e: e.ends)


def merged(planned: Iterable[PairEvidence]) -> list[PairEvidence]:
    """`planned` with each pair once, as first planned: both records of a pair in one
    window can plan it, with the same evidence, since it is a function of the two records
    and the holders of the keys they share."""
    out: dict[tuple[str, str], PairEvidence] = {}
    for e in planned:
        out.setdefault(e.ends, e)
    return list(out.values())


def keep_open(
    existing_open: Sequence[PairRow],
    planned: Sequence[PairEvidence],
    *,
    limit: int,
    full_pools: Collection[str] = (),
) -> tuple[list[PairEvidence], list[PairRow]]:
    """For each mention of `planned`, the open set is its best `limit` pairs of those
    planned and those already open, by name score and then the record's address, a
    planned pair ranked by its new evidence. An open pair the plan leaves out ranks past
    the planned ones, since its record no longer scores at the floor or has left the pool,
    unless the mention is in `full_pools`: its pool read came back full, so a record it
    left out may still be a candidate and its open pair keeps its stored score. Returns
    the planned pairs in the set, and the open rows out of it, to drop as outranked."""
    by_mention: dict[str, list[PairEvidence]] = defaultdict(list)
    for e in planned:
        if e.pair_kind == "mention_record" and e.mention:
            by_mention[e.mention].append(e)
    open_by_end: dict[str, list[PairRow]] = defaultdict(list)
    for row in existing_open:
        open_by_end[row.left].append(row)
        open_by_end[row.right].append(row)
    write: list[PairEvidence] = [e for e in planned if e.pair_kind != "mention_record"]
    drop: list[PairRow] = []
    for mention, plans in by_mention.items():
        held = {r.right if r.left == mention else r.left: r for r in open_by_end.get(mention, ())}
        unplanned = 0 if mention in full_pools else 1
        # the record end -> ((past the planned, -score), the planned evidence, the open row)
        ranked: dict[str, tuple[tuple[int, float], PairEvidence | None, PairRow | None]] = {
            other: ((unplanned, -row.name_score), None, row) for other, row in held.items()
        }
        for e in plans:
            other = e.other(mention)
            ranked[other] = ((0, -e.name_score), e, held.get(other))
        order = sorted(ranked.items(), key=lambda kv: (kv[1][0], kv[0]))
        for i, (_, (_, evidence, open_row)) in enumerate(order):
            if i < limit:
                if evidence is not None:
                    write.append(evidence)
            elif open_row is not None:
                drop.append(open_row)
    return write, drop


def over_cap(open_total: int, cap: int) -> int:
    """The open suggestions past `cap`, to drop oldest first."""
    return max(0, open_total - cap)
