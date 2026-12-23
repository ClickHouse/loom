"""Read-op latency in Loom time, per stage, with each request's statements counted.

Offline and free: the fake embedder, a ClickHouse and servers of your own. Three steps:

`load` writes memory namespaces of the sizes asked into the harness's ClickHouse, keys,
versions and two vectors each, as `bench/scale_load.py` shapes them, under the org
`scale-speed`:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py load --sizes 10000,80000,340000

`proxy` puts a network round trip in front of that ClickHouse: each request and each
response waits `--rtt-ms / 2` before its first byte goes on, and a new connection waits
`--connect-ms` (a TLS handshake) before its first byte. Point a server's `LOOM_CH_PORT` at
`--listen`:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py proxy --listen 18472 \\
        --target 127.0.0.1:18471 --rtt-ms 1.7 --connect-ms 40

`measure` sends the same requests to each `--base-url` in turn, in a shuffled order per
request, and prints, per server: the client wall, each stage the answer reports
(`retrieval_work.stage_ms` or `stage_ms`) at p50 and p99, and the ClickHouse statements the
request sent (`system.query_log` of the ClickHouse `--env` names, joined by the
`x-request-id` its answer carries) with the longest chain of them that ran one after
another:

    PYTHONPATH=$PWD .venv/bin/python bench/search_speed.py measure --op memory.search \\
        --namespace speed-80000 --n 60 \\
        --base-url http://127.0.0.1:7872 --base-url http://127.0.0.1:7871

Run the servers with the fake embedder and the workers off, so the clocks measure Loom's own
time, and warm each with a few requests first (`--warm`).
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

from bench.scale_load import (
    EMBED_DIM,
    EMBED_MODEL,
    _insert_keys,
    _key_cte,
    _pct,
    ch_client,
    flush_logs,
    harness_env,
    own_stores,
)

ORG = "scale-speed"
WORDS = (
    "alpha amber anchor apple arch atlas audit autumn badge basil beacon berry birch bridge "
    "bronze cabin canal candle canyon carbon cedar chalk cherry cipher citrus cliff cloud "
    "cobalt comet copper coral cotton crane crystal delta desert dial dune eagle echo ember"
).split()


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


def _keys_sql(namespace: str, start: int, count: int) -> str:
    """`scale_load`'s keys of one namespace of the harness's org: 1 to 4 versions a key over
    12 months, one agent."""
    keys = _key_cte("single", 1, 1, 12, start, count, 1, 0, org_name=ORG)
    return f"SELECT * REPLACE ('{namespace}' AS namespace) FROM ({keys})"


def _embeddings_sql(keys: str) -> str:
    """The head vectors of `keys`, as `scale_load` writes them but with a key vector of its
    own for every row, as a memory written with a key carries."""
    vector = f"arrayMap(j -> toBFloat16(randNormal(0, 1)), range({EMBED_DIM}))"
    return f"""
        INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,
            memory_key, memory_type, scope, content_excerpt, embedding_model, embedding_dim,
            embedding, created_at, version, status, memory_key_embedding,
            memory_key_embedding_dim, last_reinforced_at, source_class, content_sha256)
        SELECT org, namespace, agent, user_id, session_id, memory_key, 'semantic', 'private',
            concat('"', text, '" (#', memory_key, ')'), '{EMBED_MODEL}', {EMBED_DIM},
            {vector}, created_at + nversions * 60,
            toUInt64(toUnixTimestamp(created_at)) * 1000000000 + nversions * 1000,
            'active', {vector}, {EMBED_DIM}, created_at + nversions * 60, 'asserted',
            lower(hex(SHA256(concat('"', text, '"'))))
        FROM ({keys})
        """


def load(args: argparse.Namespace) -> None:
    ch = ch_client(harness_env(args.env))
    own_stores(ch)
    for size in (int(s) for s in args.sizes.split(",")):
        namespace = f"speed-{size}"
        for start in range(0, size, args.batch):
            keys = _keys_sql(namespace, start, min(args.batch, size - start))
            _insert_keys(ch, keys, vectors=False)
            ch.command(_embeddings_sql(keys), settings={"max_insert_threads": 8})
        print(f"loaded {namespace}", flush=True)


# --- proxy --------------------------------------------------------------------------


@dataclass
class _Link:
    """One proxied connection: which side spoke last, so each request and each answer waits
    half a round trip once, before its first byte."""

    last: str = ""


async def _pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    link: _Link,
    side: str,
    half_rtt_s: float,
) -> None:
    try:
        while data := await reader.read(65536):
            if link.last != side:
                link.last = side
                await asyncio.sleep(half_rtt_s)
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


async def _serve_proxy(listen: int, target: str, rtt_ms: float, connect_ms: float) -> None:
    host, port = target.rsplit(":", 1)
    half_rtt_s = rtt_ms / 2000

    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        await asyncio.sleep(connect_ms / 1000)
        server_r, server_w = await asyncio.open_connection(host, int(port))
        link = _Link()
        await asyncio.gather(
            _pipe(client_r, server_w, link, "request", half_rtt_s),
            _pipe(server_r, client_w, link, "answer", half_rtt_s),
        )

    server = await asyncio.start_server(handle, "127.0.0.1", listen)
    async with server:
        await server.serve_forever()


def proxy(args: argparse.Namespace) -> None:
    asyncio.run(_serve_proxy(args.listen, args.target, args.rtt_ms, args.connect_ms))


# --- measure ------------------------------------------------------------------------


@dataclass
class Timings:
    walls: list[float] = field(default_factory=list)
    stages: dict[str, list[float]] = field(default_factory=dict)
    statements: list[int] = field(default_factory=list)
    depths: list[int] = field(default_factory=list)
    request_ids: list[str] = field(default_factory=list)


def _payload(op: str, args: argparse.Namespace, query: str, rnd: random.Random) -> dict[str, Any]:
    base: dict[str, Any] = {"org": args.org, "namespace": args.namespace}
    if op in ("memory.search", "context.pack"):
        base |= {"agent": args.agent, "query": query}
        if op == "memory.search":
            base["top_k"] = args.top_k
    elif op == "memory.get":
        base |= {"agent": args.agent, "memory_key": f"k/{rnd.randrange(args.keys)}"}
    else:
        base |= {"query": query}
    extra: dict[str, Any] = json.loads(args.extra or "{}")
    return base | extra


def _stage_ms(answer: dict[str, Any]) -> dict[str, float]:
    work = answer.get("retrieval_work") or {}
    stages = work.get("stage_ms") or answer.get("stage_ms") or {}
    return {str(k): float(v) for k, v in stages.items() if isinstance(v, int | float)}


def _statements(ch: Any, op: str, request_ids: list[str]) -> dict[str, list[Any]]:
    """Each request's statements as (start, end) seconds, from the harness's query log."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT splitByChar(' ', log_comment)[2] AS rid, "
        "toUnixTimestamp64Micro(query_start_time_microseconds) / 1e6 AS s, "
        "s + query_duration_ms / 1e3 AS e FROM system.query_log "
        "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND startsWith(log_comment, {prefix:String}) AND rid IN {ids:Array(String)}",
        parameters={"prefix": f"{op} ", "ids": request_ids},
    ).result_rows
    spans: dict[str, list[Any]] = {}
    for rid, start, end in rows:
        spans.setdefault(rid, []).append((float(start), float(end)))
    return spans


async def _measure(args: argparse.Namespace) -> dict[str, Timings]:
    rnd = random.Random(args.seed)
    queries = [" ".join(rnd.sample(WORDS, 5)) for _ in range(args.n + args.warm)]
    out = {url: Timings() for url in args.base_url}
    async with httpx.AsyncClient(timeout=120) as client:
        for i, query in enumerate(queries):
            payload = _payload(args.op, args, query, rnd)
            for url in rnd.sample(args.base_url, len(args.base_url)):
                t0 = time.perf_counter()
                answer = await client.post(f"{url}/v1/{args.op}", json=payload)
                wall = (time.perf_counter() - t0) * 1000
                answer.raise_for_status()
                if i < args.warm:
                    continue
                t = out[url]
                t.walls.append(wall)
                t.request_ids.append(answer.headers.get("x-request-id", ""))
                for stage, ms in _stage_ms(answer.json()).items():
                    t.stages.setdefault(stage, []).append(ms)
    if args.env:
        ch = ch_client(harness_env(args.env))
        for t in out.values():
            spans = _statements(ch, args.op, t.request_ids)
            t.statements = [len(spans.get(r, [])) for r in t.request_ids]
            t.depths = [serial_depth(spans.get(r, [])) for r in t.request_ids]
    return out


def report(op: str, results: dict[str, Timings]) -> str:
    """A markdown table per server: wall, statements, serial depth and each stage."""
    lines: list[str] = []
    for url, t in results.items():
        lines += [f"{op} at {url}, {len(t.walls)} requests", "", "| | p50 | p99 |", "|---|---|---|"]
        rows = [("wall ms", t.walls)]
        if t.statements:
            rows += [("statements", [float(x) for x in t.statements])]
            rows += [("serial depth", [float(x) for x in t.depths])]
        busiest = sorted(t.stages.items(), key=lambda kv: -_pct(kv[1], 0.5))
        rows += [(f"stage {name} ms", values) for name, values in busiest]
        for name, values in rows:
            lines.append(f"| {name} | {_pct(values, 0.5):.1f} | {_pct(values, 0.99):.1f} |")
        lines.append("")
    return "\n".join(lines)


def measure(args: argparse.Namespace) -> None:
    print(report(args.op, asyncio.run(_measure(args))))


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
    px.add_argument("--rtt-ms", type=float, default=1.7)
    px.add_argument("--connect-ms", type=float, default=40.0)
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
