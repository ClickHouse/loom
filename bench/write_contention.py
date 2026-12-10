"""Namespace write contention over several server processes, with one ClickHouse send slowed.

The mixed concurrent-write profile: eight closed-loop clients send `memory.get`,
`memory.set`, `memory.search`, `memory.bulk_set` (50 entries), `memory.delete`,
`memory.pin` and working-memory calls round-robin over several server processes, to five
orgs whose first namespace takes most of the writes. Mode `users` spreads the writes over
user ids; mode `dash` leaves every write's user id at '-', so the writes of an org share
the user scope a forget locks. Free: the fake embedder and LLM.

- `serve` runs one server process with probes that append JSON lines to `--probe`: how
  long each memory commit held its locks (from the refusal locks to the end of the
  transaction; `bulk_commit` for a `memory.bulk_set` commit), how long each
  search-document send held its heads (from the head lock to the end of the
  transaction), and how many passes each `memory.bulk_set` call made through its
  verdicts.
- `slow-send` makes every insert into `loom.memory_embeddings` sleep `--ms` in a
  materialized view of a database of its own (`contention_probe`); `--ms 0` removes it.
  A search-document send inserts there while it holds its heads `FOR UPDATE`.
- `load` seeds ~2,000 memories in `org00/main` and 20 in each other namespace.
- `run` drives the profile for `--seconds` and writes every answer's status and 503
  code to `--out`, with the host's 1-minute load and the statements ClickHouse refused
  for memory in the run's window: a run with any refused is no verdict.
- `report` reads a run, the probe files and the Postgres log of the run's window, which
  needs `log_lock_waits = on` and `deadlock_timeout = 200ms` (a wait is logged once it
  passes 200 ms), and prints the gate: every op under 1% 503s, no `ADMISSION_CONTENDED`,
  no lock wait over 200 ms on `memory_current` or `scope_generations`.

Under ClickHouse-only (`LOOM_STORAGE_AUTHORITY=clickhouse`) the same profile runs with no
Postgres: the slowed insert holds the search document's KeeperMap fence instead of its
heads, only the batch probe fires, and `report` without `--pg-log` judges the answers.

Point it only at servers and stores of your own: it writes to orgs `org00`..`org04`.

    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py serve --port 7961 \\
        --probe /tmp/probe_7961.jsonl
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py slow-send --ms 100
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py load --ports 7961 7962
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py run --ports 7961 7962 \\
        --mode users --seconds 90 --out /tmp/users.json
    PYTHONPATH=$PWD .venv/bin/python bench/write_contention.py report --run /tmp/users.json \\
        --probe /tmp/probe_*.jsonl --pg-log /tmp/pg.log
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import statistics
import sys
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx

WORDS = (
    "deploy proxy cert rotate cache region shard replica index merge part ledger lease queue "
    "token grant policy budget invoice metric alert runbook rollback canary schema migration "
    "vector embedding chunk document search recall agent session user tenant namespace org"
).split()
# Namespaces per org: org00 has six, org04 one.
ORGS = {"org00": 6, "org01": 3, "org02": 2, "org03": 1, "org04": 1}
MAIN_KEYS = [f"fact/{b:02d}/{i:03d}" for b in range(20) for i in range(100)]
OPS = {
    "memory.get": 40,
    "memory.set": 20,
    "memory.search": 15,
    "memory.bulk_set": 2,
    "memory.delete": 4,
    "memory.pin": 2,
    "working_memory.set": 3,
    "working_memory.get": 3,
}
GATED_RELATIONS = ("memory_current", "scope_generations")

# --- probes, inside a server process ---------------------------------------------------

_kind: ContextVar[str] = ContextVar("contention_kind", default="")
_held: ContextVar[dict[str, float] | None] = ContextVar("contention_held", default=None)
_passes: ContextVar[list[int] | None] = ContextVar("contention_passes", default=None)


def install_probes(path: str) -> None:
    """Wrap the commit, the send and the batch's verdict passes to time them."""
    from server.core import pg
    from server.memory.app import bulk_set
    from server.memory.store import pg_memory, refusals

    out = open(path, "a", buffering=1)  # open for the process's life

    def emit(**record: Any) -> None:
        out.write(json.dumps(record) + "\n")

    def mark(what: str) -> None:
        held = _held.get()
        if held is not None:
            held.setdefault(what, time.monotonic())

    transaction = pg.transaction

    @asynccontextmanager
    async def timed_transaction() -> AsyncIterator[Any]:
        held: dict[str, float] = {}
        token = _held.set(held)
        ok = False
        try:
            async with transaction() as conn:
                yield conn
            ok = True
        finally:
            _held.reset(token)
            kind = _kind.get()
            since = held.get("heads" if kind == "send" else "refusals")
            if kind and since is not None:
                emit(kind=kind, hold_ms=round((time.monotonic() - since) * 1000, 1), ok=ok)

    lock_postgres = refusals.lock_postgres

    async def marked_lock_postgres(*args: Any, **kwargs: Any) -> Any:
        mark("refusals")
        return await lock_postgres(*args, **kwargs)

    heads_on_connection = pg_memory.heads_on_connection

    async def marked_heads(*args: Any, **kwargs: Any) -> Any:
        found = await heads_on_connection(*args, **kwargs)
        if kwargs.get("lock"):
            mark("heads")
        return found

    commit_versions = pg_memory.commit_versions

    async def tagged_commit(*args: Any, **kwargs: Any) -> Any:
        token = _kind.set("bulk_commit" if _passes.get() is not None else "commit")
        try:
            return await commit_versions(*args, **kwargs)
        finally:
            _kind.reset(token)

    publication = refusals.publication

    @asynccontextmanager
    async def tagged_publication(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        token = _kind.set("send" if kwargs.get("embeddings") else "")
        try:
            async with publication(*args, **kwargs) as admitted:
                yield admitted
        finally:
            _kind.reset(token)

    bulk_once = bulk_set._bulk_set_once

    async def counted_once(*args: Any, **kwargs: Any) -> Any:
        passes = _passes.get()
        if passes is not None:
            passes[0] += 1
        return await bulk_once(*args, **kwargs)

    write_batch = bulk_set._write_batch

    async def counted_batch(*args: Any, **kwargs: Any) -> Any:
        passes = [0]
        token = _passes.set(passes)
        ok = False
        try:
            result = await write_batch(*args, **kwargs)
            ok = True
            return result
        finally:
            _passes.reset(token)
            emit(kind="bulk_call", passes=passes[0], ok=ok)

    pg.transaction = timed_transaction  # type: ignore[assignment]
    refusals.lock_postgres = marked_lock_postgres  # type: ignore[assignment]
    pg_memory.heads_on_connection = marked_heads  # type: ignore[assignment]
    pg_memory.commit_versions = tagged_commit  # type: ignore[assignment]
    refusals.publication = tagged_publication  # type: ignore[assignment]
    bulk_set._bulk_set_once = counted_once  # type: ignore[assignment]
    bulk_set._write_batch = counted_batch  # type: ignore[assignment]


def serve(args: argparse.Namespace) -> None:
    import uvicorn

    install_probes(args.probe)
    uvicorn.run("server.main:app", host="127.0.0.1", port=args.port, loop="asyncio")


# --- the slowed send --------------------------------------------------------------------


async def _slow_send(args: argparse.Namespace) -> None:
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        await ch.execute("DROP TABLE IF EXISTS contention_probe.slow_send")
        if args.ms <= 0:
            await ch.execute("DROP DATABASE IF EXISTS contention_probe")
            return
        await ch.execute("CREATE DATABASE IF NOT EXISTS contention_probe")
        await ch.execute("CREATE TABLE IF NOT EXISTS contention_probe.sink (s UInt8) ENGINE = Null")
        # sleep() runs once for each inserted block, so each send waits about --ms.
        await ch.execute(
            "CREATE MATERIALIZED VIEW contention_probe.slow_send TO contention_probe.sink AS "
            f"SELECT sleep({args.ms / 1000:.3f}) AS s FROM loom.memory_embeddings"
        )
    finally:
        await ch.disconnect()


async def _memory_refusals(started: float, ended: float) -> int | None:
    """Statements ClickHouse refused for memory in the window: a run with any ran on a
    saturated ClickHouse and is no verdict. None when the count could not be read."""
    from server.core.ch import get_client

    ch = get_client()
    try:
        await ch.connect()
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        row = await ch.query_one(
            "SELECT count() AS n FROM system.query_log WHERE exception_code = 241"
            " AND event_time BETWEEN toDateTime({a:Float64}) AND toDateTime({b:Float64}) + 1",
            {"a": started, "b": ended},
        )
    except Exception as e:  # noqa: BLE001 — a failed count must not lose the run
        print(f"memory refusals not counted: {e}", file=sys.stderr)
        return None
    finally:
        await ch.disconnect()
    return int(row["n"]) if row else 0


# --- the clients --------------------------------------------------------------------------


class Clients:
    def __init__(self, ports: list[int]) -> None:
        self.http = httpx.AsyncClient(timeout=300)
        self.ports = ports
        self.sent = 0
        self.latency: dict[str, list[float]] = {}
        self.status: dict[str, Counter[str]] = {}
        self.codes: dict[str, Counter[str]] = {}
        self.messages: dict[str, dict[str, set[str]]] = {}

    async def call(self, op: str, body: dict[str, Any], port: int | None = None) -> Any:
        port = port or self.ports[self.sent % len(self.ports)]
        self.sent += 1
        started = time.perf_counter()
        r = await self.http.post(f"http://127.0.0.1:{port}/v1/{op}", json=body)
        self.latency.setdefault(op, []).append((time.perf_counter() - started) * 1000)
        self.status.setdefault(op, Counter())[str(r.status_code)] += 1
        try:
            out = r.json()
        except ValueError:
            out = {}
        if r.status_code >= 500:
            detail = out.get("detail") if isinstance(out, dict) else None
            code = detail.get("code", "?") if isinstance(detail, dict) else str(detail)[:60]
            self.codes.setdefault(op, Counter())[code] += 1
            if isinstance(detail, dict):
                said = self.messages.setdefault(op, {}).setdefault(code, set())
                if len(said) < 3:
                    said.add(str(detail.get("message", ""))[:200])
        return out

    def summary(self) -> dict[str, Any]:
        out = {}
        for op, xs in sorted(self.latency.items()):
            xs = sorted(xs)
            out[op] = {
                "calls": len(xs),
                "p50_ms": round(xs[len(xs) // 2], 1),
                "p99_ms": round(xs[min(len(xs) - 1, int(len(xs) * 0.99))], 1),
                "status": dict(self.status[op]),
                "codes_5xx": dict(self.codes.get(op, {})),
                "messages_5xx": {
                    code: sorted(said) for code, said in self.messages.get(op, {}).items()
                },
            }
        return out


def _sentence(rng: random.Random, n: int = 14) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(n)).capitalize() + "."


def _ident(org: str, ns: str, user: str = "-") -> dict[str, Any]:
    body: dict[str, Any] = {"org": org, "namespace": ns, "agent": "fit"}
    if user != "-":
        body["user_id"] = user
    return body


def _namespaces(org: str) -> list[str]:
    return ["main"] + [f"team{j:02d}" for j in range(ORGS[org] - 1)]


async def _load(args: argparse.Namespace) -> None:
    rng = random.Random(7)
    clients = Clients(args.ports)
    gate = asyncio.Semaphore(4)

    async def bulk(org: str, ns: str, keys: list[str], user: str) -> None:
        entries = [{"memory_key": k, "value": _sentence(rng, rng.randint(8, 30))} for k in keys]
        async with gate:
            for _ in range(10):
                out = await clients.call(
                    "memory.bulk_set", {**_ident(org, ns, user), "entries": entries}
                )
                if "detail" not in out:
                    return
                await asyncio.sleep(1)
        raise SystemExit(f"load of {org}/{ns} kept failing: {out}")

    jobs = [
        bulk("org00", "main", MAIN_KEYS[b * 100 : (b + 1) * 100], f"u{b % 5}") for b in range(20)
    ]
    for org in ORGS:
        for ns in _namespaces(org):
            if (org, ns) != ("org00", "main"):
                jobs.append(bulk(org, ns, [f"k/{i:04d}" for i in range(20)], "u0"))
    await asyncio.gather(*jobs)
    print(json.dumps(clients.summary(), indent=1))


async def _run(args: argparse.Namespace) -> None:
    # A seed of its own each run: a repeated value would leave its key unchanged.
    seed = args.seed if args.seed is not None else time.time_ns() % 10**9
    rng = random.Random(seed)
    dash = args.mode == "dash"
    orgs = list(ORGS)
    org_weights = [1 / (i + 1) for i in range(len(orgs))]
    clients = Clients(args.ports)
    counter = iter(range(10**9))
    started = time.time()
    stop = started + args.seconds

    def user(u: str) -> str:
        return "-" if dash else u

    def stored_key(org: str, ns: str) -> str:
        if (org, ns) == ("org00", "main"):
            return rng.choice(MAIN_KEYS)
        return f"k/{rng.randint(0, 19):04d}"

    async def client() -> None:
        while time.time() < stop:
            op = rng.choices(list(OPS), list(OPS.values()))[0]
            org = rng.choices(orgs, org_weights)[0]
            main = org == "org00" and rng.random() < 0.7
            ns = "main" if main else rng.choice(_namespaces(org))
            i = next(counter)
            body: dict[str, Any]
            if op == "memory.get":
                body = {**_ident(org, ns, user("u0")), "memory_key": stored_key(org, ns)}
            elif op == "memory.set":
                key = f"mixed/{seed}/{i}" if rng.random() < 0.5 else stored_key(org, ns)
                body = {**_ident(org, ns, user("u3")), "memory_key": key, "value": _sentence(rng)}
            elif op == "memory.search":
                body = {**_ident(org, ns), "query": " ".join(rng.sample(WORDS, 4))}
            elif op == "memory.bulk_set":
                entries = [
                    {"memory_key": f"mixedbulk/{seed}/{i}/{j}", "value": _sentence(rng)}
                    for j in range(50)
                ]
                body = {**_ident(org, ns, user("u3")), "entries": entries}
            elif op == "memory.delete":
                key = f"mixed/{seed}/{max(0, i - rng.randint(1, 200))}"
                body = {**_ident(org, ns, user("u3")), "memory_key": key}
            elif op == "memory.pin":
                body = {
                    **_ident(org, ns),
                    "memory_key": f"mixedpin/{seed}/{i}",
                    "value": _sentence(rng),
                }
            else:
                body = {**_ident(org, ns), "session_id": f"s{i % 7}", "block_key": "scratch"}
                if op == "working_memory.set":
                    body["content"] = _sentence(rng, 30)
            await clients.call(op, body)

    loads: list[float] = []

    async def sample_load() -> None:
        # The host's 1-minute load: a run on a saturated host is no verdict.
        while time.time() < stop:
            loads.append(os.getloadavg()[0])
            await asyncio.sleep(5)

    await asyncio.gather(sample_load(), *(client() for _ in range(args.clients)))
    ended = time.time()
    calls = sum(len(v) for v in clients.latency.values())
    out = {
        "mode": args.mode,
        "seed": seed,
        "processes": len(args.ports),
        "clients": args.clients,
        "window": [started, ended],
        "requests": calls,
        "rps": round(calls / (ended - started), 1),
        "host_load_1m_max": round(max(loads), 1),
        "clickhouse_memory_refusals": await _memory_refusals(started, ended),
        "ops": clients.summary(),
    }
    Path(args.out).write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


# --- the report ---------------------------------------------------------------------------

_WAITING = re.compile(r"\[(\d+)\].*process \d+ still waiting for (.+?) after ([\d.]+) ms")
_ACQUIRED = re.compile(r"\[(\d+)\].*process \d+ acquired (.+?) after ([\d.]+) ms")
_RELATION = re.compile(r'(?:relation|index) "([\w.]+)"')


def lock_waits(lines: list[str]) -> list[dict[str, Any]]:
    """Each lock wait the Postgres log reports past `deadlock_timeout`: its lock, the
    relation its CONTEXT line names (none for an advisory lock) and how long it waited,
    from the `acquired` line when the wait ended in one."""
    waits: list[dict[str, Any]] = []
    open_by_pid: dict[str, dict[str, Any]] = {}
    last: dict[str, Any] | None = None
    for line in lines:
        if m := _WAITING.search(line):
            last = {"lock": m[2], "relation": None, "ms": float(m[3])}
            waits.append(last)
            open_by_pid[m[1]] = last
        elif m := _ACQUIRED.search(line):
            wait = open_by_pid.pop(m[1], None)
            if wait is not None:
                wait["ms"] = float(m[3])
            last = None
        elif last is not None and "CONTEXT:" in line and (m := _RELATION.search(line)):
            last["relation"] = m[1].removeprefix("loom.").removesuffix("_pkey")
    return waits


def _spread(xs: list[float]) -> dict[str, Any]:
    if not xs:
        return {"n": 0}
    xs = sorted(xs)
    return {
        "n": len(xs),
        "p50": round(statistics.median(xs), 1),
        "p99": round(xs[min(len(xs) - 1, int(len(xs) * 0.99))], 1),
        "max": round(xs[-1], 1),
    }


def report(args: argparse.Namespace) -> None:
    run = json.loads(Path(args.run).read_text())
    probes = [json.loads(line) for p in args.probe for line in Path(p).read_text().splitlines()]
    # ClickHouse-only has no Postgres log: its gate is the answers alone.
    waits = lock_waits(Path(args.pg_log).read_text().splitlines()) if args.pg_log else []
    ops = run["ops"]
    shares = {op: round(100 * o["status"].get("503", 0) / o["calls"], 2) for op, o in ops.items()}
    contended = sum(o["codes_5xx"].get("ADMISSION_CONTENDED", 0) for o in ops.values())
    gated = [w for w in waits if w["relation"] in GATED_RELATIONS]
    calls = [p for p in probes if p["kind"] == "bulk_call"]
    out = {
        "mode": run["mode"],
        "processes": run["processes"],
        "requests": run["requests"],
        "rps": run["rps"],
        "host_load_1m_max": run.get("host_load_1m_max"),
        "clickhouse_memory_refusals": run.get("clickhouse_memory_refusals"),
        "share_503_pct": shares,
        "codes_5xx": {op: o["codes_5xx"] for op, o in ops.items() if o["codes_5xx"]},
        "admission_contended": contended,
        "lock_waits_over_200ms": dict(Counter(str(w["relation"] or w["lock"]) for w in waits)),
        "gated_lock_wait_ms": _spread([w["ms"] for w in gated]),
        "commit_hold_ms": _spread([p["hold_ms"] for p in probes if p["kind"] == "commit"]),
        "bulk_commit_hold_ms": _spread(
            [p["hold_ms"] for p in probes if p["kind"] == "bulk_commit"]
        ),
        "send_head_lock_hold_ms": _spread([p["hold_ms"] for p in probes if p["kind"] == "send"]),
        "commits_rolled_back": {
            kind: sum(1 for p in probes if p["kind"] == kind and not p["ok"])
            for kind in ("commit", "bulk_commit")
        },
        "bulk_returns_to_verdicts": dict(
            sorted(Counter(str(max(0, p["passes"] - 1)) for p in calls).items())
        ),
        "gate": {
            "under_1pct_503": all(s < 1 for s in shares.values()),
            "no_admission_contended": contended == 0,
        },
    }
    if args.pg_log:
        out["gate"]["no_gated_lock_wait"] = not gated
    out["gate"]["passed"] = all(out["gate"].values())
    print(json.dumps(out, indent=1))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--probe", required=True)
    p = sub.add_parser("slow-send")
    p.add_argument("--ms", type=int, required=True)
    for name in ("load", "run"):
        p = sub.add_parser(name)
        p.add_argument("--ports", type=int, nargs="+", required=True)
    p.add_argument("--mode", choices=["users", "dash"], required=True)
    p.add_argument("--seconds", type=float, default=90)
    p.add_argument("--clients", type=int, default=8)
    p.add_argument("--seed", type=int)
    p.add_argument("--out", required=True)
    p = sub.add_parser("report")
    p.add_argument("--run", required=True)
    p.add_argument("--probe", nargs="+", required=True)
    p.add_argument("--pg-log", help="the Postgres log of the run's window (Postgres mode)")
    args = parser.parse_args()
    if args.cmd == "serve":
        serve(args)
    elif args.cmd == "slow-send":
        asyncio.run(_slow_send(args))
    elif args.cmd == "load":
        asyncio.run(_load(args))
    elif args.cmd == "run":
        asyncio.run(_run(args))
    else:
        report(args)


if __name__ == "__main__":
    main()
