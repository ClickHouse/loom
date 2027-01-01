"""Rung L's clickhouse_only section (`bench/content_scale_gates.py` `clickhouse_only`): the
ClickHouse-only statement shapes, and each op's rows read a call of a fixed workload, as
before.

    LOOM_ENV_FILE= PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_clickhouse_only \
        --org <org> --out clickhouse_only.json
    LOOM_ENV_FILE= PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_clickhouse_only \
        --org <org> --record bench/content_scale_clickhouse_only_reads.json

Both run on the ladder's ClickHouse-only stack, fresh and migrated: a Loom server at
LOOM_BASE_URL under the ClickHouse authority, a token in LOOM_API_KEY that writes
`--namespace` in `--org`, and the server's ClickHouse at LOOM_CH_*. The workload sends each
op of `WORKLOAD` `CALLS` times, one call at a time, with the same bodies on every build. An
op's rows read a call are the rows its requests' statements read, from system.query_log,
joined by each call's request id as `bench/ch_cost_by_op.py` joins a request's statements,
over the calls. `--record` writes them, the baseline, which is committed; a change that
moves an op's reads on purpose records it again on the same stack, and its diff is
reviewed as tests/analyzer/shapes.txt's is.

`--out` writes the section: `reads` holds each op's rows a call in the baseline and in this
run, None where one lacks the op, and `shapes` is `pass` when the analyzer corpus renders
the shapes tests/analyzer/shapes.txt holds, no more and no fewer, and each passes the
analyzer on the stack's migrated ClickHouse: the checks of tests/analyzer/test_corpus.py
that read the file and the stack. The corpus renders with the settings the environment
gives, so run it as the corpus's `--write` runs, with `LOOM_ENV_FILE=` and LOOM_CH_*
exported. Exit 0 once the file is written, whatever it holds: `judge` gives the verdict.
Exit 2 on a refusal: no baseline for `--out`, LOOM_BASE_URL, LOOM_API_KEY or LOOM_CH_HOST
unset, or a server under another authority.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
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

# Each op's rows read over the finished initial statements of the calls' requests, whose
# `log_comment` is "<op> <request id>", on Loom's database and not on system tables, as
# `bench/ch_cost_by_op.py` counts them.
READS = """
SELECT splitByChar(' ', log_comment)[1] AS op, sum(read_rows) AS rows
FROM system.query_log
WHERE type = 'QueryFinish'
  AND event_date >= yesterday()
  AND is_initial_query
  AND has(databases, currentDatabase())
  AND query NOT ILIKE '%system.%'
  AND splitByChar(' ', log_comment)[2] IN {ids:Array(String)}
GROUP BY op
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


def workload(client: httpx.Client, base_url: str, token: str, org: str, ns: str) -> list[str]:
    """Send the workload; each call's request id."""
    ids = []
    for op in WORKLOAD:
        for i in range(CALLS):
            url = f"{base_url.rstrip('/')}/v1/{op}"
            r = _http.post(client, url, body(op, org, ns, i), token=token)
            ids.append(r.headers["X-Request-Id"])
    return ids


def rows_a_call(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Each workload op's rows read a call from `READS`'s rows; 0 for an op that read
    none."""
    found = {str(r["op"]): int(r["rows"]) for r in rows}
    return {op: round(found.get(op, 0) / CALLS) for op in WORKLOAD}


def reads(client: Any, ids: Sequence[str]) -> dict[str, int]:
    """The workload's rows read a call, once the query log holds its requests."""
    client.command("SYSTEM FLUSH LOGS query_log")
    rows = list(client.query(READS, parameters={"ids": list(ids)}).named_results())
    if not rows:
        raise SystemExit("the query log holds no statement of the workload's requests")
    return rows_a_call(rows)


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
        ids = workload(http, base_url, token, args.org, args.namespace)
    ch = corpus.ch_client()
    after = reads(ch, ids)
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
