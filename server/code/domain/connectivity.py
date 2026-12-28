"""Query-local relevance and directed connections over a bounded call graph."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Container
from dataclasses import dataclass
from math import sqrt


@dataclass
class Neighborhood:
    adjacent: dict[str, dict[str, float]]
    seeds: list[str]
    degree: dict[str, int]
    bridges: set[str]
    partial: bool = False


def support(n: Neighborhood) -> dict[str, float]:
    """A distinct concept contributes its best one- or two-hop score exactly once."""
    scores: dict[str, list[float]] = defaultdict(list)
    for root in n.seeds:
        best = {root: 1.0}
        for u, weight in n.adjacent[root].items():
            best[u] = max(best.get(u, 0), weight / 2)
            for v, second in n.adjacent[u].items():
                best[v] = max(best.get(v, 0), weight * second / 3)
        for v, score in best.items():
            scores[v].append(score)
    values = {
        v: sum(parts) / sqrt(1 + n.degree[v]) for v, parts in scores.items() if len(parts) > 1
    }
    # Put supported connectors above incidental shared neighbors on the graph
    # signal alone. The caller still blends this with the original retrieval order.
    shared = values.keys() - n.bridges - set(n.seeds)
    ceiling = max((values[v] for v in shared), default=0.0)
    for v in values.keys() & n.bridges:
        values[v] += ceiling
    return values


def personalized(n: Neighborhood, *, weighted: bool) -> dict[str, float]:
    """Uniform seeds and 0.25 restart. The weighted arm returns dangling mass to seeds."""
    if not n.seeds:
        return {}
    rank = dict.fromkeys(n.seeds, 1.0 / len(n.seeds))
    for _ in range(25):
        restart = 0.25
        next_rank: dict[str, float] = defaultdict(float)
        for u, mass in rank.items():
            adjacent = n.adjacent[u]
            if not adjacent:
                if weighted:
                    restart += 0.75 * mass
                else:
                    next_rank[u] += 0.75 * mass
                continue
            degree = sum(adjacent.values()) if weighted else len(adjacent)
            for v, weight in adjacent.items():
                next_rank[v] += 0.75 * mass * (weight if weighted else 1) / degree
        for u in n.seeds:
            next_rank[u] += restart / len(n.seeds)
        rank = next_rank
    return rank


def connections(seeds: list[str], calls: dict[tuple[str, str], str], *, limit: int) -> Neighborhood:
    """Sample both directions together. Use the degree before sampling to discount hubs."""
    neighbors: dict[str, dict[str, float]] = {u: {} for u in seeds}
    for (u, v), tier in sorted(calls.items()):
        a, b = neighbors.setdefault(u, {}), neighbors.setdefault(v, {})
        weight = 1.0 if tier == "scip" else 0.65
        a[v] = b[u] = max(a.get(v, 0), weight)
    degree = {u: len(v) for u, v in neighbors.items()}
    bridges = directed_bridges(seeds, neighbors, calls)
    if all(n <= limit for n in degree.values()):
        return Neighborhood(neighbors, seeds, degree, bridges)

    # Prefer edges to query matches and between them, then the stronger evidence.
    # The same first hop must survive when the next batch extends the graph.
    adjacent: dict[str, dict[str, float]] = {u: {} for u in seeds}
    frontier = seeds
    for _ in range(2):
        following = []
        for u in frontier:
            weights = neighbors[u]
            order = sorted(
                weights, key=lambda v: (v not in seeds, v not in bridges, -weights[v], v)
            )
            for v in order:
                if len(adjacent[u]) == limit:
                    break
                if v in adjacent[u] or len(adjacent.get(v, {})) == limit:
                    continue
                if v not in adjacent:
                    adjacent[v] = {}
                    following.append(v)
                adjacent[u][v] = adjacent[v][u] = weights[v]
        frontier = following
    return Neighborhood(
        adjacent, seeds, degree, directed_bridges(seeds, adjacent, calls), partial=True
    )


def _parents(
    root: str, adjacent: dict[str, dict[str, float]], calls: Container[tuple[str, str]]
) -> dict[str, set[str]]:
    """Predecessors on every shortest directed path, including through other seeds."""
    parents: dict[str, set[str]] = defaultdict(set)
    seen = {root}
    frontier = {root}
    for _ in range(4):  # at most two hops on either side of a meeting
        following: set[str] = set()
        for u in frontier:
            for v in adjacent[u]:
                if v not in seen and (u, v) in calls:
                    parents[v].add(u)
                    following.add(v)
        seen.update(following)
        frontier = following
        if not frontier:
            break
    return parents


def unique_interior(
    graph: Neighborhood, calls: Container[tuple[str, str]], source: str, target: str
) -> tuple[str, ...]:
    """Ordered helpers only when the complete neighborhood gives one shortest route."""
    if graph.partial or source not in graph.seeds or target not in graph.seeds:
        return ()
    parents = _parents(source, graph.adjacent, calls)
    path = []
    while target != source:
        if len(parents[target]) != 1:
            return ()
        (target,) = parents[target]
        if target != source:
            path.append(target)
    return tuple(reversed(path))


def directed_bridges(
    seeds: list[str], adjacent: dict[str, dict[str, float]], calls: Container[tuple[str, str]]
) -> set[str]:
    """Interior nodes of shortest directed routes in the two-hop neighborhoods."""
    roots = set(seeds)
    bridges: set[str] = set()
    for root in seeds:
        parents = _parents(root, adjacent, calls)
        ends = roots & parents.keys()
        # Traverse the predecessor DAG once, without enumerating paths.
        while ends:
            ends = {u for v in ends for u in parents[v] if u != root}
            bridges.update(ends - roots)
    return bridges


def blend(
    base: list[str], exact: set[str], values: dict[str, float], discounts: dict[str, float]
) -> list[str]:
    """Mix normalized graph relevance with reciprocal rank. Protect exact matches."""
    peak = max(values.values(), default=1.0)
    # Exact matches already occupy the first slots when graph evidence is present.
    # Charge those slots before computing the reciprocal rank of a partial match.
    prior = sorted(base, key=lambda u: u not in exact) if values else base
    weights = {u: 1 / (i + 1) for i, u in enumerate(prior)}
    candidates = (weights.keys() | values.keys()) - exact
    scores = {
        u: (weights.get(u, 0) + 0.65 * values.get(u, 0) / peak) * (1 - 0.3 * discounts.get(u, 0))
        for u in candidates
    }
    ordered = sorted(candidates, key=lambda u: (-scores[u], -weights.get(u, 0), u))
    if not values:
        remaining = iter(ordered)
        return [u if u in exact else next(remaining) for u in base]
    return [u for u in base if u in exact] + ordered
