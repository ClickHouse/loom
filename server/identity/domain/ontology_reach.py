"""Where an org change reaches: per namespace of the org, whether it copies, hides or
shadows the changed terms, so the change does not reach it, and what the change then does
in the others (agents told, extraction offered, memory facts read). Pure: the org ops read
the rows (`store.reach_terms`, `reach_namespaces`, `reach_spellings`, `reach_shadows`)
and answer the `Reach` built here (docs/architecture/team-vocabulary.md#reach)."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from server.identity.domain import relation_map
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.vocabulary_fold import key_text

# The distinct spellings a reach folds at most (`store.reach_spellings`): about a second
# of folding; past it shadowing is not checked.
REACH_SPELLINGS_MAX: Final = 200_000
# The namespaces a reach names per list; the rest are counted.
REACH_NAMES_MAX: Final = 50

Change = Literal["add", "change", "retire", "use", "stop", "hide", "show"]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One term an org change touches, as it would stand after the change."""

    kind: str
    name: str
    change: Change
    # the term's spellings after the change: name, aliases, inverse
    spellings: tuple[str, ...] = ()
    accepted: bool = True
    usage_notes: bool = False


@dataclass(frozen=True, slots=True)
class Sample:
    """Namespaces, up to the names a read returns, and how many there are."""

    total: int = 0
    names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reach:
    namespaces: int = 0
    copied: Sample = Sample()
    hidden: Sample = Sample()
    memory_facts_own: Sample = Sample()
    memory_facts_in: int = 0
    shadowed: tuple[tuple[str, str], ...] = ()
    shadow_checked: bool = True
    loses_parent: tuple[tuple[str, tuple[str, ...]], ...] = ()
    delivered_in: int = 0
    offered_in: int = 0
    first_type_in: int = 0
    over_offer_in: int = 0
    # per candidate key, for a plan's rows
    per_term: Mapping[tuple[str, str], Reach] = field(default_factory=dict)


def _sample(row: Mapping[str, Any] | None, what: str) -> Sample:
    if row is None:
        return Sample()
    return Sample(int(row[f"{what}_n"]), tuple(sorted(str(n) for n in row[what])))


def _merged(samples: Iterable[Sample]) -> Sample:
    names: set[str] = set()
    total = 0
    for s in samples:
        names.update(s.names)
        total = max(total, s.total)
    return Sample(max(total, len(names)), tuple(sorted(names)))


def shadow_hits(candidates: Sequence[Candidate], spellings: Iterable[tuple[bool, str]]) -> set[str]:
    """The spellings the namespaces hold (`store.reach_spellings`) that fold as a
    candidate's spelling, in `key_text` space or, for a verb, in stored form: each
    distinct spelling folded once."""
    keys = {key_text(s) for c in candidates for s in c.spellings}
    stored = {
        relation_map.stored_form(s)
        for c in candidates
        if c.kind == "relation_verb"
        for s in c.spellings
    }
    return {
        s
        for verb, s in spellings
        if key_text(s) in keys or (verb and relation_map.stored_form(s) in stored)
    }


def reach(
    candidates: Sequence[Candidate],
    terms: Iterable[Mapping[str, Any]],
    namespaces: Collection[str],
    *,
    per_namespace: Iterable[Mapping[str, Any]] = (),
    shadows: Iterable[tuple[str, str]] = (),
    shadow_checked: bool = True,
    org_types_before: int = 0,
    org_types_after: int = 0,
) -> Reach:
    """The reach of `candidates` over the org's `namespaces` (those that inherit the
    layer), from the rows of the candidates' keys (`store.reach_terms`), each namespace's
    type counts (`store.reach_namespaces`) and the namespace spellings that shadow a
    candidate's (`shadows`). `org_types_before` and `_after` count the org's accepted
    entity types around the change: a namespace that held none of its own gets its first
    type, or passes the extraction offer, by them."""
    by_key = {(str(r["kind"]), str(r["name"])): r for r in terms}
    rows = list(per_namespace)
    n = len(namespaces)
    per_term: dict[tuple[str, str], Reach] = {}
    for c in candidates:
        row = by_key.get((c.kind, c.name))
        copied, hidden, pinned = (_sample(row, w) for w in ("copied", "hidden", "pinned"))
        free = max(n - copied.total - hidden.total, 0)
        live = c.accepted and c.change not in ("retire", "hide")
        seed_use = c.change in ("use", "stop")
        per_term[(c.kind, c.name)] = Reach(
            namespaces=n,
            copied=copied,
            hidden=hidden,
            memory_facts_own=pinned if seed_use else Sample(),
            memory_facts_in=max(free - pinned.total, 0) if seed_use else 0,
            shadowed=tuple(
                (ns, s) for ns, s in shadows if key_text(s) in {key_text(x) for x in c.spellings}
            ),
            delivered_in=free if live and c.usage_notes else 0,
            offered_in=free if live and c.kind == "entity_type" else 0,
        )
    first = over = 0
    if org_types_after > org_types_before:
        own = {str(r["namespace"]): r for r in rows}
        for ns in namespaces:
            r = own.get(ns)
            mine = int(r["own_types"]) if r else 0
            off = int(r["hidden_types"]) if r else 0
            if mine == 0 and org_types_before == 0:
                first += 1
            before = mine + org_types_before - off
            after = mine + org_types_after - off
            if before <= OFFERED_ONTOLOGY_NAMES < after:
                over += 1
    parts = list(per_term.values())
    return Reach(
        namespaces=n,
        copied=_merged(p.copied for p in parts),
        hidden=_merged(p.hidden for p in parts),
        memory_facts_own=_merged(p.memory_facts_own for p in parts),
        memory_facts_in=max((p.memory_facts_in for p in parts), default=0),
        shadowed=tuple(sorted({s for p in parts for s in p.shadowed})),
        shadow_checked=shadow_checked,
        loses_parent=tuple(
            (str(r["namespace"]), tuple(sorted(str(t) for t in r["loses_parent"])))
            for r in sorted(rows, key=lambda r: str(r["namespace"]))
            if r["loses_parent"]
        ),
        delivered_in=max((p.delivered_in for p in parts), default=0),
        offered_in=max((p.offered_in for p in parts), default=0),
        first_type_in=first,
        over_offer_in=over,
        per_term=per_term,
    )
