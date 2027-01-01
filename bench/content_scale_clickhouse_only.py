"""Rung L's clickhouse_only section (`bench/content_scale_gates.py` `clickhouse_only`): the
ClickHouse-only statement shapes, and each op's read statements a call of a fixed workload,
as before.

    LOOM_ENV_FILE= PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_clickhouse_only \
        --org <org> --out clickhouse_only.json
    LOOM_ENV_FILE= PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_clickhouse_only \
        --org <org> --record bench/content_scale_clickhouse_only_reads.json

Each run takes a fresh, migrated ClickHouse-only stack: a server at LOOM_BASE_URL, a
person's token in LOOM_API_KEY (`loom mint-token --user-token`; a bot's write must declare
what it derives from) that writes `--namespace` in `--org`, and the server's ClickHouse at
LOOM_CH_*. Exit 0 once the file is written (`judge` gives the verdict) and 2 on a refusal:
no baseline for `--out`, a variable unset, a server under another authority, or a stack
that already served a memory request or holds a memory. What it counts:
docs/benchmarks/running.md#content-scale-ladder.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from statistics import median_low
from typing import Any

import httpx

from bench import _http
from tests.analyzer import corpus

BASELINE = Path(__file__).with_name("content_scale_clickhouse_only_reads.json")
# The fixed workload: each op in this order, CALLS times, the ClickHouse-only memory path.
WORKLOAD = ("memory.set", "memory.get", "memory.search", "memory.delete")
CALLS = 10
AGENT = "bench"
REFUSED = 2

# Each request's read statements: its finished initial SELECTs, whose `log_comment` is
# "<op> <request id> <call tag>", on Loom's database and not on system tables, as
# `bench/ch_cost_by_op.py` filters a request's statements. Statements, not rows read: the
# rows a statement reads from a small table follow the parts background merges have left,
# so two runs of one build on two fresh stacks read different rows. Reads of the lock table
# count once for each statement shape: a write's work after its answer polls a lock that
# other calls' work may hold, as often as the wait takes, while a new lock read on an op's
# path still adds one.
READS = """
WITH has(tables, concat(currentDatabase(), '._migration_lock')) AS lock
SELECT
    splitByChar(' ', log_comment)[2] AS request,
    countIf(NOT lock) + uniqExactIf(normalized_query_hash, lock) AS reads
FROM system.query_log
WHERE type = 'QueryFinish'
  AND event_date >= yesterday()
  AND is_initial_query
  AND query_kind = 'Select'
  AND has(databases, currentDatabase())
  AND query NOT ILIKE '%system.%'
  AND request IN {ids:Array(String)}
GROUP BY request
"""
# Nonzero on a stack that served a memory request or holds a memory: an earlier run's
# deletion refuses the workload's keys, and another org's rows change what it reads. A
# request's statements carry its id after the op; a loop's carry the op alone.
USED = """
SELECT (SELECT count() FROM memory) + (
    SELECT count() FROM system.query_log
    WHERE has(databases, currentDatabase())
      AND startsWith(log_comment, 'memory.')
      AND splitByChar(' ', log_comment)[2] != ''
)
"""


def body(op: str, org: str, namespace: str, i: int) -> dict[str, Any]:
    """The `i`th call's body of `op`: the same on every build, so two runs send the same."""
    key = f"clickhouse-only-{i}"
    identity = {"org": org, "namespace": namespace, "agent": AGENT}
    if op == "memory.set":
        value = f"Fact {i} of the fixed workload: the ladder writes it on every build."
        return {**identity, "memory_key": key, "memory_type": "semantic", "value": value}
    if op == "memory.search":
        return {**identity, "query": f"fact {i} of the fixed workload"}
    return {**identity, "memory_key": key}


def workload(
    client: httpx.Client, base_url: str, token: str, org: str, ns: str
) -> list[tuple[str, str]]:
    """Send the workload; each call's op and request id."""
    calls = []
    for op in WORKLOAD:
        for i in range(CALLS):
            url = f"{base_url.rstrip('/')}/v1/{op}"
            r = _http.post(client, url, body(op, org, ns, i), token=token)
            calls.append((op, r.headers["X-Request-Id"]))
    return calls


def reads_a_call(calls: Sequence[tuple[str, str]], found: Mapping[str, int]) -> dict[str, int]:
    """Each workload op's read statements a call from each request's in `found`: the median
    over its calls, so a call that fills a cache does not move it. A call that read nothing
    counts 0."""
    return {
        op: median_low([found.get(request, 0) for o, request in calls if o == op])
        for op in WORKLOAD
    }


def used(client: Any) -> bool:
    """Whether the stack already served a memory request or holds a memory."""
    client.command("SYSTEM FLUSH LOGS query_log")
    return bool(client.command(USED))


def reads(client: Any, calls: Sequence[tuple[str, str]]) -> dict[str, int]:
    """The workload's read statements a call, once the query log holds its requests."""
    client.command("SYSTEM FLUSH LOGS query_log")
    ids = [request for _, request in calls]
    rows = client.query(READS, parameters={"ids": ids}).named_results()
    found = {str(r["request"]): int(r["reads"]) for r in rows}
    if not found:
        raise SystemExit("the query log holds no statement of the workload's requests")
    return reads_a_call(calls, found)


def shapes_verdict(
    rendered: dict[str, corpus.Shape], committed: Mapping[str, str], client: Any
) -> str:
    """`pass` when the rendered shapes are those `committed` holds and each passes the
    analyzer on `client`'s ClickHouse, which holds every migration of the checkout."""
    if set(rendered) != set(committed) or corpus.pending_migrations(client):
        return "fail"
    verdicts = corpus.check(rendered, client)
    checked = [v for v in verdicts if v.cls != corpus.UNCHECKED]
    return "pass" if checked and all(v.ok for v in verdicts) else "fail"


def section(shapes: str, before: Mapping[str, int], after: Mapping[str, int]) -> dict[str, Any]:
    """The section the clickhouse_only gate reads."""
    ops = sorted({*before, *after})
    return {"shapes": shapes, "reads": {op: [before.get(op), after.get(op)] for op in ops}}


def refuse(message: str) -> int:
    print(f"refused: {message}", file=sys.stderr)
    return REFUSED


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--org", required=True, help="the org LOOM_API_KEY writes in")
    ap.add_argument("--namespace", default="clickhouse-only", help="the workload's namespace")
    out = ap.add_mutually_exclusive_group(required=True)
    out.add_argument("--out", type=Path, help="write the clickhouse_only section")
    out.add_argument("--record", type=Path, help="write this run's reads, the baseline")
    ap.add_argument("--baseline", type=Path, default=BASELINE, help="the committed reads")
    args = ap.parse_args(argv)
    # No default: the run writes, so it names the ladder's own stack.
    unset = [n for n in ("LOOM_BASE_URL", "LOOM_API_KEY", "LOOM_CH_HOST") if not os.environ.get(n)]
    if unset:
        return refuse(f"{', '.join(unset)} unset: they name the ladder's ClickHouse-only stack")
    base_url, token = os.environ["LOOM_BASE_URL"], os.environ["LOOM_API_KEY"]
    if args.out and not args.baseline.exists():
        return refuse(f"no baseline at {args.baseline}: record one with --record")
    with httpx.Client() as http:
        health = http.get(f"{base_url.rstrip('/')}/v1/health").json()
        authority = health.get("storage_authority")
        if authority != "clickhouse":
            return refuse(f"the server runs under the {authority} authority, not ClickHouse's")
        ch = corpus.ch_client()
        if used(ch):
            return refuse(
                "the stack already served a memory request or holds a memory: run on a fresh one"
            )
        calls = workload(http, base_url, token, args.org, args.namespace)
    after = reads(ch, calls)
    if args.record:
        args.record.write_text(json.dumps(after, indent=2) + "\n")
        return 0
    _, rendered = asyncio.run(corpus.render_all())
    shapes = shapes_verdict(rendered, corpus.read_shapes(), ch)
    before = json.loads(args.baseline.read_text())
    args.out.write_text(json.dumps(section(shapes, before, after), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
