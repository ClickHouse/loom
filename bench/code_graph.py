"""Bounded call paths and search neighborhoods on a frozen, authorized code capture."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from math import sqrt
from time import perf_counter
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from server.code.api.models_symbol import CodeEdgeWire
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, estimate_json_tokens

Name = Annotated[str, Field(min_length=1)]
Row = dict[str, Any]
MAX_FLOW_HOPS = 6


class Stamp(BaseModel, frozen=True, strict=True, extra="forbid"):
    # The collector binds scope to one principal, grant version and repository view.
    scope: Name
    repo: Name
    revision: Name


class Definition(CodeUnit):
    model_config = ConfigDict(strict=True, extra="forbid")
    stamp: Stamp
    current: bool
    blob: Name
    source_blob: str = ""
    exact: bool = False
    concept: str = ""
    family: str = ""

    def numbered(self) -> str:
        if self.source_blob != self.blob or self.elided or self.granularity != "unit":
            return ""
        lines = retained_source_lines(
            {
                "content": self.body,
                "kind": self.kind,
                "start_line": self.start_line,
                "end_line": self.end_line,
            }
        )
        if not lines or "".join(lines) != self.body:
            return ""
        return "".join(f"{i}\t{text}" for i, text in enumerate(lines, self.start_line))

    def outline_row(self) -> Row:
        return dict(
            id=self.unit_id,
            path=self.path,
            start=self.start_line,
            end=self.end_line,
            blob=self.blob,
            signature=self.signature,
        )


class Site(CodeEdgeWire):
    model_config = ConfigDict(strict=True, extra="forbid")
    stamp: Stamp
    current: bool
    # Requires an independent check of the owning definition and invocation role.
    verified: bool = False


class Delivery(BaseModel, strict=True, extra="forbid"):
    stamp: Stamp
    session: Name
    epoch: PositiveInt
    kind: Name
    path: Name
    blob: Name
    start: PositiveInt
    end: PositiveInt


class Capture(BaseModel, strict=True, extra="forbid", allow_inf_nan=False):
    id: Name
    stamp: Stamp
    language: Name
    definitions: list[Definition] = Field(max_length=512)
    edges: list[Site] = Field(max_length=2048)
    ranked: list[Name] = Field(max_length=512)
    gold: list[tuple[Name, PositiveInt]] = Field(min_length=1)
    route: tuple[Name, Name] | None = None
    session: str = ""
    epoch: int = 0
    events: list[Delivery] = Field(default_factory=list, max_length=128)
    recheck: bool = False
    local_read_required: bool = False
    search_ms: float = Field(ge=0)
    graph_ms: float = Field(ge=0)
    latency_ms: float = Field(gt=0)
    graph_partial: bool = False
    abstain: bool = False

    def visible(self) -> dict[str, Definition]:
        nodes: dict[str, Definition] = {}
        for d in self.definitions:
            if d.stamp != self.stamp or not d.current or d.namespace or d.tier == "overlay":
                continue
            if not d.path or not d.unit_id or not 1 <= d.start_line <= d.end_line:
                raise ValueError("missing identity or invalid definition span")
            if d.unit_id in nodes:
                raise ValueError("duplicate definition id")
            nodes[d.unit_id] = d
        return nodes


@dataclass
class Graph:
    nodes: dict[str, Definition]
    forward: dict[str, dict[str, Site]] = field(default_factory=lambda: defaultdict(dict))
    reverse: dict[str, dict[str, Site]] = field(default_factory=lambda: defaultdict(dict))
    stops: dict[str, list[Row]] = field(default_factory=lambda: defaultdict(list))
    partial: bool = False

    def add(self, site: Site) -> None:
        u, v = site.from_symbol_id, site.to_symbol_id
        owner = self.nodes.get(u)
        if (
            not owner
            or not owner.symbol
            or owner.symbol != site.from_symbol
            or owner.path != site.path
            or not owner.start_line <= site.line <= owner.end_line
            or site.edge_kind != "calls"
        ):
            return
        if site.via or site.via_override or not site.resolved or not site.verified:
            reason = "dispatch" if site.via_override else "unverified"
            if site.via:
                reason = "registration" if site.via == "registration" else "indirect"
            elif not site.resolved:
                reason = "unresolved"
            self.stops[u].append(dict(path=site.path, line=site.line, reason=reason))
            return
        if (
            u == v
            or site.tier not in ("scip", "treesitter")
            or v not in self.nodes
            or not site.to_symbol
            or self.nodes[v].symbol != site.to_symbol
        ):
            return
        # Keep one witness per pair. Repeated sites cannot increase transition mass.
        self.forward[u].setdefault(v, site)
        self.reverse[v].setdefault(u, site)

    def neighbors(self, u: str) -> dict[str, float]:
        return {
            v: 1.0
            if "scip" in {s.tier for s in (self.forward[u].get(v), self.reverse[u].get(v)) if s}
            else 0.65
            for v in self.forward[u].keys() | self.reverse[u].keys()
        }


def project(capture: Capture) -> Graph:
    graph = Graph(capture.visible(), partial=capture.graph_partial)
    for site in sorted(capture.edges, key=lambda s: (s.tier != "scip", s.line, s.to_symbol_id)):
        if site.stamp != capture.stamp:
            continue
        if site.current:
            graph.add(site)
        else:
            graph.partial = True
    return graph


def witness(g: Graph, start: str, end: str) -> Row:
    """Expand one complete layer from the smaller side. Keep every site in call order."""
    if start not in g.nodes or end not in g.nodes:
        return {"state": "missing_endpoint"}
    if start == end:
        return {"state": "same_endpoint"}
    paths: tuple[dict[str, list[Site]], ...] = ({start: []}, {end: []})
    fronts = [{start}, {end}]
    for _ in range(MAX_FLOW_HOPS):
        if not all(fronts):
            break
        side = int(len(fronts[1]) < len(fronts[0]))
        adjacency = g.reverse if side else g.forward
        following: set[str] = set()
        for u in sorted(fronts[side]):
            for v, site in sorted(adjacency[u].items()):
                if v in paths[side]:
                    continue
                path = paths[side][u]
                paths[side][v] = [site, *path] if side else [*path, site]
                following.add(v)
        fronts[side] = following
        if meetings := following.intersection(paths[1 - side]):
            meet = min(meetings, key=lambda u: (len(paths[0][u]) + len(paths[1][u]), u))
            chain = paths[0][meet] + paths[1][meet]
            return dict(
                state="found",
                sites=[
                    dict(
                        caller=s.from_symbol_id,
                        callee=s.to_symbol_id,
                        path=s.path,
                        line=s.line,
                        tier=s.tier,
                    )
                    for s in chain
                ],
            )
    # Exhausting the reverse frontier can rule out a path before the forward
    # walk reaches a dispatch site. Finish the forward layers for diagnostics.
    seen, frontier = set(paths[0]), fronts[0]
    for _ in range(MAX_FLOW_HOPS - max(map(len, paths[0].values()))):
        if not frontier:
            break
        frontier = {v for u in frontier for v in g.forward[u] if v not in seen}
        seen.update(frontier)
    capped = any(v not in seen for u in frontier for v in g.forward[u])
    stops = [s for u in sorted(seen) for s in g.stops[u]]
    return dict(
        state="limit" if capped else "no_verified_path",
        boundaries=stops[:8],
        omitted=len(stops[8:]),
    )


def bundle(c: Capture, budget: int) -> Row:
    """Site evidence fits as a unit. Only complete physical lines can supply a body."""
    if c.route is None:
        raise ValueError("two endpoints required")
    remaining_ms = c.latency_ms - c.search_ms - c.graph_ms
    if remaining_ms <= 0:
        return dict(state="deadline")
    started = perf_counter()
    result = _render_bundle(c, c.route, budget)
    if 1000 * (perf_counter() - started) > remaining_ms:
        return dict(state="deadline")
    return result


def _render_bundle(c: Capture, route: tuple[str, str], budget: int) -> Row:
    g = project(c)
    path = witness(g, *route)
    ids = [route[0], *(s["callee"] for s in path.get("sites", []))]
    nodes = [g.nodes[u] for u in ids] if path["state"] == "found" else []
    entries = [node.outline_row() | {"body": ""} for node in nodes]
    reply: Row = dict(
        repo=c.stamp.repo,
        revision=c.stamp.revision,
        partial=g.partial or path["state"] == "limit" or bool(path.get("omitted")),
        flow=path,
        definitions=entries,
    )
    if (minimum := estimate_json_tokens(reply)) > budget:
        return dict(state="too_small", minimum=minimum)
    seen = set()
    for entry, node in zip(entries, nodes, strict=True):
        identity = (node.path, node.blob, node.start_line, node.end_line)
        if identity in seen or not (body := node.numbered()):
            continue
        entry["body"] = body
        if estimate_json_tokens(reply) > budget:
            entry["body"] = ""
        else:
            seen.add(identity)
    families = {n.family for n in nodes if n.family}
    siblings = [
        g.nodes[u] for u in sorted(g.nodes) if u not in ids and g.nodes[u].family in families
    ]
    for sibling in siblings[:8]:
        candidate = reply | {"siblings": [*reply.get("siblings", []), sibling.outline_row()]}
        if estimate_json_tokens(candidate) > budget:
            break
        reply = candidate
    return reply


@dataclass
class Neighborhood:
    adjacent: dict[str, dict[str, float]]
    seeds: list[str]
    degree: dict[str, int]
    bridges: set[str]
    partial: bool = False


def neighborhood(g: Graph, ranked: list[str]) -> Neighborhood:
    # One seed per independent query concept, in the captured search order.
    roots: dict[str, str] = {}
    for u in ranked:
        if term := g.nodes[u].concept:
            roots.setdefault(term, u)
    seeds = list(roots.values())[:8]
    adjacent: dict[str, dict[str, float]] = {u: {} for u in seeds}
    partial = g.partial or len(roots) > len(seeds)
    count = 0
    frontier = seeds
    degree = {u: len(g.neighbors(u)) for u in g.nodes}
    for _ in range(2):
        following = []
        for u in frontier:
            neighbors = g.neighbors(u)
            order = sorted(neighbors, key=lambda v: (-neighbors[v], degree[v], v))
            for v in order:
                if v in adjacent[u]:
                    continue
                if len(adjacent[u]) == 32 or count == 1024:
                    partial = True
                    break
                if len(adjacent.get(v, {})) == 32 or (v not in adjacent and len(adjacent) == 256):
                    partial = True
                    continue
                if v not in adjacent:
                    adjacent[v] = {}
                    following.append(v)
                adjacent[u][v] = adjacent[v][u] = neighbors[v]
                count += 1
        frontier = following
    # A shared sink (a logger) has two supporters too. Reward a directed bridge.
    bridges = {
        u
        for u in adjacent
        if any(
            a != b and u in g.forward[a] and b in g.forward[u]
            for a in seeds
            for b in seeds
            if a in adjacent[u] and b in adjacent[u]
        )
    }
    return Neighborhood(adjacent, seeds, degree, bridges, partial)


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
