"""How a namespace's vocabulary lays its own rows of `loom.namespace_ontology` over its
org's layer and the seed relations Loom ships
(docs/architecture/team-vocabulary.md#seed-relations), by `(kind, name)`.

The org layer is the rows under the reserved namespace `ORG_LAYER` (`_org`): the org's own
terms, which every namespace of the org inherits, and the org's use and hide of a seed
relation. A namespace row over an inherited name (an org term or a seed relation) holds
what the namespace sets of it, and its status says how the namespace treats the term:

| Over | Row status | Meaning |
| --- | --- | --- |
| org term | none, `follows` | follows: the org's fields, the namespace's own refs, spec, aliases |
| org term | `accepted`, `pending` | a copy: later org changes no longer reach it |
| org term | `tombstoned_follows`, `tombstoned` | hidden: a follow, or a copy |
| seed relation | none, `follows` | applies; memory facts use it as the org layer does |
| seed relation | `accepted`, `unused` | applies; used or not for memory facts, set here |
| seed relation | `pending` | a pending copy |
| seed relation | `tombstoned_follows`, `tombstoned`, `tombstoned_unused` | hidden |
| seed relation | `tombstoned_pending` | a hidden pending copy |

A seed relation's row is a copy when it sets a relation field. Show restores the hidden
status's live one: `follows`, `accepted`, `unused`, `pending`. Under `_org` a seed
relation's row is `accepted`, `unused` or their hidden states (no `follows`: above the org
there is only the seed's default, not used).

Links read the three live states as accepted and the hidden ones as retired. A relation
the namespace or the org registers itself is used for memory facts while accepted and has
no such state. Only Use, Stop using and Inherit memory-facts use change it (`transition`);
a register keeps it (`register_status`). The three refuse a pending copy, hidden or not,
which a register accepts or a follow drops first (a hidden one is shown first): any status
they stored would make the unreviewed copy apply once shown. Memory extraction offers a
seed relation only while memory facts use it and it applies, as the relation map holds it.

A term the org retires while a namespace follows it, or a seed relation the org hides
(`off_at_org`), applies nowhere in the namespace; the namespace's row keeps its own fields.
The org hiding a seed relation leaves a namespace's copy of it applying (`org_hidden`),
with nothing to follow: a write that drops the copy and leaves the relation shown is
refused (`drops_org_hidden_copy`). Where the namespace keeps no copy, `transition` refuses
every action on it until the org shows it, while a register still stores the namespace's
row (`register_status`).
An inherited spelling that folds as a namespace's own spelling, in `key_text` space or, for
a verb, in stored form, is shadowed in that namespace: the namespace's term keeps it, and
an inherited term whose name is shadowed applies nowhere there (`excluded`).

A build that predates these statuses reads each of `RESERVED` as not accepted, so they are
written only once every live process runs `ONTOLOGY_LAYER_MIGRATION`, and org rows and
follows of org terms once every live process runs `ONTOLOGY_ORG_MIGRATION`: an older build
never reads the org layer.

Pure. `namespace_ontology` reads the rows and builds each namespace's snapshot over its
org's base (`derive`); a namespace with no row gets the base's own snapshot.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Final, Literal, NamedTuple

from server.core.naming import ORG_LAYER_NAME
from server.identity.domain import ontology_hash, ontology_offer, relation_map, relations, type_tree
from server.identity.domain.ontology_offer import OFFERED_ONTOLOGY_NAMES, Offerable
from server.identity.domain.relation_map import RelationMap
from server.identity.domain.relation_seed import SEED
from server.identity.domain.relations import RelationDef, RelationIndex
from server.identity.domain.type_tree import MAX_ABOVE, TypeEntry, TypeTree
from server.identity.domain.vocabulary_fold import key_text, stored_key
from server.memory.domain.entity_kinds import EntitySpec, stored_spec

# schemas/migrations/398_ontology_layer_gate.sql: the first build that reads the statuses
# of `RESERVED` over seed relation names.
ONTOLOGY_LAYER_MIGRATION: Final = 398
# schemas/migrations/470_ontology_org_gate.sql: the first build that merges the org layer
# (rows under `ORG_LAYER`, and `follows`, `tombstoned_follows` over org terms).
ONTOLOGY_ORG_MIGRATION: Final = 470
# The reserved namespace that holds the org layer; no token names it (`naming`).
ORG_LAYER: Final = ORG_LAYER_NAME
RESERVED: Final = frozenset(
    {"follows", "unused", "tombstoned_follows", "tombstoned_unused", "tombstoned_pending"}
)
SEED_BY_NAME: Final[Mapping[str, RelationDef]] = MappingProxyType({d.name: d for d in SEED})

ServedStatus = Literal["accepted", "pending", "tombstoned"]
RelationState = Literal["pending", "retired"]
Layer = Literal["namespace", "org"]
OffAtOrg = Literal["retired", "hidden"]
Key = tuple[str, str]
Action = Literal[
    "follow",
    "hide",
    "show",
    "use_for_memory_facts",
    "stop_using_for_memory_facts",
    "inherit_memory_facts",
]
MEMORY_FACTS_ACTIONS: Final = frozenset(
    {"use_for_memory_facts", "stop_using_for_memory_facts", "inherit_memory_facts"}
)

# What Hide stores over each live status, and what Show restores: the state it replaced.
_HIDDEN: Final = {
    "follows": "tombstoned_follows",
    "accepted": "tombstoned",
    "unused": "tombstoned_unused",
    "pending": "tombstoned_pending",
}
_SHOWN: Final = {v: k for k, v in _HIDDEN.items()}
# The status each memory-facts action stores, over a live row and over a hidden one.
_USE: Final = {
    "use_for_memory_facts": ("accepted", "tombstoned"),
    "stop_using_for_memory_facts": ("unused", "tombstoned_unused"),
    "inherit_memory_facts": ("follows", "tombstoned_follows"),
}
# Under `_org` a seed relation's default is the seed's, not used: what a namespace stores
# as `follows` the org stores as `unused`.
_AT_ORG: Final = {"follows": "unused", "tombstoned_follows": "tombstoned_unused"}
# The columns of an org term a namespace that follows it sets itself; every other field is
# shared, the org's.
OWN_ORG_FIELDS: Final = ("code_refs", "entity_spec", "aliases")
# Why an org term may not set each wire field of its own (`org_field_not_allowed`): a ref
# resolves against one namespace's repositories, and a spec ties records stored there.
ORG_FIELD_REFUSED: Final = MappingProxyType(
    {
        "code_refs": (
            "code refs resolve per namespace; add them with namespace.register_ontology in "
            "each namespace that follows {name}"
        ),
        "entity": "entity specs tie records stored per namespace; set them in each namespace",
    }
)
# The text fields an inherited term shares, and the seven relation fields.
_SHARED_TEXT: Final = ("description", "usage_notes", "cardinality")
RELATION_COLUMNS: Final = (
    "inverse",
    "direction",
    "authority_class",
    "from_types",
    "to_types",
    "attributes",
    "aliases",
)


def is_hidden(status: str) -> bool:
    """Whether a row's status turns its term off in the scope: retired, or hidden."""
    return status.startswith("tombstoned")


def refs_live(status: str, inherited_accepted: bool = True) -> bool:
    """Whether a row's code refs are followed and its notes delivered: an accepted term,
    a seed relation's row that applies (`unused`, which links read as accepted), or a
    follow while the term it follows is accepted (`inherited_accepted`)."""
    if status == "follows":
        return inherited_accepted
    return status in ("accepted", "unused")


def counts_live(status: str) -> bool:
    """Whether a row counts toward the scope's limits: any row but a hidden one."""
    return not is_hidden(status)


def served_status(status: str, *, seed: bool) -> ServedStatus:
    """A stored status as the list and every reader of the vocabulary read it. A status
    of `RESERVED` over a name that is no seed relation (a later build's) reads retired:
    not accepted, as an older build reads it."""
    if is_hidden(status) or (status in RESERVED and not seed):
        return "tombstoned"
    return "pending" if status == "pending" else "accepted"


def served_description(row: Mapping[str, Any]) -> str:
    """A stored row's description as every reader serves it. A seed relation's row stores
    only what the scope sets (a hide or a memory-facts choice sets no text), so an empty
    description is the seed's, and follows later changes to it. The seed sets no
    cardinality or usage notes."""
    text = str(row.get("description") or "")
    seed = SEED_BY_NAME.get(str(row["name"])) if row["kind"] == "relation_verb" else None
    return text or (seed.description if seed is not None else "")


def sets_relation(row: Mapping[str, Any]) -> bool:
    """Whether a stored row sets one of the seven relation fields, read from its columns
    (`RelationDef.has_relation_fields`, `store.RELATION_FIELDS_SET`)."""
    return bool(
        row.get("inverse")
        or row.get("direction")
        or row.get("authority_class")
        or row.get("from_types")
        or row.get("to_types")
        or (row.get("attributes") or "[]") not in ("", "[]")
        or row.get("aliases")
    )


@dataclass(frozen=True, slots=True)
class Term:
    """One term of the merged view: a seed relation, an org term, or a row of the scope.
    `origin` is `namespace` for a term the scope sets itself (the org's own at the org
    layer, which the org list serves as `org`)."""

    kind: str
    name: str
    status: ServedStatus
    origin: Literal["namespace", "org", "seed"]
    # an inherited term the scope keeps its own copy of
    copy_of: Literal["org", "seed"] | None = None
    hidden: bool = False
    # seed relations only: whether memory facts use its aliases and inverse here; for a
    # hidden one, once shown
    memory_facts: bool | None = None
    # set here by Use or Stop using (a row `accepted`, `unused` or their hidden states)
    memory_facts_own: bool = False
    # the scope's stored row of the term; None when it sets nothing of it
    row: Mapping[str, Any] | None = None
    # a relation verb's effective fields at its served status (the seed's for a seed
    # relation no layer sets); None for another kind and for a row this build cannot parse
    relation: RelationDef | None = None
    # the term's effective row, what readers serve: the scope's row, an org row, or the org
    # row with the namespace's own fields; None for a seed relation no layer sets
    fields: Mapping[str, Any] | None = None
    # the org layer's row of the key, uncut; None at the org layer and with none
    inherited: Mapping[str, Any] | None = None
    # the org retired the term this namespace follows, or hid the seed relation
    off_at_org: OffAtOrg | None = None
    # this namespace's copy of a seed relation the org hides: the copy keeps applying
    org_hidden: bool = False
    # a followed org term: the aliases and other own fields this namespace adds
    own_aliases: tuple[str, ...] = ()
    own_fields: tuple[str, ...] = ()
    # inherited spellings a spelling of the namespace's own terms shadows
    shadowed: tuple[str, ...] = ()
    # an inherited term whose name a namespace spelling shadows: it applies nowhere here
    excluded: bool = False

    @property
    def applies(self) -> bool:
        """Whether the term labels, filters and reaches agents in the scope."""
        return self.status == "accepted" and not self.excluded

    @property
    def listed(self) -> bool:
        """Whether the list serves the term: not an org term the org retired that the
        namespace sets nothing of."""
        return not (
            self.origin == "org"
            and self.row is None
            and self.status == "tombstoned"
            and self.off_at_org is None
        )


@dataclass(frozen=True, slots=True)
class Terms:
    by_key: Mapping[tuple[str, str], Term]
    # the relation rows this build cannot parse, by name: links under them are refused
    unreadable: tuple[str, ...] = ()

    def get(self, kind: str, name: str) -> Term | None:
        return self.by_key.get((kind, name))

    def accepted(self, kind: str | None = None) -> Iterator[Term]:
        """The terms that apply, by kind and then name."""
        for key in sorted(self.by_key):
            t = self.by_key[key]
            if t.applies and kind in (None, t.kind):
                yield t

    def link_defs(self) -> list[RelationDef]:
        """The scope's and the org's relations at their served status, for
        `relations.index`, which merges the seed under them: a seed relation's live row
        reads accepted, a hidden one retired, an org term the org retired retired."""
        return [
            t.relation
            for t in self.by_key.values()
            if t.relation is not None
            and not t.excluded
            and (t.row is not None or t.inherited is not None)
        ]

    def memory_fact_defs(self) -> list[RelationDef]:
        """The relations memory facts read (`relation_map.build`), and the pending ones,
        whose spellings a write keeps free (`relation_map.spelling_claims`), as the index
        serves them (`memory_fact_def`)."""
        return [d for t in self.by_key.values() if (d := memory_fact_def(t)) is not None]


def memory_fact_def(t: Term) -> RelationDef | None:
    """The term's relation as `Terms.memory_fact_defs` lists it, as the index serves it
    (`relations.inherited`): a relation the scope or the org registers but its derived
    rules, whose names compute links at read, and a seed relation only while memory facts
    use it and it applies, or as a pending copy. None for any other term."""
    if t.relation is None or t.relation.derived or t.excluded:
        return None
    if t.origin != "seed" or t.status == "pending" or (t.memory_facts and not t.hidden):
        return relations.inherited(t.relation)
    return None


def _seed_term(seed: RelationDef) -> Term:
    """A seed relation no layer sets: it applies, and memory facts do not use it."""
    return Term("relation_verb", seed.name, "accepted", "seed", memory_facts=False, relation=seed)


def _relation(row: Mapping[str, Any], status: ServedStatus) -> RelationDef | None:
    """A relation verb row's definition at the served `status`; None for another kind and
    for a row this build cannot parse."""
    if row["kind"] != "relation_verb" or (parsed := relations.from_row(row)) is None:
        return None
    return replace(parsed, status=status)


def term_of(
    row: Mapping[str, Any], org: Mapping[str, Any] | None = None, *, layer: Layer = "namespace"
) -> Term:
    """The term a stored row makes over the org layer's row of its key (`org`): an own
    term, a seed relation's row, or a row over an org term (`merge_key`)."""
    term = merge_key(str(row["kind"]), str(row["name"]), org, row, layer=layer)
    assert term is not None  # a row always makes a term
    return term


def _own_term(row: Mapping[str, Any], *, layer: Layer) -> Term:
    """The term a row of the scope makes with no org row over it: an own term, or a seed
    relation's row over the seed alone, alike in a namespace and at the org layer, where
    `unused` and no row both say not used."""
    kind, name, status = str(row["kind"]), str(row["name"]), str(row["status"])
    seed = kind == "relation_verb" and name in SEED_BY_NAME
    served = served_status(status, seed=seed)
    rel = _relation(row, served)
    if not seed:
        return Term(kind, name, served, "namespace", row=row, relation=rel, fields=row)
    before_hide = _SHOWN.get(status, status)
    copied = before_hide == "pending" or (rel is not None and rel.has_relation_fields())
    return Term(
        kind,
        name,
        served,
        "seed",
        copy_of="seed" if copied else None,
        hidden=is_hidden(status),
        memory_facts=before_hide == "accepted",
        memory_facts_own=before_hide in ("accepted", "unused"),
        row=row,
        relation=rel,
        fields=row,
    )


def _seed_over(org: Mapping[str, Any], own: Mapping[str, Any] | None) -> dict[str, Any]:
    """A seed relation's effective row in a namespace whose org layer sets it (`org`):
    the namespace row's fields over the org row's, each relation field the closest layer's
    that sets one (the seed's, through `relations.inherited`, when neither does), each
    empty text the org's."""
    if own is None:
        return dict(org)
    out = dict(own)
    for f in _SHARED_TEXT:
        out[f] = own.get(f) or org.get(f) or ""
    out["transitive"] = int(bool(own.get("transitive")) or bool(org.get("transitive")))
    if not sets_relation(own):
        out.update({f: org.get(f) for f in RELATION_COLUMNS})
    return out


def _followed(org: Mapping[str, Any], own: Mapping[str, Any]) -> dict[str, Any]:
    """An org term's effective row in a namespace that follows it: the org's shared fields
    with the namespace's code refs, entity spec and added aliases."""
    aliases = list(org.get("aliases") or ())
    aliases += [a for a in own.get("aliases") or () if a not in aliases]
    return {
        **org,
        "code_refs": list(own.get("code_refs") or ()),
        "entity_spec": str(own.get("entity_spec") or ""),
        "aliases": aliases,
    }


def _own_fields(
    org: Mapping[str, Any], own: Mapping[str, Any]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the aliases, the own fields) a namespace row adds to the org term it follows."""
    held = set(org.get("aliases") or ())
    added = tuple(a for a in own.get("aliases") or () if a not in held)
    fields = tuple(
        f
        for f, set_ in (
            ("code_refs", bool(own.get("code_refs"))),
            ("entity", bool(own.get("entity_spec"))),
            ("aliases", bool(added)),
        )
        if set_
    )
    return added, fields


def merge_key(
    kind: str,
    name: str,
    org: Mapping[str, Any] | None,
    own: Mapping[str, Any] | None,
    *,
    layer: Layer = "namespace",
) -> Term | None:
    """The term of one key from the seed, the org layer's row `org` and the scope's row
    `own`; None when no layer holds the key."""
    seed = SEED_BY_NAME.get(name) if kind == "relation_verb" else None
    if org is None or layer == "org":
        if own is not None:
            return _own_term(own, layer=layer)
        return _seed_term(seed) if seed is not None else None
    org_status = str(org["status"])
    if seed is not None:
        return _seed_key(seed, org, own)
    if org_status not in ("accepted", "pending"):
        return _retired_at_org(kind, name, org, own)
    org_served: ServedStatus = "pending" if org_status == "pending" else "accepted"
    if own is None:
        return Term(
            kind,
            name,
            org_served,
            "org",
            relation=_relation(org, org_served),
            fields=org,
            inherited=org,
        )
    status = str(own["status"])
    if status in ("follows", "tombstoned_follows"):
        eff = _followed(org, own)
        added, fields = _own_fields(org, own)
        hidden = status == "tombstoned_follows"
        served: ServedStatus = "tombstoned" if hidden else org_served
        return Term(
            kind,
            name,
            served,
            "org",
            hidden=hidden,
            row=own,
            relation=_relation(eff, served),
            fields=eff,
            inherited=org,
            own_aliases=added,
            own_fields=fields,
        )
    if status in ("accepted", "pending", "tombstoned", "tombstoned_pending"):
        served = served_status(status, seed=False)
        return Term(
            kind,
            name,
            served,
            "org",
            copy_of="org",
            hidden=is_hidden(status),
            row=own,
            relation=_relation(own, served),
            fields=own,
            inherited=org,
        )
    # a status the writes refuse over an org term (`unused`): the row is left out
    return merge_key(kind, name, org, None)


def _retired_at_org(
    kind: str, name: str, org: Mapping[str, Any], own: Mapping[str, Any] | None
) -> Term:
    """An org term the org retired: absent with no namespace row (links keep it retired,
    the list leaves it out), applying nowhere under a follow (`off_at_org: retired`), and
    the namespace's own term under any other row (a former copy, or a term the namespace
    held before the org)."""
    if own is None:
        return Term(
            kind,
            name,
            "tombstoned",
            "org",
            relation=_relation(org, "tombstoned"),
            fields=org,
            inherited=org,
        )
    status = str(own["status"])
    if status in ("follows", "tombstoned_follows"):
        eff = _followed(org, own)
        added, fields = _own_fields(org, own)
        return Term(
            kind,
            name,
            "tombstoned",
            "org",
            hidden=status == "tombstoned_follows",
            row=own,
            relation=_relation(eff, "tombstoned"),
            fields=eff,
            inherited=org,
            off_at_org="retired",
            own_aliases=added,
            own_fields=fields,
        )
    term = _own_term(own, layer="namespace")
    copied = status in ("accepted", "pending", "tombstoned", "tombstoned_pending")
    return replace(term, copy_of="org" if copied else None, inherited=org)


def _seed_key(seed: RelationDef, org: Mapping[str, Any], own: Mapping[str, Any] | None) -> Term:
    """A seed relation in a namespace whose org layer stores a row of it (`org`): hidden
    at the org, or used, not used or copied there."""
    name = seed.name
    org_status = str(org["status"])
    if is_hidden(org_status) and org_status != "tombstoned_pending":
        return _hidden_at_org(seed, org, own)
    live_org = org if org_status in ("accepted", "unused") else None
    mf_org = org_status == "accepted"
    if own is None:
        if live_org is None:
            return replace(_seed_term(seed), inherited=org)
        eff = dict(live_org)
        return Term(
            "relation_verb",
            name,
            "accepted",
            "seed",
            memory_facts=mf_org,
            relation=_relation(eff, "accepted"),
            fields=eff,
            inherited=org,
        )
    status = str(own["status"])
    eff = _seed_over(live_org, own) if live_org is not None else dict(own)
    before_hide = _SHOWN.get(status, status)
    served = served_status(status, seed=True)
    own_sets = sets_relation(own)
    copied = before_hide == "pending" or own_sets
    copy_of: Literal["org", "seed"] | None = None
    if copied:
        copy_of = "org" if own_sets and live_org is not None and sets_relation(live_org) else "seed"
    return Term(
        "relation_verb",
        name,
        served,
        "seed",
        copy_of=copy_of,
        hidden=is_hidden(status),
        memory_facts=mf_org if before_hide == "follows" else before_hide == "accepted",
        memory_facts_own=before_hide in ("accepted", "unused"),
        row=own,
        relation=_relation(eff, served),
        fields=eff,
        inherited=org,
    )


def _hidden_at_org(
    seed: RelationDef, org: Mapping[str, Any], own: Mapping[str, Any] | None
) -> Term:
    """A seed relation the org hides: applying nowhere here (`off_at_org: hidden`), the
    namespace's row kept whole for the org's show, unless that row is a copy (a relation
    field set, not pending), which keeps applying (`org_hidden`)."""
    name = seed.name
    if own is not None:
        status = str(own["status"])
        before_hide = _SHOWN.get(status, status)
        if sets_relation(own) and before_hide != "pending":
            return replace(_own_term(own, layer="namespace"), org_hidden=True, inherited=org)
    return Term(
        "relation_verb",
        name,
        "tombstoned",
        "seed",
        hidden=own is not None and is_hidden(str(own["status"])),
        memory_facts=False,
        row=own,
        relation=replace(seed, status="tombstoned"),
        fields=own,
        inherited=org,
        off_at_org="hidden",
    )


def merge(
    rows: Iterable[Mapping[str, Any]],
    org: Mapping[Key, Mapping[str, Any]] | None = None,
    *,
    layer: Layer = "namespace",
) -> Terms:
    """The merged view of a scope's stored `rows` (one per key) over the org layer's rows
    by key (`org`; none at the org layer) and the seed, inherited spellings a namespace
    spelling folds as shadowed (`_shadow`)."""
    own = {(str(r["kind"]), str(r["name"])): r for r in rows}
    held = org if org is not None and layer == "namespace" else {}
    keys = {("relation_verb", d.name) for d in SEED} | set(held) | set(own)
    by_key: dict[Key, Term] = {}
    for key in keys:
        kind, name = key
        term = merge_key(kind, name, held.get(key), own.get(key), layer=layer)
        if term is not None:
            by_key[key] = term
    if held and own:
        _shadow(by_key, own_spellings(by_key.values()), by_key)
    return _terms(by_key)


def _terms(by_key: dict[Key, Term]) -> Terms:
    """The merged view of `by_key`, with the relation rows this build cannot read."""
    unreadable = sorted(
        t.name
        for t in by_key.values()
        if t.kind == "relation_verb" and t.relation is None and t.fields is not None
    )
    return Terms(MappingProxyType(by_key), tuple(unreadable))


def _spellings(t: Term) -> list[str]:
    """A term's name and served aliases, and a relation's inverse."""
    if t.relation is not None:
        return [s for s, _ in relations.inherited(t.relation).spellings()]
    return [t.name, *((t.fields or {}).get("aliases") or ())]


class _Spelled(NamedTuple):
    """Spellings by `stored_key`, and the verbs' also by stored form, each with the keys
    of the terms that hold it."""

    keys: Mapping[str, tuple[Key, ...]]
    stored: Mapping[str, tuple[Key, ...]]


class OwnWords(NamedTuple):
    """The spellings the namespace holds as its own (`_own_words`), by `stored_key`, and
    the verbs' by stored form, each with how many of its terms hold it."""

    keys: Counter[str]
    stored: Counter[str]


def _own_words(t: Term) -> list[str]:
    """The spellings `t` holds as the namespace's own, as `store.reach_spellings` reads
    them: every spelling of a live row the namespace stores (its own term, a copy of an
    org term or of a seed relation), but only the name of a seed relation's row that copies
    no relation field and only the aliases a follow of an org term adds; none of a term it
    stores no row of, hides, or that applies nowhere."""
    if t.row is None or t.status == "tombstoned":
        return []
    if t.origin == "org" and t.copy_of is None:
        return list(t.own_aliases)
    if t.origin == "seed" and not sets_relation(t.row):
        return [t.name]
    return _spellings(t)


def own_spellings(terms: Iterable[Term]) -> OwnWords:
    """The spellings the namespace holds as its own among `terms` (`_own_words`)."""
    own = OwnWords(Counter(), Counter())
    for t in terms:
        for s in _own_words(t):
            own.keys[stored_key(s)] += 1
            if t.kind == "relation_verb":
                own.stored[relation_map.stored_form(s)] += 1
    return own


def _shadowable(t: Term) -> bool:
    """Whether the org layer brings the term, and a namespace spelling may shadow it: an
    org term or a seed relation the org sets or uses, not the namespace's own or a copy."""
    return t.inherited is not None and t.origin != "namespace" and t.copy_of is None


def _inherited_spellings(terms: Mapping[Key, Term]) -> _Spelled:
    """The spellings of every term the org layer brings, each with the keys that hold it:
    what a namespace's spellings are probed against (`derive`)."""
    keys: dict[str, list[Key]] = {}
    stored: dict[str, list[Key]] = {}
    for key, t in terms.items():
        if not _shadowable(t):
            continue
        for s in _spellings(t):
            keys.setdefault(stored_key(s), []).append(key)
            if t.kind == "relation_verb":
                stored.setdefault(relation_map.stored_form(s), []).append(key)
    return _Spelled(
        MappingProxyType({k: tuple(v) for k, v in keys.items()}),
        MappingProxyType({k: tuple(v) for k, v in stored.items()}),
    )


def _shadow(by_key: dict[Key, Term], own: OwnWords, keys: Iterable[Key]) -> None:
    """Shadowing, the namespace's spellings winning: each spelling the org layer brings
    (an org term's, or a seed relation's the org sets or uses) among the terms of `keys`
    that folds as a spelling the namespace holds as its own (`own`, `_own_words`), in
    `key_text` space or, for a verb, in stored form, is dropped from the inherited term
    and named in its `shadowed`; one whose name folds so is `excluded`. A term is never
    shadowed by the aliases its own follow adds. Settled here, never refused: an org write
    cannot break a namespace (R18)."""
    if not own.keys:
        return
    for key in list(keys):
        t = by_key[key]
        if not _shadowable(t):
            continue
        verb = t.kind == "relation_verb"
        # the aliases a follow of the term adds are the namespace's, and shadow none of it
        mine = own_spellings([t])

        def hit(s: str, verb: bool = verb, mine: OwnWords = mine) -> bool:
            if (folded := stored_key(s)) in own.keys and folded not in mine.keys:
                return True
            if not verb:
                return False
            form = relation_map.stored_form(s)
            return form in own.stored and form not in mine.stored

        if hit(t.name):
            by_key[key] = replace(t, excluded=True, shadowed=(t.name,))
            continue
        lost = tuple(s for s in _spellings(t)[1:] if hit(s))
        if not lost:
            continue
        fields = dict(t.fields or {})
        fields["aliases"] = [a for a in fields.get("aliases") or () if a not in lost]
        rel = t.relation
        if rel is not None:
            served = relations.inherited(rel)
            rel = replace(
                served,
                aliases=tuple(a for a in served.aliases if a not in lost),
                inverse="" if served.inverse in lost else served.inverse,
            )
            if rel.inverse == "" and served.inverse:
                fields["inverse"] = ""
        by_key[key] = replace(t, relation=rel, fields=fields, shadowed=lost)


# The terms of a namespace with no row: the seed relations alone.
SEED_TERMS: Final = merge(())


def split(
    rows: Iterable[Mapping[str, Any]], *, layer: Layer = "namespace"
) -> tuple[list[Mapping[str, Any]], dict[Key, Mapping[str, Any]]]:
    """A read's rows, each with its namespace, as (the scope's rows, the org layer's by
    key); at the org layer every row is the scope's."""
    own: list[Mapping[str, Any]] = []
    org: dict[Key, Mapping[str, Any]] = {}
    for r in rows:
        if layer == "namespace" and r.get("namespace") == ORG_LAYER:
            org[(str(r["kind"]), str(r["name"]))] = r
        else:
            own.append(r)
    return own, org


def delivered(
    rows: Iterable[Mapping[str, Any]], terms: Terms, *, layer: Layer = "namespace"
) -> list[Mapping[str, Any]]:
    """The rows a scope's vocabulary compiles from its rows and its org layer's (each with
    its namespace; at the org layer every row is the scope's), decided by its merged view
    `terms` (the cached snapshot's), which
    knows every row of both layers, the ones the read leaves out included (a term with no
    notes may still shadow an inherited spelling): a row of its own term, or of a copy,
    as stored; an inherited term that applies here (`Term.applies`) as its effective row,
    accepted, the spellings a namespace term shadows dropped; one hidden, retired,
    shadowed, pending or not inherited here (a code namespace's view holds no org term)
    gives none."""
    own, org = split(rows, layer=layer)
    by_key = {(str(r["kind"]), str(r["name"])): r for r in own}
    out: list[Mapping[str, Any]] = []
    for key in sorted(by_key.keys() | org.keys()):
        row, held = by_key.get(key), org.get(key)
        t = terms.get(*key)
        if t is None or t.inherited is None or t.origin == "namespace" or t.copy_of:
            # the namespace's own term, a seed relation's row the org sets nothing of, or a
            # copy: its row applies by itself (the compile reads its status)
            if row is not None:
                out.append(row)
            continue
        if not t.applies:
            continue
        term = merge_key(key[0], key[1], held, row)
        assert term is not None and term.fields is not None  # the view holds the key
        fields = dict(term.fields)
        if t.shadowed:
            fields["aliases"] = [a for a in fields.get("aliases") or () if a not in t.shadowed]
            if fields.get("inverse") in t.shadowed:
                fields["inverse"] = ""
        out.append({**fields, "status": "accepted"})
    return out


@dataclass(frozen=True, slots=True)
class OntologySnapshot:
    """What every reader of a namespace's vocabulary reads, built from one statement."""

    # links: the seed merged under the namespace's and the org's relations, every status
    relations: RelationIndex
    # the relations memory facts use, in their stored form (`Terms.memory_fact_defs`)
    relation_map: RelationMap
    # every term with its layer state
    terms: Terms = field(default_factory=lambda: SEED_TERMS)
    # the accepted and pending entity types, by name and alias
    types: TypeTree = type_tree.EMPTY
    # the accepted entity types whose spec this build reads: the namespace's entity kinds
    entity_kinds: Mapping[str, EntitySpec] = field(default_factory=dict)
    # entity types whose spec this build cannot read, left out of `entity_kinds`
    unread_specs: tuple[str, ...] = ()
    # what memory extraction may offer (`ontology_offer.offer`)
    offerable: Offerable = ontology_offer.NOTHING
    # each spelling of the namespace's pending and retired verbs -> its state, by
    # `key_text` and by stored form apart: one spelling's key may be another's stored
    # form ("found by" keys as `found_by`, the stored form of "founded by"). Pending first
    # where both claim one.
    states_by_key: Mapping[str, RelationState] = field(default_factory=dict)
    states_by_stored: Mapping[str, RelationState] = field(default_factory=dict)
    # whether the org layer holds a row (a term, or a use or hide of a seed relation)
    org_layer: bool = False

    @property
    def cold(self) -> bool:
        """Whether the namespace accepts no entity type and memory facts use no verb: a
        write gets no notes."""
        return not self.relation_map.defs and self.types.empty

    def relation_state(self, spelling: str, stored: str) -> RelationState | None:
        """Whether a verb spelled `spelling`, by `key_text` or by its stored form `stored`
        (`lemma_relation`, which the caller has), is one of the namespace's pending or
        retired verbs; None for neither."""
        return self.states_by_key.get(key_text(spelling)) or self.states_by_stored.get(stored)


@dataclass(frozen=True, slots=True)
class OrgBase:
    """What every namespace of an org shares: the org layer's rows by key, and the seed and
    those rows as a namespace with no row reads them. `shared` is that namespace's
    snapshot, one object for every such namespace of the org; `spelled` the spellings of
    its inherited terms, which a namespace's own spellings may shadow; `fingerprint` that
    of the rows it was built from (`store.read_org_rows`)."""

    shared: OntologySnapshot
    org: Mapping[Key, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    fingerprint: int = 0
    spelled: _Spelled = _Spelled(MappingProxyType({}), MappingProxyType({}))


def build_base(org_rows: Iterable[Mapping[str, Any]] = (), *, fingerprint: int = 0) -> OrgBase:
    """The base of an org whose layer holds `org_rows` (none: the seed's, whose relation
    map is the identity, as memory facts use no seed relation by default)."""
    org = MappingProxyType({(str(r["kind"]), str(r["name"])): r for r in org_rows})
    if not org:
        shared = OntologySnapshot(
            relations=relations.index(()), relation_map=relation_map.IDENTITY, terms=SEED_TERMS
        )
        return OrgBase(shared)
    terms = merge((), org)
    spelled = _inherited_spellings(terms.by_key)
    return OrgBase(_snapshot(terms, org_layer=True), org, fingerprint, spelled)


def lay(base: OrgBase, rows: Iterable[Mapping[str, Any]]) -> Terms:
    """The terms of a namespace whose stored rows are `rows`, one per key, over `base`.
    Only the keys `rows` hold are merged again, over the base's terms, and only the
    inherited terms a spelling of the namespace's own hits are shadowed (`OrgBase.spelled`):
    the merge costs the namespace's rows, not the org's. Every other term is the base's own
    object, which a write's view tells its changed keys by (`LayersView._changed`)."""
    rows = list(rows)
    if not rows:
        return base.shared.terms
    if not base.org:
        return merge(rows)
    keys = {(str(r["kind"]), str(r["name"])) for r in rows}
    by_key = dict(base.shared.terms.by_key)
    for r in rows:
        kind, name = str(r["kind"]), str(r["name"])
        term = merge_key(kind, name, base.org.get((kind, name)), r)
        if term is not None:
            by_key[(kind, name)] = term
    own = own_spellings(by_key[key] for key in keys)
    hit = {k for s in own.keys for k in base.spelled.keys.get(s, ())}
    hit |= {k for s in own.stored for k in base.spelled.stored.get(s, ())}
    hit |= keys
    _shadow(by_key, own, hit)
    return _terms(by_key)


def place(
    by_key: dict[Key, Term],
    base: OrgBase,
    own: OwnWords,
    row_of: Callable[[Key], Mapping[str, Any] | None],
    key: Key,
    term: Term,
) -> list[tuple[Key, Term | None, Term]]:
    """Puts a namespace row's term (`term_of`, not shadowed) at `key` of `by_key`, its
    terms laid over `base`, and shadows again every term that moves: this one, and the
    inherited terms spelled as a spelling it takes into or leaves out of the namespace's
    own (`own`, kept here; `OrgBase.spelled`), each merged again over its row (`row_of`).
    What `lay` would make of the rows, at the cost of the moved keys. Each term it set,
    as (key, term before, term now)."""
    was = by_key.get(key)
    left = own_spellings([was] if was is not None else [])
    took = own_spellings([term])
    for counts, added, dropped in zip(own, took, left, strict=True):
        counts.update(added)
        counts.subtract(dropped)
        for s in dropped:
            if counts[s] <= 0:
                del counts[s]
    moved = {k for s in left.keys.keys() ^ took.keys.keys() for k in base.spelled.keys.get(s, ())}
    moved |= {
        k for s in left.stored.keys() ^ took.stored.keys() for k in base.spelled.stored.get(s, ())
    }
    moved.discard(key)
    before = {k: by_key.get(k) for k in (key, *moved)}
    by_key[key] = term
    for k in moved:
        if (again := merge_key(*k, base.org.get(k), row_of(k))) is not None:
            by_key[k] = again
    _shadow(by_key, own, before)
    return [(k, before[k], by_key[k]) for k in before]


def derive(base: OrgBase, rows: Iterable[Mapping[str, Any]]) -> OntologySnapshot:
    """The snapshot of a namespace whose stored rows are `rows`, one per key, over `base`
    (`lay`); the base's own with none."""
    rows = list(rows)
    if not rows:
        return base.shared
    return _snapshot(lay(base, rows), org_layer=bool(base.org))


def _snapshot(terms: Terms, *, org_layer: bool) -> OntologySnapshot:
    """The snapshot every reader reads, from the merged terms."""
    links = terms.link_defs()
    # A derived rule is no memory verb: its state says nothing of a fact's verb.
    stated = [relations.inherited(d) for d in links if not d.derived]
    kinds, unread = _entity_kinds(terms)
    types = type_tree.build(
        TypeEntry(
            t.name,
            t.status,
            tuple(t.fields.get("aliases") or ()),
            str(t.fields.get("parent_type") or ""),
        )
        for t in terms.by_key.values()
        if t.kind == "entity_type" and t.fields is not None and not t.excluded
    )
    index = relations.index(links, unreadable=terms.unreadable)
    if types.subtypes:
        # A link's `entity:<type>` end passes an endpoint list naming a type above it.
        index = replace(index, subtypes=type_tree.endpoint_subtypes(types))
    return OntologySnapshot(
        terms=terms,
        relations=index,
        relation_map=relation_map.build(terms.memory_fact_defs()),
        types=types,
        entity_kinds=MappingProxyType(kinds),
        unread_specs=unread,
        offerable=_offerable(terms, types),
        states_by_key=_relation_states(stated, key_text),
        states_by_stored=_relation_states(stated, relation_map.stored_form),
        org_layer=org_layer,
    )


def _offerable(terms: Terms, types: TypeTree) -> Offerable:
    """What memory extraction may offer: the accepted entity types, each with its parent type
    as the tree links it, and the verbs memory facts use, the namespace's and the org's own
    but their derived rules, whose names compute links at read, and a seed relation only
    while memory facts use it and it applies, so a row of another state (`follows`,
    `unused`) offers nothing, as no row does. A verb matches by its served aliases (the
    seed's where its row follows the seed)."""
    return ontology_offer.build(
        (
            (
                t.name,
                served_description(t.fields),
                tuple(t.fields.get("aliases") or ()),
                types.parent.get(t.name, ""),
            )
            for t in terms.accepted("entity_type")
            if t.fields is not None
        ),
        (
            (t.name, relations.inherited(t.relation).aliases if t.relation else ())
            for t in terms.accepted("relation_verb")
            if t.fields is not None
            and not t.fields.get("derived_json")
            and (t.origin != "seed" or t.memory_facts)
        ),
    )


def _entity_kinds(terms: Terms) -> tuple[dict[str, EntitySpec], tuple[str, ...]]:
    """The accepted entity types' specs by kind, and the kinds whose spec this build
    cannot read, which are left out, as a type with no spec: no record of one is written."""
    kinds: dict[str, EntitySpec] = {}
    unread: list[str] = []
    for t in terms.accepted("entity_type"):
        raw = str((t.fields or {}).get("entity_spec") or "")
        if not raw:
            continue
        if (spec := stored_spec(raw)) is not None:
            kinds[t.name] = spec
        else:
            unread.append(t.name)
    return kinds, tuple(unread)


def _relation_states(
    defs: Iterable[RelationDef], keyed: Callable[[str], str]
) -> Mapping[str, RelationState]:
    """Each spelling of the pending and retired verbs among `defs`, by `keyed` of it
    (`key_text` or the stored form), with its state; a key both claim reads as pending."""
    states: dict[str, RelationState] = {}
    for d in defs:
        state: RelationState | None = (
            "pending" if d.status == "pending" else "retired" if d.status == "tombstoned" else None
        )
        if state is None:
            continue
        for spelling, _ in d.spellings():
            if (key := keyed(spelling)) and states.get(key) != "pending":
                states[key] = state
    return MappingProxyType(states)


# ─── Writes ────────────────────────────────────────────────────────────────


class Refused(NamedTuple):
    """Why a change of an inherited term is refused."""

    reason: Literal[
        "inherited_term",
        "not_copied",
        "not_hidden",
        "pending_copy",
        "memory_facts_seed_only",
        "not_inherited",
    ]
    # inherited_term: the set_inherited action the status sent asks for
    action: Literal["hide", "show", ""] = ""


def at_layer(status: str, layer: Layer) -> str:
    """The status a scope stores for a seed relation's state: under `_org`, where above
    is only the seed's default, `follows` is `unused`."""
    return _AT_ORG.get(status, status) if layer == "org" else status


def register_status(
    stored: str | None, sent: ServedStatus | None, *, layer: Layer = "namespace"
) -> str | Refused:
    """The status a register of a seed relation's name stores, from the status of the
    scope's own row (None for no row) and the status sent (None when left out). A stored
    row keeps its status, and a status sent that differs from the one that row serves asks
    for a hide or a show (`inherited_term`). The comparison reads no org row: of a seed
    relation the org hides, the `tombstoned` the list serves for the org's hide alone, sent
    back, asks for a hide in the namespace. The one status a register changes is a pending
    copy's, which it accepts: the row then follows and applies. A new row follows the
    default (the org layer's use in a namespace, not used at the org), or, sent `pending`,
    is a pending copy: while it is stored the seed relation does not apply in the
    namespace, so a link under one of its names is refused, until a register accepts the
    copy or a follow drops it. Sent `tombstoned`, a new row asks for a hide."""
    if stored is None:
        if sent in (None, "accepted"):
            return at_layer("follows", layer)
        return "pending" if sent == "pending" else Refused("inherited_term", "hide")
    served = served_status(stored, seed=True)
    if sent is None or sent == served:
        return stored
    if stored == "pending" and sent == "accepted":
        return at_layer("follows", layer)
    return Refused("inherited_term", "show" if served == "tombstoned" else "hide")


def register_org_status(
    stored: str | None, sent: ServedStatus | None, *, follows: bool, org_status: str
) -> str | Refused:
    """The status a namespace's register of an org term's name stores, from the stored
    row's status (None for no row), the status sent (None when left out), whether the
    shared fields it stores equal the org's (`follows`) and the org row's status. An
    unsent status keeps the layer state: a follow while the fields stay the org's, else a
    copy at the status the term had; a hidden term keeps its hidden family. A status sent
    that hides or shows the term asks for that action (`inherited_term`); one that moves a
    term between accepted and pending makes a copy at it."""
    hidden = stored is not None and is_hidden(stored)
    served: ServedStatus
    if hidden:
        served = "tombstoned"
    elif stored in ("accepted", "pending"):
        served = "pending" if stored == "pending" else "accepted"
    else:
        served = "pending" if org_status == "pending" else "accepted"
    if sent is not None and sent != served:
        if sent == "tombstoned":
            return Refused("inherited_term", "hide")
        if hidden:
            return Refused("inherited_term", "show")
        return sent
    if hidden:
        # a hidden follow whose fields now differ is a hidden copy; a hidden copy keeps
        # whether it was pending
        if follows:
            return "tombstoned_follows"
        return "tombstoned" if stored == "tombstoned_follows" else str(stored)
    return "follows" if follows else served


_CLEARED: Final[Mapping[str, Any]] = MappingProxyType(
    {
        "inverse": "",
        "direction": None,
        "authority_class": "",
        "from_types": (),
        "to_types": (),
        "attributes": (),
        "aliases": (),
    }
)


def cleared(rel: RelationDef) -> RelationDef:
    """`rel` with every relation field at its default: it follows the seed of its name."""
    return replace(rel, **_CLEARED)


def follows_seed(candidate: RelationDef, base: RelationDef | None = None) -> RelationDef:
    """A seed relation's definition as a register stores it: relation fields equal to the
    inherited ones (`base`, the org's where its layer sets them, else the seed's) are left
    at their defaults, so a copy edited back to them follows again. Any other relation as
    it is."""
    seed = base or SEED_BY_NAME.get(candidate.name)
    if seed is None or candidate.name not in SEED_BY_NAME or not candidate.has_relation_fields():
        return candidate
    same = all(getattr(candidate, f) == getattr(seed, f) for f in _CLEARED)
    return cleared(candidate) if same else candidate


def _shared_form(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Shared fields as a document holds them, each at its default left out."""
    return ontology_hash.form(dict(fields))


def inherited_fields(
    kind: str, name: str, org: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """The shared fields, as they are now, of the term a namespace inherits under the key,
    each at its default left out, as a document holds them (`ontology_doc`): an org term's
    from its org row `org`, uncut; a seed relation's from the seed, under the org row's
    description, usage notes and relation fields where that row sets them (also when it
    hides the relation, for a copy kept under the hide). None for a key that names no
    inherited term, and for an org term the org retired."""
    seed = SEED_BY_NAME.get(name) if kind == "relation_verb" else None
    if seed is None:
        if org is None or str(org["status"]) not in ("accepted", "pending"):
            return None
        return _shared_form(org_shared(org))
    fields: dict[str, Any] = {
        "aliases": list(seed.aliases),
        "description": seed.description,
        "cardinality": seed.cardinality,
        "transitive": seed.transitive,
        "inverse": seed.inverse,
        "direction": relations.direction_text(seed.direction),
        "authority_class": seed.authority_class,
        "from_types": list(seed.from_types),
        "to_types": list(seed.to_types),
        "attributes": json.loads(relations.attributes_json(seed.attributes)),
    }
    if org is not None:
        shared = org_shared(org)
        for f in ("description", "usage_notes", "cardinality"):
            if shared.get(f):
                fields[f] = shared[f]
        if sets_relation(org):
            fields.update({f: shared[f] for f in RELATION_COLUMNS})
    return _shared_form(fields)


def org_shared(row: Mapping[str, Any]) -> dict[str, Any]:
    """The fields an org row shares with the namespaces that follow it, as a register
    compares them: every field but the namespace's own (`OWN_ORG_FIELDS`), with the org's
    aliases and its derived rule, so a namespace's other rule is a copy."""
    try:
        attributes = json.loads(str(row.get("attributes") or "[]"))
    except ValueError:
        attributes = str(row.get("attributes"))
    return {
        "description": str(row.get("description") or ""),
        "usage_notes": str(row.get("usage_notes") or ""),
        "cardinality": str(row.get("cardinality") or ""),
        "transitive": bool(row.get("transitive")),
        "parent_type": str(row.get("parent_type") or ""),
        "inverse": str(row.get("inverse") or ""),
        "direction": str(row.get("direction") or ""),
        "authority_class": str(row.get("authority_class") or ""),
        "from_types": list(row.get("from_types") or ()),
        "to_types": list(row.get("to_types") or ()),
        "attributes": attributes,
        "aliases": list(row.get("aliases") or ()),
        "derived": ontology_hash.parsed(row.get("derived_json")),
    }


def follows_org(
    candidate: Mapping[str, Any], org: Mapping[str, Any], shadowed: Collection[str] = ()
) -> bool:
    """Whether a namespace row `candidate`, its unsent fields filled, keeps following the
    org term of row `org`: every shared field equal to the org's, its aliases holding every
    one of the org's (the rest are the namespace's own). Removing an org alias makes a
    copy. The org's spellings a namespace term shadows there (`shadowed`) count as held:
    the term is served without them, so a save of what was served still follows."""
    mine, theirs = org_shared(candidate), org_shared(org)
    if not set(theirs.pop("aliases")) <= set(mine.pop("aliases")) | set(shadowed):
        return False
    if not mine["inverse"] and theirs["inverse"] in shadowed:
        mine["inverse"] = theirs["inverse"]
    return mine == theirs


def followed_fill(org: Mapping[str, Any], own: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The fields a namespace's register of an org term keeps where it sends none: with no
    row or a follow row, the org's with the namespace's own (`_followed`); with a copy, the
    copy's."""
    if own is not None and str(own["status"]) not in ("follows", "tombstoned_follows"):
        return own
    return _followed(org, own or {})


def as_follow(candidate: Mapping[str, Any], org: Mapping[str, Any]) -> dict[str, Any]:
    """The row a namespace stores to follow the org term of row `org`: `candidate`'s own
    fields (code refs, entity spec, the aliases the org does not hold) with every shared
    field at its default, so later org changes reach it."""
    held = set(org.get("aliases") or ())
    return {
        **candidate,
        "description": "",
        "usage_notes": "",
        "cardinality": "",
        "transitive": 0,
        "parent_type": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "derived_json": "",
        "aliases": [a for a in candidate.get("aliases") or () if a not in held],
    }


def layer_effect(term: Term | None) -> Literal["follows", "copies"] | None:
    """Whether a row over an inherited term (a seed relation's, an org term's) follows the
    inherited fields or copies them; None for an own term."""
    if term is None or term.origin == "namespace":
        return None
    return "copies" if term.copy_of else "follows"


class Moved(NamedTuple):
    """What an action stores: the row's new status, and whether the row drops the fields
    it shares (a seed relation's relation fields, an org term's shared fields) so that it
    follows the inherited ones."""

    status: str
    follow: bool = False


def transition(term: Term, action: Action, *, layer: Layer = "namespace") -> Moved | Refused | None:
    """What `action` does to the inherited `term`; None when the term already has the
    asked state, so nothing is stored. Each action changes one state: follow drops the
    shared fields, hide and show turn the term off and on here, and the memory-facts
    actions set whether memory facts use a seed relation, on a live row or a hidden one. A
    pending copy does not apply yet, so the memory-facts actions refuse it, hidden or not,
    until a register accepts it. An org term takes no memory-facts action: it is used
    while accepted. A seed relation the org hides refuses every action where the namespace
    keeps no copy of it, and the follow of a copy of it (`not_inherited`). Under `_org` a
    seed relation's `follows` is stored as `unused`."""
    if term.origin == "org":
        return _org_term_transition(term, action)
    moved = _seed_transition(term, action)
    if isinstance(moved, Moved) and layer == "org":
        return moved._replace(status=at_layer(moved.status, layer))
    return moved


def _org_term_transition(term: Term, action: Action) -> Moved | Refused | None:
    """`transition` of an org term: a follow (no row, `follows`), a copy, hidden, or a
    follow of a term the org retired (stale)."""
    if action in MEMORY_FACTS_ACTIONS:
        return Refused("memory_facts_seed_only")
    status = str(term.row["status"]) if term.row is not None else None
    hidden = status is not None and is_hidden(status)
    if action == "follow":
        if hidden or term.copy_of is None or term.off_at_org is not None:
            return Refused("not_copied")
        return Moved("follows", follow=True)
    if action == "hide":
        return None if hidden else Moved(_HIDDEN[status or "follows"])
    return Moved(_SHOWN[status]) if status in _SHOWN else Refused("not_hidden")


def _seed_transition(term: Term, action: Action) -> Moved | Refused | None:
    """`transition` of a seed relation. One the org hides that the namespace keeps no copy
    of applies nowhere here, so no action of the namespace changes it: its row waits whole
    for the org's show. A copy of one the org hides (`org_hidden`), shown or hidden here,
    has nothing to follow until the org shows it: dropping the copy would leave the
    relation applying nowhere."""
    if term.off_at_org == "hidden" or (action == "follow" and term.org_hidden):
        return Refused("not_inherited")
    status = str(term.row["status"]) if term.row is not None else None
    hidden = status is not None and is_hidden(status)
    if action == "follow":
        if hidden or term.copy_of is None or status is None:
            return Refused("not_copied")
        return Moved("follows" if status == "pending" else status, follow=True)
    if action == "hide":
        return None if hidden else Moved(_HIDDEN[status or "follows"])
    if action == "show":
        return Moved(_SHOWN[status]) if status in _SHOWN else Refused("not_hidden")
    if status in ("pending", "tombstoned_pending"):
        # Any status stored here would make the unreviewed copy apply, at once or once shown.
        return Refused("pending_copy")
    live, off = _USE[action]
    wanted = off if hidden else live
    if status == wanted or (status is None and action == "inherit_memory_facts"):
        return None
    return Moved(wanted)


def drops_org_hidden_copy(before: Term, after: Term) -> bool:
    """Whether a write that stores `after` over `before`, a namespace's copy of a seed
    relation the org hides (`org_hidden`), drops the copy and leaves the relation shown
    here: the org's hide then applies, and the relation applies nowhere in the namespace
    though the row asks it to. A row hidden here asks for that, so it may drop the copy."""
    return before.org_hidden and not after.copy_of and not after.hidden


def folds(rel: RelationDef) -> list[tuple[str, bool]]:
    """(spelling, inverse) of each spelling a seed relation's memory-facts use reads as the
    relation besides its name: its aliases, and its inverse, read from the other end."""
    out = [(a, False) for a in rel.aliases]
    if rel.inverse and rel.inverse != rel.name:
        out.append((rel.inverse, True))
    return out


# ─── Warnings ──────────────────────────────────────────────────────────────

# What a cut chain of parent types says, by why it is cut (`type_tree.Broken`).
_BROKEN: Final = {
    "parent": (
        "{name}'s parent type {parent} is not an accepted entity type, so {name} reads as a "
        "top-level type, and relations whose endpoint types name {parent} leave it out. "
        "Accept or restore {parent}, or choose another parent type."
    ),
    "cycle": (
        "{name}'s parent types lead back to {name} through {parent}, so {name} reads as a "
        "top-level type. Choose another parent type for one of the types on that loop."
    ),
    "deep": (
        "{chain} puts more than 3 parent types above {name}, so relations whose endpoint "
        "types name a type above {top} leave it out. Choose another parent type."
    ),
}


def term_warnings(snap: OntologySnapshot) -> dict[tuple[str, str], list[tuple[str, str]]]:
    """(code, text) of each problem of a term, by key, read from the snapshot's structures
    and folding nothing: verbs whose spellings are stored as one verb
    (`relation_lemma_collision`), entity types that share a spelling (`alias_ambiguous`),
    entity types whose chain of parent types is cut (`parent_type_chain_broken`), and
    inherited terms a namespace spelling shadows (`alias_shadowed`)."""
    out: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for name, why in sorted(snap.types.broken.items()):
        term = snap.terms.get("entity_type", name)
        chain = snap.types.chain(name)
        text = _BROKEN[why].format(
            name=name,
            parent=str((term.fields or {}).get("parent_type") or "") if term else "",
            chain=" > ".join(reversed(chain)),
            # the highest type the tree still counts it below (`expand`)
            top=chain[: MAX_ABOVE + 1][-1],
        )
        out.setdefault(("entity_type", name), []).append(("parent_type_chain_broken", text))
    for stored, names in sorted(snap.relation_map.collisions.items()):
        for name in dict.fromkeys(names):
            others = [n for n in names if n != name]
            whom = " and ".join(others) if others else "another of its own spellings"
            text = (
                f"{name} and {whom} are stored as the same verb, {stored}: memory facts read "
                "that verb under neither name. Change one of the spellings."
            )
            out.setdefault(("relation_verb", name), []).append(("relation_lemma_collision", text))
    for spelling, names in sorted(snap.types.ambiguous.items()):
        for name in names:
            rest = " and ".join(n for n in names if n != name)
            text = (
                f"{name} and {rest} both answer to {spelling}: a write naming it types the "
                "entity as neither. Remove the alias from one of them."
            )
            out.setdefault(("entity_type", name), []).append(("alias_ambiguous", text))
    for key, t in sorted(snap.terms.by_key.items()):
        if t.shadowed:
            out.setdefault(key, []).append(("alias_shadowed", _shadowed_text(t)))
    return out


def _shadowed_text(t: Term) -> str:
    """What a term whose inherited spellings a namespace spelling shadows says."""
    where = "the org" if t.origin == "org" else "the seed"
    if t.excluded:
        return (
            f"{t.name} comes from {where}, and a term of this namespace already matches its "
            "name, so it applies nowhere here. Rename or retire the namespace's term to use "
            f"{t.name}, or hide {t.name}."
        )
    listed = ", ".join(t.shadowed)
    return (
        f"{listed} of {t.name} also match a term of this namespace, which keeps them; {t.name} "
        "is read without them here."
    )


def section_warnings(snap: OntologySnapshot, namespace: str) -> list[tuple[str, str]]:
    """(code, text) of a problem of the namespace's vocabulary as a whole: more accepted
    entity types than memory extraction offers per input (`types_over_offer`)."""
    accepted = len(snap.types.accepted)
    if accepted <= OFFERED_ONTOLOGY_NAMES:
        return []
    text = (
        f"Extraction offers up to {OFFERED_ONTOLOGY_NAMES} types per input, those the input "
        f"names first. {namespace} accepts {accepted}. Retire types you don't need, or add "
        "aliases that inputs use, so the right ones come first."
    )
    return [("types_over_offer", text)]
