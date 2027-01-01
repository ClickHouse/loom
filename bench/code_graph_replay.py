"""Compare retrieval on frozen search orders, symbol definitions and call graph rows.

Run with PYTHONPATH=. .venv/bin/python bench/code_graph_replay.py
bench/fixtures/code_graph.jsonl predictions.jsonl. No network, model or database calls.

Supply one authorized repository snapshot per JSON line. Use the code.search result order
mapped to canonical definition IDs for ranked, including exact hits. Copy CodeUnit and
CodeEdgeWire fields from code.symbol and code.callees or code.callers. Attach the same
stamp to each row and mark current only after checking freshness. Only mark verified
after checking the caller, direct invocation and target at the cited site. Set graph_partial
on missing coverage, read failures or clipping. A concept names a distinct matched query
term. Gold pairs give a path and one required physical line.

For an eligible search, supply the original query and function kinds to replay directed
calls. Set compiler_watermarks to the active compiler keys and their nonempty values at
the same snapshot, such as {"scip_commit_py": "tree-a"}. Use {} for a checked absence.
Omitting the field prevents a parser-only inbound read from proving a unique route.
The route IDs select a separate flow lookup and never supply search direction.
The examples in bench/fixtures/code_graph_routes.jsonl are synthetic, with zero read times.

Record only prior session events. Advance epoch on edit, compaction, revocation or reset.
Use kind delivered only for confirmed client-visible lines. The collector must filter all
input by the current grant and stamp the scope accordingly. Predictions contain identifiers
and paths, so keep them with the capture. Times combine recorded reads and local replay.
The graph walk uses the live time cap and page reserve. A walk that misses either
limit keeps the search order. Charge the full recorded read time for each attempted walk.
A walk with no time left never starts a read.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter

from bench.code_graph import (
    Capture,
    Definition,
    Row,
    Site,
    bundle,
    neighborhood,
    project,
)
from bench.swebench_localization import file_metrics, ranked_files
from server.code.app.search import connectivity
from server.code.domain.connectivity import Neighborhood, blend, personalized, support
from server.code.domain.units import CodeUnit, estimate_json_tokens

ARMS = ("baseline", "baseline_delivery", "connections", "ppr", "weighted", "connections_delivery")


def overlap(c: Capture, d: Definition) -> float:
    """Discount only the union of delivered lines for the active view and epoch."""
    if c.recheck or c.local_read_required or not c.session or c.epoch < 1:
        return 0.0
    spans = sorted(
        (e.start, e.end)
        for e in c.events
        if e.kind == "delivered"
        and e.stamp == c.stamp
        and e.session == c.session
        and e.epoch == c.epoch
        and e.blob == d.blob
        and e.path == d.path
    )
    cursor = d.start_line
    covered = 0
    for a, b in spans:
        covered += max(0, min(b, d.end_line) + 1 - max(cursor, a))
        cursor = max(cursor, b + 1)
    return covered / (d.end_line - d.start_line + 1)


def _search_graph(c: Capture, base: list[str]) -> tuple[Capture, Neighborhood] | None:
    # The store filters search reads before counting sites, including repeated pairs.
    sites = [
        s for s in c.edges if s.stamp == c.stamp and s.edge_kind == "calls" and s.confidence >= 0.8
    ]
    # LIMIT BY applies to sites in store order. A call clipped in one
    # direction may still be present in the other direction's read.
    sites.sort(
        key=lambda s: (
            s.tier != "scip",
            -s.confidence,
            s.path,
            s.line,
            s.to_symbol,
            s.from_symbol,
            s.to_symbol_id,
            s.from_symbol_id,
        )
    )
    kept: dict[int, Site] = {}
    remaining = connectivity._MAX_SITES
    limit = connectivity._MAX_NEIGHBORS
    search = c.model_copy(update={"edges": []})
    graph = neighborhood(project(search), base)
    frontier = set(graph.seeds)
    seen = set(frontier)
    sampled = False
    for hop in range(2):
        for incoming in (True, False):
            counts: Counter[str] = Counter()
            for i, site in enumerate(sites):
                sid = site.to_symbol_id if incoming else site.from_symbol_id
                if sid not in frontier:
                    continue
                counts[sid] += 1
                if counts[sid] > limit + 1:
                    continue
                if counts[sid] > limit:
                    if not hop:
                        return None
                    sampled = True
                remaining -= 1
                seen.update(v for v in (site.to_symbol_id, site.from_symbol_id) if v)
                if remaining < 0 or len(seen) > connectivity._MAX_NODES:
                    return None
                kept[i] = site
        search = c.model_copy(update={"edges": list(kept.values())})
        graph = neighborhood(project(search), base)
        frontier = set(graph.adjacent) - set(graph.seeds)
        if not frontier:
            break
    graph.partial |= sampled
    return search, graph


def _helpers(
    c: Capture,
    graph: Neighborhood,
    nodes: dict[str, Definition],
    base: list[str],
    exact: set[str],
    values: dict[str, float],
) -> list[str]:
    if not c.query or graph.partial or not values:
        return []
    request = connectivity.directed_request(c.query, [nodes[u] for u in base])
    if request is None:
        return []
    seeds: dict[str, CodeUnit] = {u: nodes[u] for u in graph.seeds}
    units: dict[str, CodeUnit] = {u: nodes[u] for u in graph.adjacent}
    spans = {
        u: dict(
            path=d.path,
            qualified_name=d.symbol,
            start_line=d.start_line,
            end_line=d.end_line,
            extent_commit=c.stamp.revision,
        )
        for u, d in units.items()
    }
    evidence = connectivity._RouteEvidence(
        request,
        {key: {"value": value} for key, value in (c.compiler_watermarks or {}).items()},
        compiler_seen=c.compiler_watermarks is None,
    )
    # The two reads cover outgoing calls from seeds and their immediate neighbors.
    evidence.outgoing.update(seeds)
    for u in seeds:
        evidence.outgoing.update(graph.adjacent[u])
    rows = []
    for site in c.edges:
        u, v = site.from_symbol_id, site.to_symbol_id
        if u not in evidence.outgoing and v not in evidence.outgoing:
            continue
        evidence.compiler_seen |= site.tier == "scip"
        if not site.verified or not site.resolved or site.via or site.via_override:
            evidence.skipped.add((u, v))
            continue
        rows.append(
            site.model_dump()
            | dict(
                from_qualified_name=site.from_symbol,
                to_qualified_name=site.to_symbol,
                indexed_commit=site.stamp.revision,
            )
        )
    calls: dict[tuple[str, str], str] = {}
    connectivity._record(rows, spans, calls, evidence)
    path = connectivity._helpers(evidence, graph, calls, spans, seeds, exact, values)
    # A missing step can only join a batch already fetching a scored definition.
    ranked = set(base)
    if values.keys() <= ranked and not ranked.issuperset(path):
        return []
    return connectivity._complete(path, spans, seeds, units, None)


def rank(
    c: Capture, nodes: dict[str, Definition], base: list[str], arm: str, *, started: float
) -> tuple[list[str], Row]:
    if arm not in ARMS:
        raise ValueError("invalid arm")
    info: Row = dict(
        partial=False, graph_attempted=False, graph_used=False, candidates=0, discounted=0
    )
    if arm == "baseline" or c.abstain:
        return base, info
    delivery = arm in ("baseline_delivery", "connections_delivery")
    values: dict[str, float] = {}
    exact = {u for u in base if nodes[u].exact}
    helpers = []
    walk_started = perf_counter()
    # Budget.left_ms gives live ranking whole milliseconds.
    remaining = c.latency_ms - c.search_ms - 1000 * (walk_started - started)
    allowed = connectivity.walk_budget_ms(max(0, int(remaining)), metric="connectivity")
    if arm != "baseline_delivery" and len({nodes[u].concept for u in base} - {""}) >= 2:
        info["graph_attempted"] = allowed > 0
        if c.graph_ms >= allowed:
            return base, info | dict(partial=True, deadline=True)
        walk_inputs = _search_graph(c, base)
        if walk_inputs is None:
            info["partial"] = True
        else:
            search, n = walk_inputs
            # Only scores eligible to change the order contribute to the ranking.
            values = {u: score for u, score in support(n).items() if not nodes[u].exact}
            helpers = _helpers(search, n, nodes, base, exact, values)
            info.update(
                partial=n.partial,
                graph_used=bool(values),
                candidates=len(values.keys() | set(helpers)),
                nodes=len(n.adjacent),
                edges=sum(map(len, n.adjacent.values())) // 2,
            )
            if values and arm in ("ppr", "weighted"):
                walk = personalized(n, weighted=arm == "weighted")
                values = {u: walk[u] for u in values}
    order = base
    if values or delivery:
        discounts = {}
        if delivery:
            for u in (set(base) | values.keys()) - exact:
                if fraction := overlap(c, nodes[u]):
                    discounts[u] = fraction
            info["discounted"] = len(discounts)
        order = blend(base, exact, values, discounts)
        if helpers:
            helpers.sort(key=lambda u: u not in values)
            order = (
                order[: len(exact)] + helpers + [u for u in order[len(exact) :] if u not in helpers]
            )
    if info["graph_attempted"] and c.graph_ms + 1000 * (perf_counter() - walk_started) >= allowed:
        return base, info | dict(partial=True, deadline=True, graph_used=False, discounted=0)
    return order, info


def pack(nodes: dict[str, Definition], order: list[str], budget: int) -> tuple[list[Row], int]:
    """Every arm pays for the same representation. Never replace an exact hit on overflow."""

    def entry(u: str) -> Row:
        d = nodes[u]
        return d.outline_row() | {"body": d.numbered()}

    kept = {u: entry(u) for u in order if nodes[u].exact}
    if estimate_json_tokens({"results": list(kept.values())}) > budget:
        return [], 0
    for u in order:
        if u in kept:
            continue
        candidate = entry(u)
        if estimate_json_tokens({"results": [*kept.values(), candidate]}) <= budget:
            kept[u] = candidate
    page = [kept[u] for u in order if u in kept]
    return page, estimate_json_tokens({"results": page}) if page else 0


def metrics(c: Capture, kept: list[Row]) -> Row:
    gold = set(c.gold)
    required = {path for path, _ in gold}
    paths = ranked_files(row["path"] for row in kept)
    found: set[tuple[str, int]] = set()
    first_line = None
    unrelated = 0
    for i, row in enumerate(kept, 1):
        hits = {
            (p, line)
            for p, line in gold
            if row["body"] and p == row["path"] and row["start"] <= line <= row["end"]
        }
        if hits:
            first_line = first_line or i
            found.update(hits)
        elif row["body"]:
            unrelated += estimate_json_tokens(row["body"])
    return dict(
        file_metrics(paths, sorted(required)),
        files=paths,
        page_file_recall=len(set(paths) & required) / len(required),
        recall_at_5=len(set(paths[:5]) & required) / len(required),
        line_recall=len(found) / len(gold),
        first_line_rank=first_line,
        unrelated_source_tokens=unrelated,
    )


def evaluate(c: Capture, arm: str, budget: int) -> Row:
    started = perf_counter()
    nodes = c.visible()
    base = list(dict.fromkeys(u for u in c.ranked if u in nodes))
    order, info = rank(c, nodes, base, arm, started=started)
    recorded = c.search_ms + (c.graph_ms if info["graph_attempted"] else 0)
    kept, spent = pack(nodes, order, budget)
    elapsed = 1000 * (perf_counter() - started)
    if recorded + elapsed > c.latency_ms:
        info.update(partial=True, deadline=True, graph_used=False, discounted=0)
        if c.search_ms > c.latency_ms:
            kept, spent = [], 0
        elif order != base:
            kept, spent = pack(nodes, base, budget)
            elapsed = 1000 * (perf_counter() - started)
    return dict(
        id=c.id,
        language=c.language,
        arm=arm,
        budget=budget,
        ids=[item["id"] for item in kept],
        estimated_tokens=spent,
        recorded_ms=recorded,
        replay_ms=elapsed,
        abstain=c.abstain,
        exact_overflow=c.search_ms <= c.latency_ms
        and any(nodes[u].exact for u in base)
        and not kept,
        **info,
        **metrics(c, kept),
    )


def summary(rows: list[Row]) -> Row:
    keys = (
        "hit@1",
        "page_file_recall",
        "recall_at_5",
        "line_recall",
        "unrelated_source_tokens",
        "estimated_tokens",
        "partial",
        "graph_used",
    )
    ms = sorted(r["recorded_ms"] + r["replay_ms"] for r in rows)
    return dict(
        n=len(rows),
        p95_ms=ms[ceil(0.95 * len(ms)) - 1],
        **{k: mean(float(r[k]) for r in rows) for k in keys},
    )


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("predictions", type=Path)
    p.add_argument("--budgets", nargs="+", type=int, default=[400, 900, 1800, 3600])
    args = p.parse_args()
    if min(args.budgets) <= 0 or len(set(args.budgets)) != len(args.budgets):
        p.error("each budget must be positive and distinct")
    groups: dict[str, list[Row]] = defaultdict(list)
    seen = set()
    with args.manifest.open() as data, args.predictions.open("x") as out:
        for line in data:
            c = Capture.model_validate_json(line)
            if c.id in seen:
                p.error("duplicate query")
            seen.add(c.id)
            for budget in args.budgets:
                for arm in ARMS:
                    row = evaluate(c, arm, budget)
                    print(json.dumps(row), file=out)
                    groups[f"{arm}/{budget}"].append(row)
                if c.route:
                    result = bundle(c, budget)
                    print(
                        json.dumps(
                            dict(
                                id=c.id,
                                budget=budget,
                                arm="flow",
                                flow=result.get("flow", result),
                                partial=result.get("partial", True),
                                estimated_tokens=estimate_json_tokens(result)
                                if "flow" in result
                                else 0,
                            )
                        ),
                        file=out,
                    )
    if not groups:
        p.error("empty capture")
    print(json.dumps({key: summary(rows) for key, rows in groups.items()}, indent=2))


if __name__ == "__main__":
    main()
