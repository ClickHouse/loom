"""A mined decision's lineage as links (docs/architecture/decision-lineage.md, Lineage
links): the whole set the decision owns, built from what its lineage holds. `decided_in`
runs from each source item lineage keeps to the decision, `supersedes` from each version
to the version said before it, and `restates` or `revises` from the decision to an
earlier-said decision of another scope. Pure: no I/O."""

from __future__ import annotations

import itertools
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from server.knowledge.domain.addresses import canonical, decision_address, parse_decision_address
from server.knowledge.domain.item_links import LineageLink
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.domain.decision_versions import VersionStamp, oldest_first, supports
from server.memory.domain.lineage import SUPPORTING_STATES, LineageEdge

# The gate migration past which every live replica sends a mined decision's lineage links
# and deletes them with the decision and with a source a privacy removal took: a link
# write waits for it (`decision_gates.links_ready`), so no older build's purge or privacy
# cascade leaves a row naming what it removed.
DECISION_LINKS_MIGRATION: Final = 462
ScopeRelation = Literal["restates", "revises"]
SCOPE_RELATIONS: Final[tuple[ScopeRelation, ...]] = ("restates", "revises")
# The decision links a chain follows, each from the decision or version said later to the
# one said earlier: `restates` and `revises` between the decisions of two scopes,
# `supersedes` between two versions of one decision.
CHAIN_RELATIONS: Final = (*SCOPE_RELATIONS, "supersedes")
# The `moved` of a call that moves no decision.
NONE_MOVED: Final[Mapping[str, str]] = MappingProxyType({})


@dataclass(frozen=True, slots=True, order=True)
class ScopeLink:
    """A link from a decision to an earlier-said decision of another scope, the one it
    states again (`restates`) or changes (`revises`)."""

    relation: ScopeRelation
    to_address: str


def source_address(edge: LineageEdge) -> str | None:
    """The canonical address of the item `edge` cites, which its `decided_in` link runs
    from; None for an edge that keeps no address or cites one no link can start from."""
    if not edge.source_uri or parse_decision_address(edge.source_uri) is not None:
        return None
    try:
        return canonical(edge.source_uri)
    except ValueError:
        return None


def linkable(edge: LineageEdge) -> bool:
    """Whether `edge` may run a `decided_in` link: live or kept, not folded past the
    lineage cap, and not marked by a privacy removal."""
    return (
        edge.state in SUPPORTING_STATES
        and edge.stance != "folded"
        and edge.cause not in PRIVACY_CAUSES
    )


def keeps(edge: LineageEdge, versions: Collection[str], *, active_id: str | None) -> bool:
    """Whether lineage keeps `edge` as a source of the decision: `linkable`, and
    supporting one of the held `versions` (a proposal's edge supports none until it is
    accepted)."""
    return linkable(edge) and any(supports(edge, v, active_id=active_id) for v in versions)


def merged(
    stored: Iterable[ScopeLink],
    add: Iterable[ScopeLink] = (),
    drop: Collection[str] = (),
    moved: Mapping[str, str] = NONE_MOVED,
) -> list[ScopeLink]:
    """The scope links a decision keeps: those it holds, a link to a decision of `moved`
    (the address it had -> the one it has now) naming its new address by the same
    relation, with `add` replacing a held link to the same decision, less those to a
    decision of `drop`; one per decision."""
    held = (
        ScopeLink(link.relation, moved.get(link.to_address, link.to_address)) for link in stored
    )
    by_end = {link.to_address: link for link in (*held, *add)}
    return sorted(link for end, link in by_end.items() if end not in drop)


def link_set(
    namespace: str,
    memory_key: str,
    *,
    edges: Sequence[LineageEdge],
    versions: Sequence[VersionStamp],
    active_id: str | None,
    scope: Iterable[ScopeLink] = (),
    without: Collection[str] = (),
) -> list[LineageLink]:
    """The whole lineage link set of the decision `memory_key` of `namespace`: a
    `decided_in` from each source `edges` lineage keeps (`keeps`) but those of `without`
    (item addresses), a `supersedes` from each held version to the one said before it
    (`versions` in said-time order, never write order), and each `scope` link."""
    owner = decision_address(namespace, memory_key)
    held = [v.record_id for v in versions]
    sources = {
        address
        for e in edges
        if keeps(e, held, active_id=active_id)
        and (address := source_address(e)) is not None
        and address not in without
    }
    said = [decision_address(namespace, memory_key, v.record_id) for v in oldest_first(versions)]
    return [
        *(LineageLink("decided_in", source, owner) for source in sorted(sources)),
        *(LineageLink("supersedes", later, earlier) for earlier, later in itertools.pairwise(said)),
        *(LineageLink(link.relation, owner, link.to_address) for link in scope),
    ]


__all__ = [
    "CHAIN_RELATIONS",
    "DECISION_LINKS_MIGRATION",
    "NONE_MOVED",
    "SCOPE_RELATIONS",
    "ScopeLink",
    "ScopeRelation",
    "keeps",
    "link_set",
    "linkable",
    "merged",
    "source_address",
]
