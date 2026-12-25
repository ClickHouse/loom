"""Query-local relevance over a bounded call graph. Only the bridge bonus uses direction."""

from __future__ import annotations

from collections import defaultdict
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
    return {
        v: sum(parts) * (1.25 if v in n.bridges else 1) / sqrt(1 + n.degree[v])
        for v, parts in scores.items()
        if len(parts) > 1
    }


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
    bridges = _bridges(seeds, neighbors, calls)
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
    return Neighborhood(adjacent, seeds, degree, _bridges(seeds, adjacent, calls), partial=True)


def _bridges(
    seeds: list[str], adjacent: dict[str, dict[str, float]], calls: dict[tuple[str, str], str]
) -> set[str]:
    return {
        u
        for u, neighbors in adjacent.items()
        if any(
            a != b and (a, u) in calls and (u, b) in calls
            for a in seeds
            if a in neighbors
            for b in seeds
            if b in neighbors
        )
    }


def blend(
    base: list[str], exact: set[str], values: dict[str, float], discounts: dict[str, float]
) -> list[str]:
    """Mix normalized graph relevance with reciprocal rank. Protect exact matches."""
    peak = max(values.values(), default=1.0)
    weights = {u: 1 / (i + 1) for i, u in enumerate(base)}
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
