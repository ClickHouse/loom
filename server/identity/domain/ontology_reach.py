"""Where an org change reaches: per namespace of the org, whether it copies, hides or
shadows the changed terms, so the change does not reach it, and what the change then does
in the others (agents told, extraction offered, memory facts read). Pure: the org ops read
the rows (`store.reach_terms`, `reach_namespaces`, `reach_spellings`, `reach_shadows`)
and answer the `Reach` built here (docs/architecture/team-vocabulary.md#reach)."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal, NamedTuple

from server.identity.domain import relation_map
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES
from server.identity.domain.relation_seed import SEED
from server.identity.domain.vocabulary_fold import key_text, stored_key

# The distinct spellings a reach folds at most (`store.reach_spellings`): about a second
# of folding; past it shadowing is not checked.
# not a setting: bounds one read and the folding a dry run waits on; past it the answer
# says so (`shadow_checked`).
REACH_SPELLINGS_MAX: Final = 200_000
# The namespaces a reach names per list; the rest are counted.
# not a setting: the wire's NamespaceSample.names holds up to 50; total counts them all
REACH_NAMES_MAX: Final = 50

Change = Literal["add", "change", "retire", "use", "stop", "hide", "show"]

_SEED_NAMES: Final = frozenset(d.name for d in SEED)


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
    # whether extraction offers the term where it applies after the change (`offers`)
    offered: bool = False

    @property
    def seed(self) -> bool:
        """Whether the term is a seed relation, whose namespace copies replace relation
        fields only and which memory facts use as the org layer says unless a namespace
        chose its own use."""
        return self.kind == "relation_verb" and self.name in _SEED_NAMES


def offers(kind: str, name: str, fields: Mapping[str, Any], memory_facts: bool | None) -> bool:
    """Whether extraction offers a term of `fields` where it applies (the extraction
    offer, `ontology_offer`): an entity type, and a verb memory facts read but a derived
    rule, a seed relation only while memory facts use it (`memory_facts`)."""
    if kind == "entity_type":
        return True
    if kind != "relation_verb" or fields.get("derived"):
        return False
    return name not in _SEED_NAMES or bool(memory_facts)


def spellings(name: str, fields: Mapping[str, Any]) -> tuple[str, ...]:
    """A term's spellings as a candidate holds them: its name, its aliases and its inverse
    from `fields`, each once."""
    inverse = str(fields.get("inverse") or "")
    return tuple(
        dict.fromkeys([name, *(fields.get("aliases") or ()), *([inverse] if inverse else [])])
    )


@dataclass(frozen=True, slots=True)
class Sample:
    """Namespaces, up to the names a read returns, and how many there are."""

    total: int = 0
    names: tuple[str, ...] = ()


class Shadowed(NamedTuple):
    """A namespace's spelling that shadows a changed term's: its name (`name`), or an
    alias or inverse."""

    namespace: str
    spelling: str
    name: bool = False


class HeldSpelling(NamedTuple):
    """A spelling a namespace holds in a live row (`store.reach_shadows`): the row's key,
    so its own follow or copy of a term is told from another term's, and whether a verb
    holds it."""

    namespace: str
    kind: str
    name: str
    spelling: str
    verb: bool


class LostParent(NamedTuple):
    """The entity types of a namespace whose parent type a change retires."""

    namespace: str
    parent_type: str
    types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Reach:
    # the namespaces the change applies in: those that inherit the layer, less the
    # trackers for an entity type or an attribute, which they do not read
    namespaces: int = 0
    copied: Sample = Sample()
    hidden: Sample = Sample()
    memory_facts_own: Sample = Sample()
    memory_facts_in: int = 0
    shadowed: tuple[Shadowed, ...] = ()
    shadow_checked: bool = True
    loses_parent: tuple[LostParent, ...] = ()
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


class _Folds(NamedTuple):
    """Candidates' spellings in `key_text` space, and a verb's in stored form."""

    keys: frozenset[str]
    stored: frozenset[str]

    @classmethod
    def of(cls, candidates: Iterable[Candidate]) -> _Folds:
        listed = list(candidates)
        return cls(
            frozenset(key_text(s) for c in listed for s in c.spellings),
            frozenset(
                relation_map.stored_form(s)
                for c in listed
                if c.kind == "relation_verb"
                for s in c.spellings
            ),
        )

    def shadow(self, spelling: str, verb: bool) -> bool:
        """Whether a namespace spelling (a verb's, `verb`) shadows one of these: it folds
        as one in `key_text` space or, verb to verb, in stored form."""
        return key_text(spelling) in self.keys or (
            verb and relation_map.stored_form(spelling) in self.stored
        )


def _lost(rows: Iterable[Mapping[str, Any]]) -> tuple[LostParent, ...]:
    """Per namespace and parent type, the types that lose it, from each namespace's
    (parent type, type) pairs (`store.reach_namespaces`)."""
    lost: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        for parent, name in r["loses_parent"]:
            lost.setdefault((str(r["namespace"]), str(parent)), []).append(str(name))
    return tuple(
        LostParent(ns, parent, tuple(sorted(t))) for (ns, parent), t in sorted(lost.items())
    )


class ShadowHits(NamedTuple):
    """What `store.reach_shadows` reads: the spellings the namespaces hold that fold as a
    candidate's (`spellings`), and (spelling, kind, name) of each that folds as one
    candidate's alone, with that candidate's key (`own`): a row of that key holding it
    shadows nothing (`_HeldFolds.shadowing`), so the read leaves the row out. Every copy
    of a term holds the term's spellings, so a reach of every org term would otherwise
    read and fold one row per copy and spelling."""

    spellings: frozenset[str]
    own: frozenset[tuple[str, str, str]]


def shadow_hits(
    candidates: Sequence[Candidate], spellings: Iterable[tuple[bool, str]]
) -> ShadowHits:
    """The spellings the namespaces hold (`store.reach_spellings`, each with whether a verb
    holds it) that fold as a candidate's spelling (`_Folds.shadow`), each distinct
    spelling folded once, and those a row of the one candidate it folds as holds
    (`ShadowHits.own`)."""
    by_key: dict[str, set[tuple[str, str]]] = {}
    by_stored: dict[str, set[tuple[str, str]]] = {}
    for c in candidates:
        key = (c.kind, c.name)
        for s in c.spellings:
            by_key.setdefault(key_text(s), set()).add(key)
            if c.kind == "relation_verb":
                by_stored.setdefault(relation_map.stored_form(s), set()).add(key)
    hits: set[str] = set()
    own: set[tuple[str, str, str]] = set()
    for verb, s in spellings:
        keys = by_key.get(stored_key(s), set())
        if verb:
            keys = keys | by_stored.get(relation_map.stored_form(s), set())
        if not keys:
            continue
        hits.add(s)
        if len(keys) == 1:
            ((kind, name),) = keys
            # a row of the candidate's key is of its kind: only a verb's is read as a verb's
            if (kind == "relation_verb") == verb:
                own.add((s, kind, name))
    return ShadowHits(frozenset(hits), frozenset(own))


class _HeldFolds(NamedTuple):
    """The namespace spellings by `key_text`, and a verb's also by stored form, each
    folded once, so each candidate looks up its own spellings rather than folding every
    held one again."""

    by_key: Mapping[str, list[HeldSpelling]]
    by_stored: Mapping[str, list[HeldSpelling]]

    @classmethod
    def of(cls, held: Iterable[HeldSpelling]) -> _HeldFolds:
        by_key: dict[str, list[HeldSpelling]] = {}
        by_stored: dict[str, list[HeldSpelling]] = {}
        for h in held:
            by_key.setdefault(stored_key(h.spelling), []).append(h)
            if h.verb:
                by_stored.setdefault(relation_map.stored_form(h.spelling), []).append(h)
        return cls(by_key, by_stored)

    def shadowing(self, c: Candidate, skip: Collection[str]) -> tuple[Shadowed, ...]:
        """The held spellings that shadow `c` (`_Folds.shadow`), but those of a row of `c`
        itself (a namespace's follow or copy of the term shadows nothing of it) and those
        of the namespaces `skip`; each said a name when it folds as `c`'s name."""
        if not self.by_key:
            return ()
        folds = _Folds.of([c])
        name = _Folds.of([replace(c, spellings=(c.name,))])
        found = {h for k in folds.keys for h in self.by_key.get(k, ())}
        found.update(h for f in folds.stored for h in self.by_stored.get(f, ()))
        return tuple(
            sorted(
                {
                    Shadowed(h.namespace, h.spelling, name.shadow(h.spelling, h.verb))
                    for h in found
                    if (h.kind, h.name) != (c.kind, c.name) and h.namespace not in skip
                }
            )
        )


def reach(
    candidates: Sequence[Candidate],
    terms: Iterable[Mapping[str, Any]],
    namespaces: Collection[str],
    *,
    trackers: Collection[str] = (),
    per_namespace: Iterable[Mapping[str, Any]] = (),
    shadows: Iterable[HeldSpelling] = (),
    shadow_checked: bool = True,
    org_types_before: int = 0,
    org_types_after: int = 0,
) -> Reach:
    """The reach of `candidates` over the org's `namespaces` (those that inherit the
    layer), from the rows of the candidates' keys (`store.reach_terms`), each namespace's
    type counts (`store.reach_namespaces`) and the namespace spellings that fold as a
    candidate's (`shadows`, as `shadow_hits` found them), each counted for the candidates
    it shadows. `trackers` names the tracker namespaces among them, which read relation
    verbs alone: an entity type or an attribute reaches none of them. `org_types_before`
    and `_after` count the org's accepted entity types around the change: a namespace that
    held none of its own gets its first type, or passes the extraction offer, by them."""
    by_key = {(str(r["kind"]), str(r["name"])): r for r in terms}
    rows = list(per_namespace)
    held = _HeldFolds.of(shadows)
    n = len(namespaces)
    # tested per namespace and per held spelling of each candidate
    trackers = frozenset(trackers)
    typed = [ns for ns in namespaces if ns not in trackers]
    per_term: dict[tuple[str, str], Reach] = {}
    for c in candidates:
        verb = c.kind == "relation_verb"
        reached = n if verb else len(typed)
        row = by_key.get((c.kind, c.name))
        copied, hidden, pinned = (_sample(row, w) for w in ("copied", "hidden", "pinned"))
        # A copy of an org term keeps its own row; one of a seed relation replaces relation
        # fields only, and still takes the org's text and, unless it chose its own
        # (`pinned`), the org's memory-facts use.
        free = max(reached - hidden.total - (0 if c.seed else copied.total), 0)
        following = max(reached - hidden.total - pinned.total, 0)
        live = c.accepted and c.change not in ("retire", "hide")
        seed_use = c.change in ("use", "stop")
        per_term[(c.kind, c.name)] = Reach(
            namespaces=reached,
            copied=copied,
            hidden=hidden,
            memory_facts_own=pinned if seed_use else Sample(),
            memory_facts_in=following if seed_use else 0,
            shadowed=held.shadowing(c, () if verb else trackers),
            delivered_in=free if live and c.usage_notes else 0,
            offered_in=(following if c.seed else free) if live and c.offered else 0,
        )
    first = over = 0
    if org_types_after > org_types_before:
        own = {str(r["namespace"]): r for r in rows}
        for ns in typed:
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
        namespaces=max((p.namespaces for p in parts), default=n),
        copied=_merged(p.copied for p in parts),
        hidden=_merged(p.hidden for p in parts),
        memory_facts_own=_merged(p.memory_facts_own for p in parts),
        memory_facts_in=max((p.memory_facts_in for p in parts), default=0),
        shadowed=tuple(sorted({s for p in parts for s in p.shadowed})),
        shadow_checked=shadow_checked,
        loses_parent=_lost(rows),
        delivered_in=max((p.delivered_in for p in parts), default=0),
        offered_in=max((p.offered_in for p in parts), default=0),
        first_type_in=first,
        over_offer_in=over,
        per_term=per_term,
    )
