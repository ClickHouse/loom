"""How a narrowing splits one kept decision of its collection (docs/architecture/
decision-lineage.md, Narrowing a source).

When a source stops being read by the whole collection, each version of a kept decision
that one of its items supports is judged by its own live lineage: the items' edges, and
the edges of every other source, which the whole collection still reads. A version no
other source supports moves into the collection's mirror (`move`), into one decision for
each item that supports it, the item its own list origin, so only the people its list
admits read it. One another source supports stays (`stay`); its text is stated again from
that source's words when a narrowing item gave it (`rederive`), and its copy, with that
text, goes to the mirror first. Every narrowing item's edge leaves the collection's
decision for its mirror decision, with the versions it supports.

The part that stays keeps the decision's memory id and key. Each part that leaves is a new
decision of the mirror, at the decision's key under the part's list origin, so a mirror
never holds a key of the whole collection; when nothing stays, the collection's decision
is purged once every part is copied. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from server.memory.domain.decision_removal import DocRef
from server.memory.domain.decision_versions import (
    VersionRead,
    active_version,
    supports,
)
from server.memory.domain.lineage import AUTHOR_STANCES, SUPPORTING_STATES, LineageEdge

# What a narrowing does with one version of a kept decision.
Action = Literal["stay", "move", "rederive"]


@dataclass(frozen=True, slots=True)
class VersionSplit:
    record_id: str
    action: Action
    # The narrowing items that support the version, each its own list origin, sorted; ()
    # for a version no narrowing item supports.
    origins: tuple[str, ...]
    # The documents of the other sources that support it, sorted: those a re-derivation
    # states it again from.
    wide: tuple[DocRef, ...]


@dataclass(frozen=True, slots=True)
class Part:
    """One list origin's mirror decision: the item whose address is the origin (its
    record's `scope` and `origin_item`), the versions copied into it, oldest first, and
    the item's edges, which leave the collection's decision."""

    origin: str
    record_ids: tuple[str, ...]
    edges: tuple[LineageEdge, ...]


@dataclass(frozen=True, slots=True)
class SplitPlan:
    versions: tuple[VersionSplit, ...]  # one per held version, oldest first
    parts: tuple[Part, ...]  # one per list origin holding a version, in origin order

    def ids(self, *actions: Action) -> tuple[str, ...]:
        return tuple(v.record_id for v in self.versions if v.action in actions)

    @property
    def moving(self) -> tuple[str, ...]:
        """The versions that leave the collection's decision for the mirror."""
        return self.ids("move")

    @property
    def staying(self) -> tuple[str, ...]:
        """The versions the collection's decision keeps, re-derived or not."""
        return self.ids("stay", "rederive")

    @property
    def rederived(self) -> tuple[str, ...]:
        return self.ids("rederive")

    @property
    def affected(self) -> bool:
        """Whether a narrowing item supports a version: the decision is split."""
        return bool(self.parts)


def split(
    versions: Sequence[VersionRead], edges: Sequence[LineageEdge], items: Collection[DocRef]
) -> SplitPlan:
    """The plan for a kept decision's `versions` (the version reader's, oldest first;
    proposals are not split) with its own `edges` once the documents `items`, the
    narrowing source's, stop being read by the whole collection. Each item is its own
    list origin, its address: the copy whose list would name another is sent to the
    mirror only after the switch, and an item of its own merges nothing, so never widens.

    Per version, over its supporting edges (live or kept): none at an item, it stays; none
    elsewhere, it moves; else it stays, `rederive` when an item's edge authored its text
    (`AUTHOR_STANCES`, or any edge of a version already derived again from its
    sources)."""
    held = [v for v in versions if not v.proposal]
    active = active_version(held)
    standing = [e for e in edges if e.state != "deleted"]
    splits: list[VersionSplit] = []
    for v in held:
        sources = [
            e
            for e in standing
            if e.state in SUPPORTING_STATES and supports(e, v.version_id, active_id=active)
        ]
        at_items = [e for e in sources if e.address in items]
        wide = tuple(sorted({e.address for e in sources if e.address not in items}))
        origins = tuple(sorted({e.source_uri for e in at_items}))
        splits.append(VersionSplit(v.version_id, _action(v, at_items, wide), origins, wide))
    return SplitPlan(tuple(splits), _parts(splits, standing, items))


def _action(v: VersionRead, at_items: Sequence[LineageEdge], wide: tuple[DocRef, ...]) -> Action:
    if not at_items:
        return "stay"
    if not wide:
        return "move"
    if v.rederived or any(e.stance in AUTHOR_STANCES for e in at_items):
        return "rederive"
    return "stay"


def _parts(
    splits: Sequence[VersionSplit], edges: Sequence[LineageEdge], items: Collection[DocRef]
) -> tuple[Part, ...]:
    """One part per item that supports a version: its versions and every edge at it."""
    return tuple(
        Part(
            origin,
            tuple(s.record_id for s in splits if origin in s.origins),
            tuple(e for e in edges if e.address in items and e.source_uri == origin),
        )
        for origin in sorted({o for s in splits for o in s.origins})
    )


__all__ = ["Action", "Part", "SplitPlan", "VersionSplit", "split"]
