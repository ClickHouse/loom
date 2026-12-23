"""The relation map: each accepted relation verb's spellings (its name, its inverse and its
aliases) in the form the triple writer stores them, so what the registry declares about a
verb (its cardinality, whether a closure walks it) reaches every triple stored under one
of its spellings.

The stored form is `lemma_relation`'s: `founded_by` and `founded by` are both `found_by`.
A stored form two verbs claim, or one verb in both orientations, is a collision: it is
left out of the map, so neither verb reads it and its triples are read as stored.

A register checks a new spelling against `spelling_claims` instead: every accepted or
pending verb's spellings by stored form, collisions included, since a pending verb's facts
would share the form once it is accepted.

Pure. `namespace_ontology` builds one map per ontology snapshot from the namespace's own
relation verbs, so a seed relation counts only once the namespace registers it, and the
register builds the claims from the rows it read under the scope's claim.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType
from typing import Literal

from server.identity.domain.relations import RelationDef
from server.memory.domain.graph_quality import CARDINALITY_MANY, CARDINALITY_ONE, lemma_relation

Role = Literal["name", "alias", "inverse"]
# A verb's spelling with what it is to that verb: (verb name, spelling, role).
Spelled = tuple[str, str, Role]


@lru_cache(maxsize=65_536)
def stored_form(spelling: str) -> str:
    """A registry spelling as the triple writer stores it (`lemma_relation`). Memoised:
    every snapshot build stems the same few names again. The cache keeps each argument,
    so it takes only spellings a register stored (at most 200 characters, `NAME_RE` for a
    relation with fields); a spelling a caller sends is stemmed with `lemma_relation`."""
    return lemma_relation(spelling)


@dataclass(frozen=True, slots=True)
class Resolved:
    canonical: str  # the registered name
    inverse: str  # the registered inverse name; "" for none
    is_inverse: bool  # the spelling reads the relation from its other end
    via: Literal["name", "alias", "inverse"]


@dataclass(frozen=True, slots=True)
class Collision:
    """Why a register refuses a relation verb's spelling (`SpellingClaims.collides`)."""

    reason: Literal["relation_spelling_taken", "relation_name_unstorable"]
    spelling: str  # the spelling refused
    field: str  # where the request holds it: name, inverse or aliases[i]
    stored: str  # the form the triple writer would store it in
    # relation_spelling_taken: the verb that holds the form, and its spelling stored so
    other: str = ""
    other_spelling: str = ""
    role: Role | None = None


@dataclass(frozen=True, slots=True)
class RelationMap:
    # stored form -> (registered name, whether the form reads the relation from its other end)
    by_stored: Mapping[str, tuple[str, bool]]
    # registered name -> the stored forms read as stated: its name's and its aliases'
    forward: Mapping[str, frozenset[str]]
    # the accepted definitions, by registered name
    defs: Mapping[str, RelationDef]
    # stored form -> the names of the verbs claiming it; in none of the maps above
    collisions: Mapping[str, tuple[str, ...]]
    # `cardinality()`, built once with the map: every write with relations reads it
    _cardinality: Mapping[str, str] = field(repr=False)

    def resolve(self, stored: str) -> Resolved | None:
        """The accepted verb with a spelling stored as `stored` (`lemma_relation` of the
        spelling sent), with the orientation it reads; None for a form no accepted verb
        holds, or a collision."""
        hit = self.by_stored.get(stored)
        if hit is None:
            return None
        name, is_inverse = hit
        via: Literal["name", "alias", "inverse"] = (
            "inverse" if is_inverse else "name" if stored == stored_form(name) else "alias"
        )
        return Resolved(name, self.defs[name].inverse, is_inverse, via)

    def cardinality(self) -> Mapping[str, str]:
        """The declared cardinality of each stored form of an accepted verb's name and
        aliases. An inverse form is left out: cardinality holds per stored subject, and a
        triple stored under the inverse has the other end as its subject."""
        return self._cardinality


@dataclass(frozen=True, slots=True)
class SpellingClaims:
    """The stored forms a register's new spelling may not take (`spelling_claims`)."""

    # stored form -> the spellings of accepted or pending verbs stored so, collisions included
    by_stored: Mapping[str, tuple[Spelled, ...]]

    def collides(self, candidate: RelationDef, *, known: Collection[str] = ()) -> Collision | None:
        """Why `candidate`, as the registry serves it, may not be stored, or None: a spelling
        stored as one character or none (the writer keeps no such verb), as a form another
        accepted or pending verb holds, or as a form `candidate` reads from both ends. The
        spellings in `known`, those the stored term already spells, are not checked again,
        so a collision stored before this check never blocks an edit of the term."""
        spelled = _fields(candidate)
        forms: dict[str, list[tuple[str, bool, str]]] = {}
        for spelling, is_inverse, at in spelled:
            forms.setdefault(stored_form(spelling), []).append((spelling, is_inverse, at))
        for spelling, is_inverse, at in spelled:
            if spelling in known:
                continue
            stored = stored_form(spelling)
            if len(stored) <= 1:
                return Collision("relation_name_unstorable", spelling, at, stored)
            # Read as stated and from the other end at once, the form has no orientation.
            twin = next((o for o in forms[stored] if o[1] != is_inverse), None)
            others = (c for c in self.by_stored.get(stored, ()) if c[0] != candidate.name)
            taken = (
                (candidate.name, twin[0], _role_at(twin[2]))
                if twin is not None
                else min(others, default=None)
            )
            if taken is not None:
                verb, other, role = taken
                return Collision("relation_spelling_taken", spelling, at, stored, verb, other, role)
        return None


def _fields(rel: RelationDef) -> list[tuple[str, bool, str]]:
    """(spelling, is_inverse, request path) of each of `rel`'s spellings, in the order of
    `RelationDef.spellings`: the name, the inverse when it has one of its own, then each
    alias."""
    spelled = rel.spellings()
    paths = ["name", "inverse"][: len(spelled) - len(rel.aliases)]
    paths += (f"aliases[{i}]" for i in range(len(rel.aliases)))
    return [(s, is_inverse, at) for (s, is_inverse), at in zip(spelled, paths, strict=True)]


def _role_at(at: str) -> Role:
    return "name" if at == "name" else "inverse" if at == "inverse" else "alias"


def build(defs: Iterable[RelationDef]) -> RelationMap:
    """The map of the accepted definitions among `defs`; the others claim nothing."""
    accepted = {d.name: d for d in defs if d.status == "accepted"}
    claims: dict[str, set[tuple[str, bool]]] = {}
    for d in accepted.values():
        for spelling, is_inverse in d.spellings():
            stored = stored_form(spelling)
            # One character or none stores no verb (`graph_quality.triple_kept`).
            if len(stored) > 1:
                claims.setdefault(stored, set()).add((d.name, is_inverse))
    by_stored: dict[str, tuple[str, bool]] = {}
    forward: dict[str, set[str]] = {}
    collisions: dict[str, tuple[str, ...]] = {}
    for stored, claimants in claims.items():
        if len(claimants) > 1:
            collisions[stored] = tuple(sorted({name for name, _ in claimants}))
            continue
        ((name, is_inverse),) = claimants
        by_stored[stored] = (name, is_inverse)
        if not is_inverse:
            forward.setdefault(name, set()).add(stored)
    declared = {
        stored: card
        for name, forms in forward.items()
        if (card := accepted[name].cardinality.strip().lower())
        in (CARDINALITY_ONE, CARDINALITY_MANY)
        for stored in forms
    }
    return RelationMap(
        by_stored=MappingProxyType(by_stored),
        forward=MappingProxyType({name: frozenset(forms) for name, forms in forward.items()}),
        defs=MappingProxyType(accepted),
        collisions=MappingProxyType(collisions),
        _cardinality=MappingProxyType(declared),
    )


def spelling_claims(defs: Iterable[RelationDef]) -> SpellingClaims:
    """The forms the accepted and pending definitions among `defs` claim; the others claim
    none."""
    spelled: dict[str, list[Spelled]] = {}
    for d in defs:
        if d.status in ("accepted", "pending"):
            for spelling, _is_inverse, at in _fields(d):
                spelled.setdefault(stored_form(spelling), []).append(
                    (d.name, spelling, _role_at(at))
                )
    return SpellingClaims(MappingProxyType({k: tuple(v) for k, v in spelled.items()}))
