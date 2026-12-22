"""Reply characters of a search at the server's default bodies, measured on one build.

Over the namespaces an earlier `bench/longmemeval.py --keep-namespaces` run wrote, each
question is sent as a search three ways: `loom_search` over MCP at its default options,
and `memory.search` over HTTP at `top_k` 10 and 50 with no `bodies` and no `explain`.
The run prints the median and p95 characters of each call's reply and, apart from them,
of the per-hit `explanation` and `score_components` the reply carries. `--build` labels
the run, so a run on the release before a default change and one on the release that
makes it compare the two; `--out` appends one JSON line per call.

The searches read stored rows and make no model call, but each question's `loom_search`
mints a search token whose home is the question's namespace and revokes it after the
call. Run on request:

    PYTHONPATH=$PWD .venv/bin/python bench/search_reply_chars.py \\
        --reuse-csv bench/longmemeval.csv --build before --limit 50
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import statistics
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bench.longmemeval import _load_dataset, _pq
from bench.window_classes import AGENT, Server, Stop, mint_arm_token, revoke, search_reply

LOOM_SEARCH = "loom_search"
MEMORY_SEARCH_TOP_KS = (10, 50)
_EXPLAIN_FIELDS = ("explanation", "score_components")


def chars(reply: Any) -> int:
    """The characters of `reply` as compact JSON, the form both transports send."""
    return len(json.dumps(reply, separators=(",", ":"), ensure_ascii=False, default=str))


def explain_chars(hits: Iterable[Any]) -> int:
    """The characters the per-hit `explanation` and `score_components` of `hits` take."""
    return sum(
        chars(h[name])
        for h in hits
        if isinstance(h, Mapping)
        for name in _EXPLAIN_FIELDS
        if name in h
    )


def summary(build: str, call: str, sizes: list[tuple[int, int]]) -> dict[str, Any]:
    """The median and p95 reply and explanation characters of one call's `sizes`."""
    replies, explained = [s[0] for s in sizes], [s[1] for s in sizes]
    return {
        "build": build,
        "call": call,
        "questions": len(sizes),
        "median": int(statistics.median(replies)) if replies else 0,
        "p95": _pq(replies, 0.95),
        "explain_median": int(statistics.median(explained)) if explained else 0,
        "explain_p95": _pq(explained, 0.95),
    }


def kept_namespaces(path: Path) -> dict[str, str]:
    """Each question's namespace in a `--keep-namespaces` run's CSV, by question id."""
    with path.open(newline="", encoding="utf-8") as f:
        return {r["question_id"]: r["namespace"] for r in csv.DictReader(f) if r.get("namespace")}


async def _loom_search(server: Server, org: str, namespace: str, question: str) -> Any:
    from bench.agent_arms import McpSession  # slow to import, and only a run reads it

    name, token = mint_arm_token(server, org, namespace)
    try:
        async with httpx.AsyncClient() as client:
            session = McpSession(client, server.base_url, token, name=AGENT)
            await session.open()
            try:
                return await search_reply(session, question)
            finally:
                await session.close()
    finally:
        revoke(server, org, name)


async def measure(
    server: Server, org: str, questions: list[tuple[str, str]]
) -> dict[str, list[tuple[int, int]]]:
    """(reply, explanation) characters of each call, per (namespace, question)."""
    sizes: dict[str, list[tuple[int, int]]] = {LOOM_SEARCH: []}
    for namespace, question in questions:
        result = await _loom_search(server, org, namespace, question)
        memory = (result.get("structuredContent") or {}).get("memory") or {}
        sizes[LOOM_SEARCH].append((chars(result), explain_chars(memory.get("results") or [])))
        for top_k in MEMORY_SEARCH_TOP_KS:
            body = {
                "org": org,
                "namespace": namespace,
                "agent": "*",
                "query": question,
                # The question's namespace alone, whatever the deployment's default scope.
                "namespace_scope": "this",
            }
            out = server.post("/v1/memory.search", {**body, "top_k": top_k})
            call = f"memory.search top_k={top_k}"
            sizes.setdefault(call, []).append((chars(out), explain_chars(out.get("results") or [])))
    return sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777")
    )
    parser.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    parser.add_argument("--org", default="dev")
    parser.add_argument("--dataset", default="bench/datasets/longmemeval_s_cleaned.json")
    parser.add_argument("--reuse-csv", required=True, help="a --keep-namespaces run's CSV")
    parser.add_argument("--build", required=True, help="the label of this run, e.g. before")
    parser.add_argument("--limit", type=int, default=50, help="questions read; 0 for all")
    parser.add_argument("--out", default="", help="append one JSON line per call here")
    args = parser.parse_args(argv)

    namespaces = kept_namespaces(Path(args.reuse_csv))
    questions = [
        (namespaces[str(item["question_id"])], str(item["question"]))
        for item in _load_dataset(Path(args.dataset))
        if str(item.get("question_id", "")) in namespaces
    ]
    if args.limit:
        questions = questions[: args.limit]
    if not questions:
        print("no question of the dataset has a namespace in --reuse-csv", file=sys.stderr)
        return 2
    try:
        with httpx.Client() as client:
            server = Server(client, args.base_url, args.token)
            sizes = asyncio.run(measure(server, args.org, questions))
    except Stop as e:  # a refused token or call ends the run with its reason
        print(e, file=sys.stderr)
        return e.code
    rows = [summary(args.build, call, s) for call, s in sizes.items()]
    print(f"{'call':<24} {'median':>8} {'p95':>8} {'explain median':>15} {'explain p95':>12}")
    for r in rows:
        print(
            f"{r['call']:<24} {r['median']:>8} {r['p95']:>8} "
            f"{r['explain_median']:>15} {r['explain_p95']:>12}"
        )
    if args.out:
        with Path(args.out).open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
