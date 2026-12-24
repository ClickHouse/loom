"""The time Loom spends on a read op, per stage, with each request's statements counted.

Offline and free: the fake embedder, a ClickHouse and servers of your own. Three steps:

`load` writes memory namespaces of the sizes asked into the harness's ClickHouse, keys,
versions and two random vectors each, as `bench/scale_load.py` shapes them, under the org
`scale-speed`:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py load --sizes 10000,80000,340000

`proxy` puts a network round trip in front of that ClickHouse: each request waits `--rtt-ms`
before its first byte goes on, and a new connection waits `--connect-ms` (TCP and TLS)
before its first byte. On Linux the event loop sleeps whole milliseconds, so a fraction
rounds up there. The defaults, 2 ms and 26 ms, model a ClickHouse Cloud service as measured
with curl from a host in its region: a `SELECT 1` on an open connection began answering
after 2.7 to 3.8 ms, and on a new connection after 29 to 31 ms. Through the proxy, a local
server that answers in 1.2 ms begins answering after 3.2 ms and 29.2 ms. Point a server's
`LOOM_CH_PORT` at `--listen`:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py proxy --listen 18472 \\
        --target 127.0.0.1:18471

`measure` sends `--warm` requests (5) to each server and drops them, then sends `--n`
further requests, each with the same body to every `--base-url`, in a shuffled order per
request, as the measurement reader `latency-bench`, which no served row or recall credit
follows, in the default traffic class (`interactive`), which a call takes when no token
claim, namespace row or hint in the request names another. It prints, per server: the build
that answered (`LOOM_BUILD_COMMIT`), the client wall, its paired difference from the first
server with the 95% interval of that difference's median, the hits each answer held and how
many answers named a `degraded` reason, each stage `retrieval_work.stage_ms` reports, and
the ClickHouse statements each request sent (`system.query_log` of the ClickHouse `--env`
names, joined by the `x-request-id` its answer carries) with the longest chain of them that
ran one after another:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py measure --op memory.search \\
        --namespace speed-80000 --n 60 \\
        --base-url http://127.0.0.1:7872 --base-url http://127.0.0.1:7871

The settings of the harness ClickHouse and of each server, and the commands that start them,
are in the recipe of `docs/benchmarks/running.md` ("Load and latency"). Each value is shown
at p50 and at p99, or at its maximum when its row holds fewer than 563 values, which leave
the p99's 95% interval unbounded above (`scale_load.bounded_samples`). The report names any
other traffic class a server put the requests in.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from bench import _http
from bench._gate import measurement_fields
from bench.scale_load import (
    WORDS,
    _insert_keys,
    _key_cte,
    _pct,
    bounded_samples,
    ch_client,
    ch_kwargs,
    flush_logs,
    harness_env,
    own_stores,
    quantile_ci,
    random_vector,
)

ORG = "scale-speed"
# A measurement reader: no served row and no recall credit follow its reads, so a request's
# statements are the ones its answer waited for.
CONSUMER = "latency-bench"
# The default class, which a call takes when no token claim, namespace row or hint in the
# request names another. A consumer named for a bench is such a hint: it puts the reads in
# the bench class, whose ClickHouse settings (a thread cap, a lower priority) a default call
# does not run under. The field outranks that name.
TRAFFIC_CLASS = "interactive"


def serial_depth(spans: list[tuple[float, float]]) -> int:
    """The longest chain of `(start, end)` spans each starting after the one before ended:
    how many statements a request waited for one after another."""
    ordered = sorted(spans)
    depth = [1] * len(ordered)
    for i, (start, _) in enumerate(ordered):
        for j in range(i):
            if ordered[j][1] <= start:
                depth[i] = max(depth[i], depth[j] + 1)
    return max(depth, default=0)


# --- load ---------------------------------------------------------------------------


def keys_sql(namespace: str, start: int, count: int) -> str:
    """`scale_load`'s keys of one namespace of the harness's org: 1 to 4 versions a key over
    12 months, one agent, memory ids that differ by namespace."""
    return _key_cte(
        "single",
        tenants=1,
        orgs=1,
        months=12,
        start=start,
        count=count,
        agents=1,
        users=0,
        org_name=ORG,
        namespace=namespace,
    )


# Each row's key vector is drawn apart from its content vector (`scale_load.RANDOM_VECTOR`),
# as a written memory's key embedding differs from its content's.
KEY_VECTOR = random_vector("key")


def load(args: argparse.Namespace, ch: Any = None, sleep: Any = time.sleep) -> None:
    """Load the namespaces of `args.sizes`, then wait for the `loom` tables to stop merging
    (`_wait_for_merges`): every namespace's keys share the same monthly partitions, so a
    measurement taken while the load's parts merge finds fewer parts at each request. `ch`:
    the client of a ClickHouse the caller started, in place of the one the env file
    names."""
    ch = ch or ch_client(harness_env(args.env))
    own_stores(ch)
    for size in (int(s) for s in args.sizes.split(",")):
        namespace = f"speed-{size}"
        for start in range(0, size, args.batch):
            _insert_keys(
                ch,
                keys_sql(namespace, start, min(args.batch, size - start)),
                key_vector=KEY_VECTOR,
            )
        print(f"loaded {namespace}", flush=True)
    if not _wait_for_merges(ch, sleep):
        raise SystemExit(
            "the loom tables still merge after 10 minutes: measure once system.merges is empty"
        )
    print("merges done", flush=True)


def _wait_for_merges(ch: Any, sleep: Any) -> bool:
    """Whether the `loom` tables went 5 readings, a second apart, without a merge, within
    600 readings. The end of a merge step postpones the next one, so a single reading of no
    merge can fall between two steps."""
    idle = 0
    for _ in range(600):
        rows = ch.query(
            "SELECT count() FROM system.merges WHERE database = 'loom' AND NOT is_mutation"
        ).result_rows
        idle = idle + 1 if int(rows[0][0]) == 0 else 0
        sleep(1.0)
        if idle == 5:
            return True
    return False


# --- proxy --------------------------------------------------------------------------


@dataclass
class _Link:
    """One proxied connection: which side spoke last, so a request waits the round trip
    once, before its first byte, however many reads carry it."""

    last: str = ""


async def _pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    link: _Link,
    side: str,
    wait_s: float,
) -> None:
    try:
        while data := await reader.read(65536):
            if link.last != side:
                link.last = side
                if wait_s:
                    await asyncio.sleep(wait_s)
            writer.write(data)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def _serve_proxy(listen: int, target: str, rtt_ms: float, connect_ms: float) -> None:
    """The whole round trip is spent before the request goes on: an answer starts as late as
    with half of it each way, and a whole number of milliseconds stays whole. Stopping it
    closes the open connections, which a server's keep-alive pool would hold open."""
    host, port = target.rsplit(":", 1)
    clients: set[asyncio.StreamWriter] = set()

    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        clients.add(client_w)
        try:
            await asyncio.sleep(connect_ms / 1000)
            server_r, server_w = await asyncio.open_connection(host, int(port))
            link = _Link()
            await asyncio.gather(
                _pipe(client_r, server_w, link, "request", rtt_ms / 1000),
                _pipe(server_r, client_w, link, "answer", 0.0),
            )
        finally:
            clients.discard(client_w)
            client_w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", listen)
    try:
        await asyncio.Event().wait()
    finally:
        server.close()
        for client_w in list(clients):
            client_w.close()
        await server.wait_closed()


def proxy(args: argparse.Namespace) -> None:
    asyncio.run(_serve_proxy(args.listen, args.target, args.rtt_ms, args.connect_ms))


# --- measure ------------------------------------------------------------------------


@dataclass
class Timings:
    build: str = ""
    walls: list[float] = field(default_factory=list)
    stages: dict[str, list[float]] = field(default_factory=dict)
    statements: list[int] = field(default_factory=list)
    depths: list[int] = field(default_factory=list)
    request_ids: list[str] = field(default_factory=list)
    # The ClickHouse whose query log holds none of these requests' statements: `--env` names
    # a ClickHouse other than the one the servers read, or the op sent none there.
    unlogged: str = ""
    # The hits of each answer that lists `results`, and the answers that named a `degraded`
    # reason: a search that found nothing or cut a leg is faster for it.
    hits: list[int] = field(default_factory=list)
    degraded: int = 0
    # The traffic classes the server put the requests in (`X-Loom-Traffic-Class`): a token
    # claim or the namespace's registry row outranks the request's `traffic_class`.
    classes: set[str] = field(default_factory=set)


def payload(op: str, args: argparse.Namespace, query: str, rnd: random.Random) -> dict[str, Any]:
    base: dict[str, Any] = {
        "org": args.org,
        "namespace": args.namespace,
        "consumer": CONSUMER,
        "traffic_class": TRAFFIC_CLASS,
    }
    if op == "memory.search":
        search = {"agent": args.agent, "query": query, "top_k": args.top_k}
        base |= measurement_fields(op) | search | {"namespace_scope": "this"}
    elif op == "context.pack":
        base |= {"agent": args.agent, "query": query}
    elif op == "memory.get":
        base |= {"agent": args.agent, "memory_key": f"k/{rnd.randrange(args.keys)}"}
    else:
        base |= {"query": query}
    extra: dict[str, Any] = json.loads(args.extra or "{}")
    return base | extra


def stage_ms(answer: dict[str, Any]) -> dict[str, float]:
    """The stage clock an answer carries in `retrieval_work.stage_ms`."""
    stages = (answer.get("retrieval_work") or {}).get("stage_ms") or {}
    return {str(k): float(v) for k, v in stages.items() if isinstance(v, int | float)}


def statements(ch: Any, op: str, request_ids: list[str]) -> dict[str, list[tuple[float, float]]]:
    """Each request's statements as (start, end) seconds, from the harness's query log, both
    ends on the log's microsecond clocks: every statement that ended, failed ones included
    (a leg a search cuts ends with an exception)."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT splitByChar(' ', log_comment)[2] AS rid, "
        "toUnixTimestamp64Micro(query_start_time_microseconds) / 1e6 AS s, "
        "toUnixTimestamp64Micro(event_time_microseconds) / 1e6 AS e FROM system.query_log "
        "WHERE type != 'QueryStart' AND event_date >= yesterday() "
        "AND startsWith(log_comment, {prefix:String}) AND rid IN {ids:Array(String)}",
        parameters={"prefix": f"{op} ", "ids": request_ids},
    ).result_rows
    spans: dict[str, list[tuple[float, float]]] = {}
    for rid, start, end in rows:
        spans.setdefault(rid, []).append((float(start), float(end)))
    return spans


def _measure(args: argparse.Namespace) -> dict[str, Timings]:
    # Answers are kept by URL, so a URL named twice would count as one server.
    if len(set(args.base_url)) < len(args.base_url):
        raise SystemExit("name each --base-url once; an A/A run needs two servers of one build")
    # A query log that cannot be flushed or read fails before the first request, not after
    # the last.
    env: dict[str, str] = {}
    ch = None
    if args.env:
        env = harness_env(args.env)
        ch = ch_client(env)
        statements(ch, args.op, [])
    rnd = random.Random(args.seed)
    queries = [" ".join(rnd.sample(WORDS, 5)) for _ in range(args.n + args.warm)]
    out = {url: Timings() for url in args.base_url}
    with httpx.Client(timeout=120) as client:
        for url, t in out.items():
            t.build = str(client.get(f"{url}/v1/health").json().get("build_commit") or "")
        for i, query in enumerate(queries):
            body = payload(args.op, args, query, rnd)
            for url in rnd.sample(args.base_url, len(args.base_url)):
                t0 = time.perf_counter()
                # a refusal stops the run with the server's reason; nothing is resent
                response = _http.post(
                    client, f"{url}/v1/{args.op}", body, timeout_s=120, waits_429=0
                )
                wall = (time.perf_counter() - t0) * 1000
                if i < args.warm:
                    continue
                t = out[url]
                t.walls.append(wall)
                t.request_ids.append(response.headers.get("x-request-id", ""))
                t.classes.add(response.headers.get("x-loom-traffic-class", "").split(";")[0])
                answer = response.json()
                if isinstance(answer.get("results"), list):
                    t.hits.append(len(answer["results"]))
                t.degraded += bool(answer.get("degraded"))
                for stage, ms in stage_ms(answer).items():
                    t.stages.setdefault(stage, []).append(ms)
    if ch is not None:
        for t in out.values():
            spans = statements(ch, args.op, t.request_ids)
            if not spans:
                t.unlogged = "{host}:{port}".format(**ch_kwargs(env))
                continue
            t.statements = [len(spans.get(r, [])) for r in t.request_ids]
            t.depths = [serial_depth(spans.get(r, [])) for r in t.request_ids]
    return out


def _high(values: list[float]) -> float:
    """The quantile a row shows beside its median: the p99 once `values` bound its interval
    above (`bounded_samples`), else the maximum."""
    return 0.99 if len(values) >= bounded_samples(0.99) else 1.0


def report(op: str, results: dict[str, Timings]) -> str:
    """A markdown table per server: its build, wall, the wall's paired difference from the
    first server, statements, serial depth, hits and each stage. A row shows its p99, or its
    maximum when it holds too few values to bound the p99 (`_high`); a stage that only some
    answers report names how many."""
    lines: list[str] = []
    first = next(iter(results.values()))
    # Every table lists the stages by the first server's medians, then by name, so a stage
    # is on the same line in each; a stage the first server did not report comes last.
    rank = {name: -_pct(values, 0.5) for name, values in first.stages.items()}
    for url, t in results.items():
        rows = [("wall ms", t.walls)]
        paired: list[float] = []
        if t is not first:
            paired = [b - a for a, b in zip(first.walls, t.walls, strict=True)]
            rows += [("wall minus the first server's ms", paired)]
        if t.statements:
            rows += [("statements", [float(x) for x in t.statements])]
            rows += [("serial depth", [float(x) for x in t.depths])]
        if t.hits:
            rows += [("hits", [float(x) for x in t.hits])]
        ordered = sorted(
            t.stages.items(),
            key=lambda kv: (kv[0] not in rank, rank.get(kv[0], -_pct(kv[1], 0.5)), kv[0]),
        )
        for name, values in ordered:
            counted = "" if len(values) == len(t.walls) else f", {len(values)} requests"
            rows.append((f"stage {name} ms{counted}", values))
        highs = {_high(values) for _, values in rows}
        column = "p99 or max" if len(highs) > 1 else ("p99" if 0.99 in highs else "max")
        lines += [
            f"{op} at {url}, build {t.build or 'unknown'}, {len(t.walls)} requests",
            "",
            f"| | p50 | {column} |",
            "|---|---|---|",
        ]
        for name, values in rows:
            high = _high(values)
            if len(highs) > 1 and high == 1.0:
                name += ", max"
            lines.append(f"| {name} | {_pct(values, 0.5):.1f} | {_pct(values, high):.1f} |")
        if paired:
            low, _, top = quantile_ci(paired, 0.5)
            lines += ["", f"The paired median's 95% interval: {low:.1f} to {top:.1f} ms."]
        if t.degraded:
            lines += ["", f"{t.degraded} of {len(t.walls)} answers named a degraded reason."]
        if t.hits and not any(t.hits):
            lines += [
                "",
                "No answer held a hit: check `--org` and `--namespace`, and that the server "
                "reads the rows of the harness's ClickHouse.",
            ]
        if t.unlogged:
            lines += ["", f"No statement of these requests is in the query log of {t.unlogged}."]
        if t.classes - {TRAFFIC_CLASS}:
            named = ", ".join(sorted(c or "none named" for c in t.classes))
            lines += ["", f"The server put these requests in the traffic classes: {named}."]
        lines.append("")
    return "\n".join(lines)


def measure(args: argparse.Namespace) -> None:
    print(report(args.op, _measure(args)))


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    lo = sub.add_parser("load", help="memory namespaces of the sizes asked")
    lo.add_argument("--env", default=".env")
    lo.add_argument("--sizes", default="10000,80000,340000")
    lo.add_argument("--batch", type=int, default=20_000)
    lo.set_defaults(fn=load)
    px = sub.add_parser("proxy", help="a round trip in front of a ClickHouse")
    px.add_argument("--listen", type=int, required=True)
    px.add_argument("--target", required=True, help="host:port of the ClickHouse HTTP port")
    px.add_argument("--rtt-ms", type=float, default=2.0)
    px.add_argument("--connect-ms", type=float, default=26.0)
    px.set_defaults(fn=proxy)
    me = sub.add_parser("measure", help="paired requests to each server")
    me.add_argument("--base-url", action="append", required=True)
    me.add_argument("--op", default="memory.search")
    me.add_argument("--org", default=ORG)
    me.add_argument("--namespace", default="speed-80000")
    me.add_argument("--agent", default="agent0")
    me.add_argument("--top-k", type=int, default=10)
    me.add_argument("--keys", type=int, default=10_000, help="memory.get: keys k/0 .. k/N-1")
    me.add_argument("--extra", default="", help="JSON merged into every request")
    me.add_argument("--n", type=int, default=60)
    me.add_argument("--warm", type=int, default=5)
    me.add_argument("--seed", type=int, default=7)
    me.add_argument(
        "--env", default=".env", help="the harness ClickHouse, for statement counts ('' skips)"
    )
    me.set_defaults(fn=measure)
    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
