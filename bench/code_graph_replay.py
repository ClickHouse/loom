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

Record only prior session events. Advance epoch on edit, compaction, revocation or reset.
Use kind delivered only for confirmed client-visible lines. The collector must filter all
input by the current grant and stamp the scope accordingly. Predictions contain identifiers
and paths, so keep them with the capture. Times combine recorded reads and local replay.
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter

from bench.code_graph import (
    Capture,
    Definition,
    Row,
    bundle,
    neighborhood,
    personalized,
    project,
    support,
)
from bench.swebench_localization import file_metrics, ranked_files
from server.code.domain.units import estimate_json_tokens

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


def rank(
    c: Capture, nodes: dict[str, Definition], base: list[str], arm: str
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
    if arm != "baseline_delivery" and len({nodes[u].concept for u in base} - {""}) >= 2:
        info["graph_attempted"] = True
        if c.search_ms + c.graph_ms >= c.latency_ms:
            return base, info | dict(partial=True, deadline=True)
        n = neighborhood(project(c), base)
        # Only scores eligible to change the order contribute to the ranking.
        values = {u: score for u, score in support(n).items() if not nodes[u].exact}
        info.update(
            partial=n.partial,
            graph_used=bool(values),
            candidates=len(values),
            nodes=len(n.adjacent),
            edges=sum(map(len, n.adjacent.values())) // 2,
        )
        if values and arm in ("ppr", "weighted"):
            walk = personalized(n, weighted=arm == "weighted")
            values = {u: walk[u] for u in values}
    if not values and not delivery:
        return base, info
    return blend(c, nodes, base, values, info, delivery=delivery), info


def blend(
    c: Capture,
    nodes: dict[str, Definition],
    base: list[str],
    values: dict[str, float],
    info: Row,
    *,
    delivery: bool,
) -> list[str]:
    peak = max(values.values(), default=1.0)
    weights = {u: 1 / (i + 1) for i, u in enumerate(base)}
    exact = [u for u in base if nodes[u].exact]
    candidates = (weights.keys() | values.keys()) - set(exact)
    scores = {u: weights.get(u, 0) + 0.65 * values.get(u, 0) / peak for u in candidates}
    if delivery:
        for u in candidates:
            if fraction := overlap(c, nodes[u]):
                scores[u] *= 1 - 0.3 * fraction
                info["discounted"] += 1
    ordered = sorted(candidates, key=lambda u: (-scores[u], -weights.get(u, 0), u))
    if not values:
        # The delivery-only arm changes only the relative order of non-exact hits.
        remaining = iter(ordered)
        return [u if nodes[u].exact else next(remaining) for u in base]
    return exact + ordered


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
        recall_at_5=len(set(paths[:5]) & required) / len(required),
        line_recall=len(found) / len(gold),
        first_line_rank=first_line,
        unrelated_source_tokens=unrelated,
    )


def evaluate(c: Capture, arm: str, budget: int) -> Row:
    started = perf_counter()
    nodes = c.visible()
    base = list(dict.fromkeys(u for u in c.ranked if u in nodes))
    order, info = rank(c, nodes, base, arm)
    recorded = c.search_ms + (c.graph_ms if info["graph_attempted"] else 0)
    kept, spent = pack(nodes, order, budget)
    elapsed = 1000 * (perf_counter() - started)
    if recorded + elapsed > c.latency_ms:
        info.update(partial=True, deadline=True, graph_used=False, discounted=0)
        kept, spent = pack(nodes, base, budget) if c.search_ms <= c.latency_ms else ([], 0)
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
