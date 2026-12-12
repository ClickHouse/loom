"""Web main-thread CPU a call per op, and throughput over 1, 2 and 4 web processes.

The release check of the web tier's CPU, run on each release's build. A web process's
main thread runs the event loop, so its CPU a call sets how many processes a deployment
needs and how long one call can hold the loop from the others. The harness starts this
checkout's web tier (`scripts/serve.sh`, background workers off) and, apart from it, one
process that runs the background workers, both against the stores the environment names
(`LOOM_*` variables and the env file, as `make server` reads them). It writes into fresh
namespaces `cpu-<run>-<n>` of `--org` and leaves the rows: point it only at stores of
your own. Run it with the fake embedder and LLM: free, and no provider's wait in a call.

- Per op, at one web process: `--calls` calls one at a time of `memory.get` of a seeded
  key, `memory.set` of a new key, `memory.set` revising a seeded key and
  `memory.search`. A call's main-thread CPU is the time the process's main thread ran
  from this call's send to the next one's (`/proc/<pid>/task/<pid>/schedstat`), less
  the thread's idle rate over that time. CPU a call is the web processes' utime+stime
  over the loop (`/proc/<pid>/stat`), less their idle rate, over the calls.
- Throughput at 1, 2 and 4 processes: the mix (get 0.4, set 0.2 with 0.6 of the sets
  on a new key, search 0.4) at `--rate` requests a second a process, open loop, for
  `--seconds`. 9 a second holds a process near a third busy at ~34 ms of CPU a
  request, so processes that do not slow each other keep up. Each request opens its
  own connection, which the kernel hands to a process waiting to accept. The exponent
  is the least-squares slope of ln(answers a second) over ln(processes); the report
  also holds the web processes' CPU a request at each count, which should stay flat.

Exit 1 when a main-thread CPU p99 passes its budget (search 50 ms, get 12 ms, a set 60
ms, new key or revision) or the exponent is below 0.95. Exit 2 when a server did not
start or a measured call was not answered 200 (a rate limit or an error makes the run
no verdict). The report (JSON on stdout, and in `--out`) holds every figure, the build
commit and the host's load: a host whose 1-minute load reaches its cores measures the
host, not the build.

    PYTHONPATH=$PWD .venv/bin/python bench/web_cpu_per_op.py --out /tmp/web_cpu.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx

from bench._http import apost
from scripts.ops.benchmark import percentile

ROOT = Path(__file__).resolve().parents[1]
BUDGETS_MS = {"get": 12.0, "set_new": 60.0, "set_rev": 60.0, "search": 50.0}
MIN_EXPONENT = 0.95
PROCESSES = (1, 2, 4)
MIX = {"get": 0.4, "set": 0.2, "search": 0.4}
NEW_KEY_SHARE = 0.6
WARM_CALLS = 20
SETTLE_S = 3.0
IDLE_S = 8.0
READY_TIMEOUT_S = 180.0
STOP_TIMEOUT_S = 30.0
WORDS = (
    "alpha amber anchor apple arch atlas audit autumn badge basil beacon berry birch "
    "bridge bronze cabin canal candle canyon carbon cedar chalk cherry cipher citrus "
    "cliff cloud cobalt comet copper coral cotton crane crystal delta desert dial dune "
    "eagle echo ember engine falcon fern field flint forest"
).split()

Request = tuple[str, dict[str, Any]]


# ---- /proc readers --------------------------------------------------------------------


def _stat_fields(pid: int, proc: Path) -> list[str]:
    """The fields of /proc/<pid>/stat after the command name, which may hold spaces."""
    return (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def proc_cpu_s(pids: list[int], proc: Path = Path("/proc")) -> float:
    """utime + stime of `pids` in seconds. A pid that has exited counts nothing."""
    ticks = 0
    for pid in pids:
        try:
            fields = _stat_fields(pid, proc)
        except FileNotFoundError:
            continue
        ticks += int(fields[11]) + int(fields[12])
    return ticks / os.sysconf("SC_CLK_TCK")


def thread_cpu_s(pid: int, proc: Path = Path("/proc")) -> float:
    """Seconds the main thread of `pid` has run on a CPU: schedstat's first field, in ns."""
    return int((proc / str(pid) / "task" / str(pid) / "schedstat").read_text().split()[0]) / 1e9


def busy_s(before: float, after: float, idle_rate: float, wall_s: float) -> float:
    """CPU seconds between two readings, less what the processes use idle over `wall_s`."""
    return after - before - idle_rate * wall_s


def descendants(pid: int, proc: Path = Path("/proc")) -> list[int]:
    """`pid` and every process under it."""
    children: dict[int, list[int]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            ppid = int(_stat_fields(int(entry.name), proc)[1])
        except (FileNotFoundError, ProcessLookupError):
            continue
        children.setdefault(ppid, []).append(int(entry.name))
    found, todo = [], [pid]
    while todo:
        p = todo.pop()
        found.append(p)
        todo.extend(children.get(p, []))
    return sorted(found)


# ---- the verdict ----------------------------------------------------------------------


def scaling_exponent(throughput: dict[int, float]) -> float:
    """Least-squares slope of ln(throughput) over ln(processes)."""
    xs = [math.log(p) for p in throughput]
    ys = [math.log(t) for t in throughput.values()]
    return statistics.linear_regression(xs, ys).slope


def failures(p99_ms: dict[str, float], exponent: float) -> list[str]:
    """The budgets a run passed, one line each; empty when it is inside all of them."""
    out = [
        f"{op}: main-thread CPU p99 {ms:.1f} ms is over its {BUDGETS_MS[op]:.0f} ms"
        for op, ms in p99_ms.items()
        if ms > BUDGETS_MS[op]
    ]
    if exponent < MIN_EXPONENT:
        out.append(f"throughput exponent {exponent:.3f} is below {MIN_EXPONENT}")
    return out


# ---- the requests ---------------------------------------------------------------------


class Calls:
    """The bodies of the four calls, over the run's namespaces and seeded keys."""

    def __init__(self, org: str, namespaces: list[str], seed_keys: int, rng: random.Random):
        self.org = org
        self.namespaces = namespaces
        self.keys = [f"fact/{i}" for i in range(seed_keys)]
        self.rng = rng

    def _scope(self) -> dict[str, Any]:
        ns = self.rng.choice(self.namespaces)
        return {"org": self.org, "namespace": ns, "agent": "cpu-bench", "user_id": "u1"}

    def _words(self, n: int) -> str:
        return " ".join(self.rng.choice(WORDS) for _ in range(n))

    def seed(self, namespace: str, start: int, end: int) -> Request:
        entries = [
            {"memory_key": f"fact/{i}", "memory_type": "semantic", "value": self._words(14)}
            for i in range(start, end)
        ]
        scope = {"org": self.org, "namespace": namespace, "agent": "cpu-bench", "user_id": "u1"}
        return "/v1/memory.bulk_set", {**scope, "entries": entries}

    def op(self, name: str) -> Request:
        scope = self._scope()
        if name == "get":
            return "/v1/memory.get", {**scope, "memory_key": self.rng.choice(self.keys)}
        if name in ("set_new", "set_rev"):
            key = (
                f"new/{uuid.uuid4().hex[:12]}" if name == "set_new" else self.rng.choice(self.keys)
            )
            body = {"memory_key": key, "memory_type": "semantic", "value": self._words(14)}
            return "/v1/memory.set", {**scope, **body}
        return "/v1/memory.search", {**scope, "query": self._words(6), "top_k": 10}

    def mixed(self) -> Request:
        name = self.rng.choices(list(MIX), list(MIX.values()))[0]
        if name == "set":
            name = "set_new" if self.rng.random() < NEW_KEY_SHARE else "set_rev"
        return self.op(name)


async def _send(client: httpx.AsyncClient, request: Request, codes: Counter[str]) -> None:
    """Count the answer by status, a refusal with its error code."""
    path, body = request
    try:
        r = await client.post(path, json=body)
    except httpx.HTTPError as e:
        codes[type(e).__name__] += 1
        return
    code = str(r.status_code)
    if r.status_code != 200:
        try:
            code += ":" + str((r.json().get("detail") or {}).get("code", ""))
        except (ValueError, AttributeError):
            pass
    codes[code] += 1


# ---- the servers ----------------------------------------------------------------------


class Server:
    """This checkout's web tier on a loopback port, started by `scripts/serve.sh`."""

    def __init__(self, port: int, processes: int, background_workers: str):
        self.port = port
        self.processes = processes
        self.background_workers = background_workers
        # Closed in stop(), which removes it.
        self.log = tempfile.NamedTemporaryFile(prefix=f"web-cpu-{port}-", suffix=".log")
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        env = {
            **os.environ,
            "PORT": str(self.port),
            "LOOM_LISTEN_HOST": "127.0.0.1",
            "LOOM_WEB_WORKERS": str(self.processes),
            "LOOM_BACKGROUND_WORKERS": self.background_workers,
            # serve.sh runs `python`: this interpreter, on this checkout.
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
            "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])),
        }
        self.proc = subprocess.Popen(
            ["sh", "scripts/serve.sh"],
            cwd=ROOT,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    async def ready(self) -> None:
        """Wait for /v1/health/ready and for every web process to be up."""
        assert self.proc is not None
        deadline = time.monotonic() + READY_TIMEOUT_S
        async with httpx.AsyncClient(base_url=self.url, timeout=5) as c:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"server on :{self.port} exited: {self._log_tail()}")
                try:
                    up = (await c.get("/v1/health/ready")).status_code == 200
                except httpx.HTTPError:
                    up = False
                # One process serves in the launched one; more run as its children.
                want = self.processes + 1 if self.processes > 1 else 1
                if up and len(self.pids()) >= want:
                    return
                await asyncio.sleep(1)
        raise RuntimeError(f"server on :{self.port} not ready: {self._log_tail()}")

    @property
    def main_pid(self) -> int:
        """The launched process: the one web process, or the parent of several."""
        assert self.proc is not None
        return self.proc.pid

    def pids(self) -> list[int]:
        return descendants(self.main_pid)

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()
        self.log.close()

    def _log_tail(self) -> str:
        return Path(self.log.name).read_text(errors="replace")[-4000:]


# ---- the run --------------------------------------------------------------------------


class Run:
    """One run: the servers at each process count, the calls and the report."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        run_id = uuid.uuid4().hex[:8]
        namespaces = [f"cpu-{run_id}-{i}" for i in range(args.namespaces)]
        self.calls = Calls(args.org, namespaces, args.seed_keys, random.Random(args.seed))
        self.headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}

    def client(self, url: str, keep_alive: bool = True) -> httpx.AsyncClient:
        # Without keep-alive each request opens its own connection, which the kernel
        # hands to a process waiting to accept, not to one a connection is pinned to.
        limits = httpx.Limits(
            max_connections=400, max_keepalive_connections=None if keep_alive else 0
        )
        return httpx.AsyncClient(base_url=url, headers=self.headers, timeout=60, limits=limits)

    async def seed(self, client: httpx.AsyncClient) -> None:
        for ns in self.calls.namespaces:
            for start in range(0, self.args.seed_keys, 50):
                path, body = self.calls.seed(ns, start, min(start + 50, self.args.seed_keys))
                await apost(client, path, body)

    async def warm(self, server: Server) -> None:
        """Calls on every process, so first-call work stays out of the measures."""
        codes: Counter[str] = Counter()
        async with self.client(server.url, keep_alive=False) as c:
            for name in BUDGETS_MS:
                for _ in range(WARM_CALLS):
                    reqs = [self.calls.op(name) for _ in range(server.processes)]
                    await asyncio.gather(*(_send(c, r, codes) for r in reqs))

    async def idle(self, pids: list[int], main_pid: int) -> tuple[float, float]:
        """CPU seconds a wall second of `pids` and of the main thread, with no calls."""
        await asyncio.sleep(SETTLE_S)
        cpu0, main0, t0 = proc_cpu_s(pids), thread_cpu_s(main_pid), time.perf_counter()
        await asyncio.sleep(IDLE_S)
        wall = time.perf_counter() - t0
        return (proc_cpu_s(pids) - cpu0) / wall, (thread_cpu_s(main_pid) - main0) / wall

    async def per_op(
        self,
        client: httpx.AsyncClient,
        name: str,
        pids: list[int],
        main_pid: int,
        idle: tuple[float, float],
    ) -> dict[str, Any]:
        """`--calls` calls of one op, one at a time, on the one web process."""
        codes: Counter[str] = Counter()
        latency_ms: list[float] = []
        marks = []
        cpu0, t0 = proc_cpu_s(pids), time.perf_counter()
        for _ in range(self.args.calls):
            marks.append((thread_cpu_s(main_pid), time.perf_counter()))
            await _send(client, self.calls.op(name), codes)
            latency_ms.append((time.perf_counter() - marks[-1][1]) * 1000)
        # The last call's work after its answer lands before the closing reading.
        await asyncio.sleep(1)
        marks.append((thread_cpu_s(main_pid), time.perf_counter()))
        used = busy_s(cpu0, proc_cpu_s(pids), idle[0], marks[-1][1] - t0)
        main_ms = [
            1000 * busy_s(c0, c1, idle[1], w1 - w0)
            for (c0, w0), (c1, w1) in zip(marks, marks[1:], strict=False)
        ]
        return {
            "calls": self.args.calls,
            "main_cpu_ms_p50": round(percentile(main_ms, 0.5), 2),
            "main_cpu_ms_p99": round(percentile(main_ms, 0.99), 2),
            "cpu_ms_per_call": round(1000 * used / self.args.calls, 2),
            "latency_ms_p50": round(percentile(latency_ms, 0.5), 1),
            "latency_ms_p99": round(percentile(latency_ms, 0.99), 1),
            "codes": dict(codes),
        }

    async def throughput(self, server: Server, idle: tuple[float, float]) -> dict[str, Any]:
        """The mix at `--rate` requests a second a process for `--seconds`, open loop:
        request i leaves at start + i / rate, whatever the earlier ones are doing, so
        processes that fall behind finish late and answer fewer a second."""
        codes: Counter[str] = Counter()
        pids = server.pids()
        rate = self.args.rate * server.processes
        async with self.client(server.url, keep_alive=False) as c:
            sent = []
            cpu0, t0 = proc_cpu_s(pids), time.perf_counter()
            for i in range(round(rate * self.args.seconds)):
                await asyncio.sleep(max(0.0, t0 + i / rate - time.perf_counter()))
                sent.append(asyncio.create_task(_send(c, self.calls.mixed(), codes)))
            await asyncio.gather(*sent)
            wall = time.perf_counter() - t0
        answered = codes["200"]
        used = busy_s(cpu0, proc_cpu_s(pids), idle[0], wall)
        return {
            "per_s": round(answered / wall, 2),
            "cpu_ms_per_request": round(1000 * used / max(1, answered), 2),
            "codes": dict(codes),
        }

    async def at(self, processes: int, report: dict[str, Any]) -> None:
        server = Server(self.args.port, processes, "off")
        try:
            _progress(f"starting {processes} web process(es)")
            server.start()
            await server.ready()
            if processes == 1:
                async with self.client(server.url) as c:
                    await self.seed(c)
            await self.warm(server)
            pids = server.pids()
            idle = await self.idle(pids, server.main_pid)
            report["idle_cores"][processes] = round(idle[0], 4)
            if processes == 1:
                async with self.client(server.url) as c:
                    for name in BUDGETS_MS:
                        _progress(f"{self.args.calls} calls of {name}")
                        report["per_op"][name] = await self.per_op(
                            c, name, pids, server.main_pid, idle
                        )
            _progress(f"the mix at {processes} web process(es)")
            report["throughput"][processes] = await self.throughput(server, idle)
        finally:
            server.stop()

    async def main(self) -> dict[str, Any]:
        report: dict[str, Any] = {
            "build_commit": _git_head(),
            "org": self.args.org,
            "namespaces": self.calls.namespaces,
            "budgets_ms": BUDGETS_MS,
            "min_exponent": MIN_EXPONENT,
            "cores": os.cpu_count(),
            "idle_cores": {},
            "per_op": {},
            "throughput": {},
        }
        workers = Server(self.args.port + 1, 1, "on")
        try:
            workers.start()
            await workers.ready()
            for processes in PROCESSES:
                await self.at(processes, report)
        finally:
            workers.stop()
        report["loadavg"] = Path("/proc/loadavg").read_text().split()[:3]
        return report


def unanswered(report: dict[str, Any]) -> list[str]:
    """The measured calls not answered 200, by op or process count."""
    measured = {**report["per_op"], **{f"mix at {p}": r for p, r in report["throughput"].items()}}
    return [
        f"{name}: {code} x{n}"
        for name, r in measured.items()
        for code, n in r["codes"].items()
        if code != "200"
    ]


def _progress(line: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {line}", file=sys.stderr, flush=True)


def _git_head() -> str:
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return out.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--port", type=int, default=7791, help="web tier's port; the workers' is the next"
    )
    p.add_argument("--org", default="cpu-bench")
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""), help="a writer on --org")
    p.add_argument("--namespaces", type=int, default=8, help="spread over these, under rate limits")
    p.add_argument("--seed-keys", type=int, default=50, help="keys written in each namespace")
    p.add_argument("--calls", type=int, default=300, help="calls of each op at one process")
    p.add_argument("--rate", type=float, default=9.0, help="the mix's requests a second a process")
    p.add_argument("--seconds", type=float, default=30.0, help="length of each throughput run")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--out", default="", help="also write the report here")
    args = p.parse_args(argv)
    try:
        report = asyncio.run(Run(args).main())
    except (RuntimeError, httpx.HTTPError) as e:
        print(f"no verdict: {e}", file=sys.stderr)
        return 2
    report["unanswered"] = unanswered(report)
    if not report["unanswered"]:
        throughput = {p: r["per_s"] for p, r in report["throughput"].items()}
        report["exponent"] = round(scaling_exponent(throughput), 3)
        p99 = {op: r["main_cpu_ms_p99"] for op, r in report["per_op"].items()}
        report["failures"] = failures(p99, report["exponent"])
    text = json.dumps(report, indent=1)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")
    if report["unanswered"]:
        print("no verdict: " + "; ".join(report["unanswered"]), file=sys.stderr)
        return 2
    for line in report["failures"]:
        print(f"FAIL {line}", file=sys.stderr)
    return 1 if report["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
