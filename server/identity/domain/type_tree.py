"""The entity types of a namespace as a write resolves them: a spelling, by its name or an
alias in the vocabulary's comparison space (`vocabulary_fold.key_text`), to the accepted
type it names, a pending one, several (an alias two types claim) or none.

Flat: a type has no parent type yet, so `expand` answers the type alone.

Pure. `namespace_ontology` builds one tree per ontology snapshot from the namespace's
accepted and pending entity types.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, NamedTuple

from server.identity.domain.vocabulary_fold import char_mask, key_text


class TypeEntry(NamedTuple):
    name: str
    status: str  # accepted | pending; any other status is left out
    aliases: tuple[str, ...] = ()


class TypeLookup(NamedTuple):
    state: Literal["accepted", "pending", "ambiguous", "unknown"]
    # the type named: accepted or pending; "" for the other states
    name: str = ""
    # the accepted types an ambiguous spelling names, by name
    among: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TypeTree:
    # accepted type -> key_text of its name and its `char_mask`, by name: what a note's
    # suggestion compares an unknown type with
    accepted: Mapping[str, tuple[str, int]]
    # key_text of an accepted type's name or alias -> the type; ambiguous keys absent
    by_key: Mapping[str, str]
    # key -> the accepted types claiming it, by name
    ambiguous: Mapping[str, tuple[str, ...]]
    # key_text of a pending type's name or alias -> the type, where no accepted one holds it
    pending: Mapping[str, str]

    @property
    def empty(self) -> bool:
        """Whether no entity type is accepted."""
        return not self.accepted

    def resolve(self, spelling: str) -> TypeLookup:
        """The type `spelling` names by its name or an alias, accepted types first."""
        key = key_text(spelling)
        if (name := self.by_key.get(key)) is not None:
            return TypeLookup("accepted", name)
        if (among := self.ambiguous.get(key)) is not None:
            return TypeLookup("ambiguous", among=among)
        if (name := self.pending.get(key)) is not None:
            return TypeLookup("pending", name)
        return TypeLookup("unknown")

    def expand(self, name: str) -> frozenset[str]:
        """The types a filter or an endpoint list naming `name` admits: the type alone."""
        return frozenset((name,))


def build(entries: Iterable[TypeEntry]) -> TypeTree:
    """The tree of the accepted and pending entries."""
    accepted: dict[str, tuple[str, int]] = {}
    claims: dict[str, set[str]] = {}
    pending_claims: dict[str, str] = {}
    for e in sorted(entries):
        keys = {key_text(e.name), *map(key_text, e.aliases)} - {""}
        if e.status == "accepted":
            name_key = key_text(e.name)
            accepted[e.name] = (name_key, char_mask(name_key))
            for key in keys:
                claims.setdefault(key, set()).add(e.name)
        elif e.status == "pending":
            for key in keys:
                pending_claims.setdefault(key, e.name)
    by_key = {key: next(iter(names)) for key, names in claims.items() if len(names) == 1}
    ambiguous = {key: tuple(sorted(names)) for key, names in claims.items() if len(names) > 1}
    return TypeTree(
        accepted=MappingProxyType(accepted),
        by_key=MappingProxyType(by_key),
        ambiguous=MappingProxyType(ambiguous),
        pending=MappingProxyType({k: n for k, n in pending_claims.items() if k not in claims}),
    )


# The tree of a namespace with no entity type.
EMPTY: Final = build(())
