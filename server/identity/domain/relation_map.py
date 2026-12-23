"""The relation map: each accepted relation verb's spellings (its name, its inverse and its
aliases) in the form the triple writer stores them, so what the registry declares about a
verb (its cardinality, whether a closure walks it) reaches every triple stored under one
of its spellings.

The stored form is `lemma_relation`'s: `founded_by` and `founded by` are both `found_by`.
A stored form two verbs claim, or one verb in both orientations, is a collision: it is
left out of the map, so neither verb reads it and its triples are read as stored.

Pure. `namespace_ontology` builds one map per ontology snapshot from the namespace's own
relation verbs, so a seed relation counts only once the namespace registers it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType
from typing import Literal

from server.identity.domain.relations import RelationDef
from server.memory.domain.graph_quality import CARDINALITY_MANY, CARDINALITY_ONE, lemma_relation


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
