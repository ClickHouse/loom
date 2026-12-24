"""The edges of a tracker binding's bound items over Loom's store, read by the items' own
address keys.

A reader that follows the links of items it names (`edges_from`, the duplicate, fix and
release blocker reads) takes them here, never from the `edges` projection, which joins
every strong link of the binding: the keyed read of `item_link_ends` scales with the
items' own links. Each link's far end is resolved as a links read resolves it (aliases,
the reader's reach and label scope), and an end the caller cannot read is dropped with its
link and never counted. Only strong links of a relation the binding's spec maps, between
items of the spec's families in the namespace's containers, are edges. An item stored in
a restricted read namespace or its shadow is private: as the item reads' scope clause
admits its row (`scope.scope_sql`), it is a seed or an end only on a restricted tracker
namespace whose audience holds its container.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import naming
from server.core.datetimes import to_naive_utc, utc_now
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import item_links_read
from server.knowledge.app.item_links_read import NodeLinks, SeedRef
from server.tracker.domain import store_loom
from server.tracker.domain.store_loom import EDGE_TYPE, StoreSpec

# Refs one link read starts from, and the edges a reader call answers at most. Not
# settings: the edge readers' own caps.
REFS_PER_READ: Final = 64
EDGES_MAX: Final = 2000


def _container(ref: str) -> str:
    return ref.partition("#")[0]


@dataclass(frozen=True)
class ItemReach:
    """Which items a binding's reader sees, as its item reads see them: stored in a read
    namespace the caller reads or its shadow (never a mirrored copy), in one of the
    binding's containers, and of those stored in a `private` read namespace only the ones
    in an `audience` container."""

    namespaces: frozenset[str]
    containers: frozenset[str]
    private: frozenset[str] = frozenset()
    audience: frozenset[str] = frozenset()

    def admits(self, namespace: str, ref: str) -> bool:
        target, container = naming.target_of(namespace), _container(ref)
        if target not in self.namespaces or container not in self.containers:
            return False
        return target not in self.private or container in self.audience


def edges_of(
    links: NodeLinks,
    seed: SeedRef,
    spec: StoreSpec,
    relations: Mapping[str, str],
    reach: ItemReach,
) -> list[dict[str, Any]]:
    """`seed`'s links in `edges_from`'s shape (src_kind, src_ref, rel_type, dst_kind,
    dst_ref, direction, observed_at): each of a relation `relations` maps to an edge type,
    whose far end is a live item a family template of `spec` parses that `reach` admits.
    An entity end, an item of another kind and an end gone, unread or out of reach are
    dropped with their link; a seed out of reach has no edges."""
    subject = store_loom.ref_of_address(spec, seed.address)
    if subject is None or not reach.admits(seed.namespace, subject[1]):
        return []
    family, ref = subject
    out: list[dict[str, Any]] = []
    for link in links.links:
        rel_type = relations.get(link.relation)
        end = links.resolved.get(link.link)
        if rel_type is None or end is None or end.state != "live":
            continue
        far = store_loom.ref_of_address(spec, end.address)
        if far is None or not reach.admits(end.namespace, far[1]):
            continue
        out.append(
            {
                "src_kind": EDGE_TYPE[family],
                "src_ref": ref,
                "rel_type": rel_type,
                "dst_kind": EDGE_TYPE[far[0]],
                "dst_ref": far[1],
                "direction": link.direction,
                "observed_at": _observed(link.asserted_at),
            }
        )
    return out


def _observed(at: datetime | None) -> datetime | None:
    return to_naive_utc(at) if at is not None else None


async def edges_for(
    source: Any, refs: Sequence[str], rel_types: Sequence[str] | None
) -> list[dict[str, Any]]:
    """The edges of the items `refs` (`container#number`, read as the spec's addresses
    spell it) names on `source`, a binding on Loom's store, of the edge types `rel_types`
    (every type the spec maps for None), in `edges_from`'s shape: one per (edge type, ends,
    direction), the newest kept, at most `EDGES_MAX`. One link read per `REFS_PER_READ`
    refs, at depth 1, both directions, strong links only, links that hold now, none stored
    under a derived rule's name of a read namespace (`_rule_names`)."""
    cfg = source.cfg
    spec: StoreSpec | None = cfg.store_spec if cfg is not None else None
    if spec is None:
        return []
    mapped = spec.relations or {}
    names = [r for r in (rel_types if rel_types is not None else sorted(mapped)) if r in mapped]
    spelled = {store_loom.spelled(spec, r) for r in refs if r}
    wanted = sorted(r for r in spelled if _container(r) in cfg.repos)
    scope = await source.read_scope()
    if not names or not wanted or not scope.namespaces:
        return []
    relations: dict[str, str] = {}
    for name in names:
        relations.setdefault(mapped[name], name)
    reach = ItemReach(
        frozenset(scope.namespaces),
        frozenset(cfg.repos),
        frozenset(scope.restricted),
        frozenset(cfg.aud_containers) if cfg.restricted else frozenset(),
    )
    link_scope, skip = await asyncio.gather(
        item_links_read.scope_over(cfg.org, scope.namespaces),
        _rule_names(cfg.org, scope.namespaces),
    )
    chunks = [wanted[i : i + REFS_PER_READ] for i in range(0, len(wanted), REFS_PER_READ)]
    found = await asyncio.gather(
        *(_edges(link_scope, chunk, spec, relations, reach, skip) for chunk in chunks)
    )
    out: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for edge in (e for part in found for e in part):
        key = (edge["rel_type"], edge["src_ref"], edge["dst_ref"], edge["direction"])
        kept = out.get(key)
        if kept is None or (edge["observed_at"] or datetime.min) > (
            kept["observed_at"] or datetime.min
        ):
            out[key] = edge
    ordered = sorted(out.values(), key=lambda x: (x["rel_type"], x["dst_ref"], x["direction"]))
    return ordered[:EDGES_MAX]


async def _rule_names(org: str, namespaces: Sequence[str]) -> tuple[str, ...]:
    """The derived rules' names of the read namespaces' registries: a rule's links are
    computed at read, so no row stored under one is an edge."""
    registries = await asyncio.gather(*(load_relations(org, ns) for ns in namespaces))
    return tuple(sorted({name for ix in registries for name in ix.derived_names}))


async def _edges(
    link_scope: item_links_read.LinkScope,
    refs: Sequence[str],
    spec: StoreSpec,
    relations: Mapping[str, str],
    reach: ItemReach,
    skip: Sequence[str],
) -> list[dict[str, Any]]:
    """The edges of one chunk of refs: their items found in the read namespaces the
    caller reads (`seed_refs`), then one link read of all of them. A derived shadow's
    item is no seed: a links read admits no shadow row (the reach check refuses its
    reserved name), so its links are no edges, from either end."""
    items = [
        (ns, address)
        for ref in refs
        for fs in (spec.kinds or {}).values()
        if (address := store_loom.address_of(fs.address, ref)) is not None
        for ns in link_scope.namespaces
    ]
    seeds, _ = await item_links_read.seed_refs(link_scope, items)
    if not seeds:
        return []
    pairs = sorted({(r, d) for r in relations for d in ("out", "in")})
    terms = item_links_read.authority_terms(link_scope, "strong")
    limits = item_links_read.walk_limits()
    found = await item_links_read.node_links(
        link_scope,
        seeds,
        pairs,
        terms,
        EDGES_MAX,
        hub_degree=limits.hub_degree,
        skip=skip,
        direction="both",
        valid_at=utc_now(),
    )
    return [
        edge
        for seed, links in found.items()
        for edge in edges_of(links, seed, spec, relations, reach)
    ]


__all__ = ["EDGES_MAX", "REFS_PER_READ", "ItemReach", "edges_for", "edges_of"]
