"""Run pinned, scripted code retrieval against a local Loom test server or saved replies."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections import Counter
from math import isfinite
from pathlib import Path
from statistics import mean
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from bench._http import apost
from bench.swebench_localization import (
    file_metrics,
    instance_from_row,
    percentile,
    query_text,
    ranked_files,
)

Row = dict[str, Any]

TOOLS = {
    "code.search": "results",
    "code.grep": "matches",
    "code.symbol": "definitions",
    "code.read": "results",
    "code.callers": "edges",
    "code.callees": "edges",
}
FIELDS = {
    "code.search": {"query", "top_k", "token_budget"},
    "code.grep": {"pattern", "path_prefix"},
    "code.symbol": {"name", "token_budget", "include_body"},
    "code.read": {"path", "start_line", "end_line"},
    "code.callers": {"name"},
    "code.callees": {"name"},
}


def task_from_row(row: Row) -> Row:
    """Accept an explicit gold set or derive the files present before a patch."""
    if "instance_id" in row:
        item = instance_from_row(row)
        row = dict(
            row,
            id=item.instance_id,
            repo=item.repo,
            revision=item.base_commit,
            query=query_text(item.problem_statement)[0],
            gold=list(item.gold),
        )
    if any(
        not isinstance(row.get(k), str) or not row[k].strip()
        for k in ("id", "language", "repo", "revision", "org", "namespace", "query")
    ):
        raise ValueError("missing task identity or query")
    for key in ("org", "namespace"):
        if row[key].strip() != row[key] or row[key] == "-":
            raise ValueError("pin an explicit scope without padding")
    revision = row["revision"]
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("pin a full commit")
    if not isinstance(row.get("gold"), list) or not all(
        isinstance(f, str) and f for f in row["gold"]
    ):
        raise ValueError("expected a gold file list")
    requests(row)
    return row


_METHODS = ("support", "pagerank", "weighted")
_WORK = frozenset(
    ["focus_paths", "focus_swaps"]
    + [
        f"connectivity_{key}"
        for key in (
            *_METHODS,
            "seeds",
            "reads",
            "nodes",
            "edges",
            "compiler",
            "candidates",
            "ms",
            "sampled",
            "partial",
        )
    ]
)


def _options(task: Row) -> Row:
    if "ranking" not in task:
        return {}
    from server.code.api.models_search import CodeSearchInput

    options = task["ranking"]
    if (
        not isinstance(options, dict)
        or not options
        or options.keys() - {"connectivity", "focus_paths"}
    ):
        raise ValueError("unsupported ranking settings")
    CodeSearchInput(query=task["query"], **options)
    return options


def _receipt(task: Row, step: Row) -> Row:
    assigned = task.get("ranking", {})
    if step.get("ranking", {}) != assigned:
        raise ValueError("recorded ranking assignment differs from task")
    raw = step["reply"].get("retrieval_work", {})
    result = ranking_work(
        assigned.get("connectivity", "off"), len(set(assigned.get("focus_paths", []))), raw
    )
    return result if assigned else {}


def ranking_work(method: str, focus_count: int, raw: Row) -> Row:
    """Check actual server counters for one search with the recorded settings."""
    if not isinstance(raw, dict):
        raise ValueError("invalid ranking counters")
    work = {k: v for k, v in raw.items() if k in _WORK}
    if any(type(v) is not int or v < 0 for v in work.values()):
        raise ValueError("invalid ranking counter")
    flags = [f"connectivity_{m}" for m in (*_METHODS, "partial", "sampled")]
    if any(work.get(k, 0) > 1 for k in flags):
        raise ValueError("invalid ranking flag")
    observed = [m for m in _METHODS if work.get(f"connectivity_{m}")]
    if (
        (observed and observed != [method])
        or (method == "off" and any(k.startswith("connectivity_") for k in work))
        or ("focus_paths" in work and work["focus_paths"] != focus_count)
        or ("focus_swaps" in work and not focus_count)
        or (observed and work.get("connectivity_candidates") and "focus_swaps" in work)
    ):
        raise ValueError("ranking counters differ from assignment")
    graph = "off" if method == "off" else "unobserved"
    if observed:
        graph = "ran" if work.get("connectivity_candidates") else "no_candidates"
    if work.get("connectivity_partial") or work.get("connectivity_sampled"):
        graph = "sampled" if observed and work.get("connectivity_sampled") else "partial"
    focus = "off" if not focus_count else "unobserved"
    if work.get("focus_paths") and "focus_swaps" in work:
        focus = "ran"
    return dict(connectivity=method, graph=graph, focus=focus, work=work)


def _ranking_counts(rows: list[Row]) -> Row:
    receipts = [r["ranking"] for r in rows if "ranking" in r]
    if not receipts:
        return {}
    arms = {(r["connectivity"], r["focus"] != "off") for r in receipts}
    if len(arms) != 1 or len(receipts) != len(rows):
        raise ValueError("mixed ranking assignments")
    return dict(
        connectivity=receipts[0]["connectivity"],
        graph_states=dict(Counter(r["graph"] for r in receipts)),
        focus_states=dict(Counter(r["focus"] for r in receipts)),
    )


def _gold_cost(rows: list[Row], milestone: str) -> Row:
    """For misses, charge the attempted trace up to the stopping boundary."""
    hits = [r[milestone] for r in rows if r[milestone] is not None]
    calls = sum(r[milestone]["calls"] if r[milestone] else len(r["ops"]) for r in rows)
    tokens = sum((r[milestone] or r)["estimated_tokens"] for r in rows)
    ms = sum((r[milestone] or r)["latency_ms"] for r in rows)
    return {
        "hits": len(hits),
        "misses": len(rows) - len(hits),
        "p50_calls": percentile([h["calls"] for h in hits], 50),
        "p95_calls": percentile([h["calls"] for h in hits], 95),
        "p95_ms": percentile([h["latency_ms"] for h in hits], 95),
        "ms_per_hit": ms / len(hits) if hits else None,
        "calls_per_hit": calls / len(hits) if hits else None,
        "estimated_tokens_per_hit": tokens / len(hits) if hits else None,
    }


def summary(rows: list[Row]) -> Row:
    if not rows:
        raise ValueError("empty cohort")
    ms = [r["latency_ms"] for r in rows]
    metrics = (
        "hit@1",
        "hit@5",
        "hit@10",
        "recall@1",
        "recall@5",
        "recall@10",
        "rr",
        "estimated_tokens",
    )
    rates = {k: mean(float(r[k]) for r in rows) for k in metrics}
    rates["mrr"] = rates.pop("rr")
    return {
        "n": len(rows),
        **_ranking_counts(rows),
        "first_gold": _gold_cost(rows, "first_gold"),
        "all_gold": _gold_cost(rows, "all_gold"),
        "states": dict(Counter(r["state"] for r in rows)),
        "p50_ms": percentile(ms, 50),
        "p95_ms": percentile(ms, 95),
        **rates,
    }


def requests(t: Row) -> list[Row]:
    plan: list[Row] = [{"op": "code.search", "args": {"query": t["query"], "top_k": 10}}] + t.get(
        "followups", []
    )
    if (
        len(plan) > 8
        or not t["gold"]
        or not t["revision"]
        or type(t["tokens"]) is not int
        or t["tokens"] < 1
        or type(t["latency_ms"]) not in (float, int)
        or not isfinite(t["latency_ms"])
        or t["latency_ms"] <= 0
    ):
        raise ValueError("invalid task or budget")
    for q in plan:
        op = q["op"]
        if op not in TOOLS or not isinstance(q["args"], dict) or set(q["args"]) - FIELDS[op]:
            raise ValueError("unsupported retrieval operation or arguments")
        required = {
            "code.search": ("query",),
            "code.grep": ("pattern",),
            "code.read": ("path", "start_line"),
        }.get(op, ("name",))
        if any(not q["args"].get(key) for key in required):
            raise ValueError("missing retrieval argument")
    plan[0]["args"].update(_options(t))
    return plan


def _predictions(task: Row, step: Row, ms: float, tokens: int) -> tuple[str, list[str]]:
    """Only on-time replies from the expected checkout can supply a prediction."""
    op, reply = step["op"], step["reply"]
    # Even a rejected reply can show that two requests read different checkouts.
    stamp = reply.get("as_of") or {}
    if stamp and (
        not isinstance(stamp, dict)
        or stamp.get("commit") != task["revision"]
        or stamp.get("stale") is not False
    ):
        return "unverified_revision", []
    if ms > task["latency_ms"] or tokens > task["tokens"]:
        return ("late" if ms > task["latency_ms"] else "oversize"), []
    if step.get("failed") or reply.get("error") or not isinstance(reply.get(TOOLS[op]), list):
        return "failed", []
    if op in {"code.search", "code.read", "code.grep"} and not stamp:
        return "unverified_revision", []
    state = "ok"
    if (
        reply.get("partial")
        or reply.get("degraded")
        or reply.get("not_covered")
        or reply.get("abstain_code") in ("not_covered", "pattern_too_broad")
        or reply.get("definitions_partial")
        or reply.get("contexts_partial")
        or reply.get("epistemic") == "partial"
        or reply.get("uses_truncated")
        or reply.get("cut")
        or reply.get("truncated")
        or stamp.get("failing_tiers")
    ):
        state = "partial"
    items = reply[TOOLS[op]]
    if op == "code.read":
        # A path supplied to the reader is not a new prediction.
        if any(item.get("status") != "complete" for item in items):
            state = "partial"
        return state, []
    return state, [r["path"] for r in items if r.get("path") and r.get("resolved") is not False]


def score(task: Row, steps: list[Row], mode: str) -> Row:
    if mode not in ("static", "interactive") or not steps or len(steps) > len(requests(task)):
        raise ValueError("invalid mode or trace length")
    allpaths: list[str] = []
    first: Row | None = None
    complete: Row | None = None
    gold = set(task["gold"])
    remaining = gold.copy()
    ms = 0.0
    tokens = 0
    state = "ok"
    trace: list[str] = []
    receipt: Row = {}
    for q, step in zip(requests(task), steps, strict=False):
        op = q["op"]
        if step["op"] != op or not isfinite(step["ms"]) or step["ms"] < 0:
            raise ValueError("trace does not match the plan")
        reply = step["reply"]
        if not isinstance(reply, dict):
            raise ValueError("malformed reply")
        if op == "code.search":
            if trace:
                _receipt({}, step)
            else:
                receipt = _receipt(task, step)
        ms += step["ms"]
        tokens += len(json.dumps(reply, separators=(",", ":"), ensure_ascii=False)) // 4
        trace.append(op)
        outcome, found = _predictions(task, step, ms, tokens)
        if outcome == "unverified_revision":
            allpaths.clear()
            first = complete = None
        if outcome != "ok":
            state = outcome
        if outcome not in ("ok", "partial"):
            break
        allpaths.extend(found)
        if not remaining.isdisjoint(found):
            remaining.difference_update(found)
            reached = dict(calls=len(trace), latency_ms=ms, estimated_tokens=tokens)
            if first is None:
                first = reached
            if not remaining:
                complete = reached
        if mode == "static":
            break
    if state in ("ok", "partial") and mode != "static" and len(trace) < len(requests(task)):
        state = "incomplete"
    paths = ranked_files(allpaths)
    result = {k: task[k] for k in ("id", "language", "repo", "revision")}
    result.update(
        mode=mode,
        ranked_files=paths,
        first_gold=first,
        all_gold=complete,
        estimated_tokens=tokens,
        latency_ms=ms,
        over_time=ms > task["latency_ms"],
        state=state,
        ops=trace,
    )
    if receipt:
        result["ranking"] = receipt
    result.update(file_metrics(paths, task["gold"]))
    for k in (1, 5, 10):
        result[f"recall@{k}"] = len(set(paths[:k]) & gold) / len(gold)
    return result


async def run_task(client: httpx.AsyncClient, t: Row) -> list[Row]:
    steps: list[Row] = []
    for q in requests(t):
        op = q["op"]
        args = {**q["args"], "org": t["org"], "namespace": t["namespace"], "consumer": "bench"}
        if op == "code.search":
            args["fresh"] = True
        started = perf_counter()
        remaining = t["latency_ms"] - sum(s["ms"] for s in steps)
        if remaining <= 0:
            break
        try:
            async with asyncio.timeout(remaining / 1000):
                response = await apost(
                    client,
                    "/v1/" + op,
                    args,
                    token=os.getenv("LOOM_API_KEY", ""),
                    timeout_s=remaining / 1000,
                    waits_429=0,
                )
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            failed = False
        except httpx.HTTPStatusError as exc:
            # Keep the same JSON cost as a replay of the failed request.
            try:
                body = exc.response.json()
            except ValueError:
                body = {}
            data = body if isinstance(body, dict) else {}
            failed = True
        except (httpx.HTTPError, ValueError, TimeoutError):
            data = {}
            failed = True
        steps.append(
            {"op": op, "ms": 1000 * (perf_counter() - started), "reply": data, "failed": failed}
        )
        if len(steps) == 1 and "ranking" in t:
            steps[0]["ranking"] = t["ranking"].copy()
        if score(t, steps, "interactive")["state"] not in {"ok", "incomplete", "partial"}:
            break
    return steps


async def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest", type=Path)
    p.add_argument("predictions", type=Path)
    p.add_argument("--local", help="Explicit loopback test server URL. This option runs retrieval.")
    p.add_argument("--limit", type=int)
    p.add_argument(
        "--summary", type=Path, help="Defaults to the predictions stem plus .summary.json."
    )
    args = p.parse_args(argv)
    if args.local:
        url = urlsplit(args.local)
        if (
            url.scheme not in ("http", "https")
            or url.hostname not in ("127.0.0.1", "localhost", "::1")
            or url.path not in ("", "/")
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            p.error("use a loopback server without credentials in the URL")
    if args.limit is not None and args.limit < 1:
        p.error("positive --limit required")
    summary_path = args.summary or args.predictions.with_suffix(".summary.json")
    if summary_path.resolve() == args.predictions.resolve():
        p.error("choose distinct prediction and summary paths")
    if summary_path.exists():
        raise FileExistsError(summary_path)
    runs: dict[str, list[Row]] = {"static": [], "interactive": []}
    seen: set[str] = set()
    scopes: dict[tuple[str, str], tuple[str, str]] = {}
    async with httpx.AsyncClient(
        base_url=args.local or "http://localhost", trust_env=False
    ) as client:
        with args.manifest.open() as tasks, args.predictions.open("x") as out:
            for line in tasks:
                if args.limit and len(seen) >= args.limit:
                    break
                task = task_from_row(json.loads(line))
                key = (task["org"], task["namespace"])
                pinned = (task["repo"], task["revision"])
                if args.local and scopes.setdefault(key, pinned) != pinned:
                    raise ValueError("each local scope must name one frozen checkout")
                if task["id"] in seen:
                    raise ValueError("duplicate task id")
                seen.add(task["id"])
                steps = await run_task(client, task) if args.local else task["recorded"]
                for mode, group in runs.items():
                    result = score(task, steps, mode)
                    group.append(result)
                    print(json.dumps(result), file=out, flush=True)
    report = json.dumps({k: summary(v) for k, v in runs.items()}, indent=2)
    with summary_path.open("x") as output:
        print(report, file=output)
    print(report)


if __name__ == "__main__":
    asyncio.run(main())
