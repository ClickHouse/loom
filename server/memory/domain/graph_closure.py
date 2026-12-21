"""facts.traverse closure: what one transitive relation reaches from a seed.

The pure half of a bounded breadth-first walk over one relation in one direction. The
handler fetches each frontier's edges from ClickHouse (one hop statement per frontier
chunk); this module decides which reached names are new, stops at the hop or node cap,
keeps out the names a person hides, and rebuilds the chain of edges behind each node. It
is built on `graph_path`: `Side` holds each name's parent, `absorb` applies the
first-parent rule, `join` merges identity clusters and `chain_to_root` rebuilds a chain.
Any walk over one relation can reuse it (entity-type subsumption over `parent_type`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.memory.domain.graph_path import PathEdge, Side, absorb, chain_to_root, join


@dataclass
class ClosureNode:
    """One node the closure lists: a cluster of the namespace's identity."""

    entity: str  # the cluster's display name
    hop: int
    reached: str  # the stored name the walk reached it by; its chain ends there
    provenance: str  # the provenance tier of the edge that reached it
    spellings: list[str]  # the stored names reached for it, `reached` first


def _strongest_first(row: Mapping[str, Any]) -> tuple[int, str, str]:
    return (-int(row.get("pair_co_occur") or 0), str(row.get("src") or ""), str(row["dst"]))


@dataclass
class ClosureWalk:
    """A bounded one-direction breadth-first closure. Each hop: `take` the rows every
    frontier chunk returned, `hide` the new names a person hides, `join` the clusters of
    the others; `done` says when to stop.

    Each name is reached once, at its first hop, through its strongest edge, so each
    node's chain is a shortest one and the same on every run. A name reached before, or
    hidden, is never reached or expanded again, so a cycle ends the chain it closes."""

    side: Side  # roots: the seed's names
    max_hops: int
    max_nodes: int
    truncated: bool = False
    # Reached and hidden: never listed, expanded or reached again.
    hidden: set[str] = field(default_factory=set)
    # By display name, in the order the walk listed them.
    nodes: dict[str, ClosureNode] = field(default_factory=dict)
    # Each reached or joined stored name -> the display name of its node.
    _entity_of: dict[str, str] = field(default_factory=dict)
    # The provenance of the edge behind each name the last `take` kept.
    _taken: dict[str, str] = field(default_factory=dict)

    @property
    def hop(self) -> int:
        return self.side.depth

    def frontier(self) -> list[str]:
        return list(self.side.frontier)

    def visited(self) -> list[str]:
        """What the hop statement leaves out: every name reached, the seed's and the
        hidden ones included, in a stable order."""
        return [*self.side.roots, *self.side.parents, *sorted(self.hidden)]

    def done(self) -> bool:
        return self.truncated or self.hop >= self.max_hops or not self.side.frontier

    def room(self) -> int:
        """Nodes the answer may still list. Spellings and hidden names take no place."""
        return self.max_nodes - len(self.nodes)

    def cap(self, bound: int) -> int:
        """The rows a hop statement returns: one past `room`, plus the visited names it
        could not bind (only `bound` of them fit one parameter), which it may return and
        `take` drops. A statement that returns `cap` rows holds more new names than
        `room`, so `truncated` is exact."""
        return self.room() + 1 + len(self.visited()) - bound

    def take(self, rows: Iterable[Mapping[str, Any]]) -> list[str]:
        """Record one hop: the rows of every frontier chunk, strongest edge first. Each
        name not reached before is kept once, through its strongest edge from the
        frontier; past `room` of them the strongest are kept and the walk is `truncated`.
        Returns the new names, strongest first."""
        seen = self.side.visited | self.hidden
        frontier = set(self.side.frontier)
        first: dict[str, Mapping[str, Any]] = {}
        for row in sorted(rows, key=_strongest_first):
            dst = str(row["dst"])
            if dst and dst not in seen and dst not in first and row.get("src") in frontier:
                first[dst] = row
        kept = list(first.values())
        if len(kept) > self.room():
            self.truncated = True
            kept = kept[: self.room()]
        self._taken = {str(r["dst"]): str(r.get("provenance") or "") for r in kept}
        return absorb(self.side, kept)

    def hide(self, names: Iterable[str]) -> None:
        """Names the last `take` reached that a person hides: out of the frontier and of
        the parents, so no chain runs through them, and never reached again."""
        gone = set(names)
        self.hidden |= gone
        for name in gone:
            self.side.parents.pop(name, None)
        self.side.frontier = [n for n in self.side.frontier if n not in gone]

    def join(self, clusters: Mapping[str, Sequence[str]]) -> list[str]:
        """Make a node of each visible name the last `take` reached, under its cluster's
        display name (the first of `clusters[name]`); two names of one cluster are one
        node. The cluster's other names join the frontier through the same edge. Returns
        the frontier."""
        for name in self.side.frontier:
            names = clusters.get(name) or (name,)
            entity = names[0]
            node = self.nodes.get(entity)
            if node is None:
                provenance = self._taken.get(name, "")
                self.nodes[entity] = ClosureNode(entity, self.hop, name, provenance, [name])
            elif name not in node.spellings:
                node.spellings.append(name)
            for other in (name, *names):
                self._entity_of.setdefault(other, entity)
        kept = {n: [c for c in cs if c not in self.hidden] for n, cs in clusters.items()}
        return join(self.side, kept)

    def chain(self, name: str) -> tuple[list[str], list[PathEdge]]:
        """The path to the stored name `name`, the seed's stored name first and each node
        after it by its display name, and the edges along it, each oriented from the end
        nearer the seed."""
        stored, edges = chain_to_root(self.side, name)
        return [stored[0], *(self._entity_of.get(n, n) for n in stored[1:])], edges
