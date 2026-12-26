"""Erasure at scale: a person's speaker erasure, a source's removal with its documents, a
source's retention and the org-wide preview, measured on synthetic meetings in a private
ClickHouse.

Offline and free: before it imports any server module this process sets the fake embedder
(`fake-ngram-1024` at 1024 dimensions) and the fake LLM, reads the server's settings from
the `--env` file the probe reads, and refuses a server whose `/v1/health` names other
providers, so neither side calls a provider and both write the same vectors. Meetings are
written through the sync's own write path (`discussion_writes.write_item`, as a recording
source's pass writes a Zoom transcript), several processes at once, and decisions through
the extractor's (`decision.record`, then its edge with one quote). Rows land under orgs
named `scale-erasure-…`, and the harness refuses a ClickHouse whose documents or memory
rows name any other org: point it only at stores of its own.

The corpus: a meeting has 100 turns, the four people in turn, so a person says 25 of them,
each about 90 characters. Meeting i of an org of K namespaces is in namespace i mod K, at
position i div K within it; its rotation is that position plus the namespace's number. A
meeting whose rotation is a multiple of 10 is the held `board` source's, the rest the
`standup` source's, so one in ten is held in the org and in every namespace of ten or more
meetings. Meetings spread over two years back from now.

Legs, each a separate command with its own org:

- `speaker --turns T --namespaces K`: T / 100 meetings over K namespaces, a decision
  quoting the person's first turn in each meeting whose rotation is a multiple of
  `--quoted-every`, and a legal hold on each namespace's `board` source. Then rounds until
  no namespace is left unchecked: `erasure.speaker_preview` of the person's email over
  the namespaces no earlier preview checked, and the `erasure.request` built from its
  answer, followed to its end; a run handed to the recovery worker is resumed by its
  pass, run here as a workers pod runs it.
- `org-preview --namespaces N`: N namespaces of one meeting map each, written in one
  statement, and a preview of `["*"]`, with `erasure_preview_org_max_namespaces` raised
  past N when N is past its default.
- `purge --documents N`: one recording source of N meetings, each with a decision mined
  from it, removed with its documents (`knowledge.source.remove`, `delete_documents`),
  then the sync passes that remove the rest, the decision cascade's passes and the
  document purge's passes, each run here as its worker runs it, until nothing is left.
- `retention --documents N`: one recording source of N meetings, a retention of 365 days
  previewed, confirmed and made due, then the governance passes that remove the meetings
  past it and the document purge's passes.

The seed writes the meetings in chunks of `--seed-chunk`, and `--restart` names the
command that restarts ClickHouse: it runs before each chunk and after the last, so each
chunk and the measured phases start from a ClickHouse that holds no memory of the writes
before them. A seed that fails leaves its org, and the run's record says where it stopped:
`--org` with `--first` continues it from that meeting.

Every phase records its wall time, what ClickHouse's statements read (`system.query_log`,
without the harness's own probes, and with the server's timer loops counted apart), the
mutations created (`system.mutations`), when those of the decision tables finished, and
their part work (`system.part_log`, once they finished), the peak of ClickHouse's tracked
memory and of the server's and this process's resident memory, and the mean and peak of
the host's one-minute load average, sampled every second.

    PYTHONPATH=$PWD:$PWD/sdk/python .venv/bin/python -m bench.erasure_scale speaker \\
        --turns 100000 --namespaces 10 --server-pid <pid> --restart '<command>' \\
        --out bench/results/erasure_scale.json

The server is one process from this checkout with auth on, background workers off, the
fake embedder at 1024 dimensions, the fake LLM and `LOOM_BUILD_COMMIT` naming the
checkout's commit, which each record keeps; the harness signs its tokens with the `--env`
file's key.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import random
import resource
import shlex
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import httpx

from bench.scale_load import ch_client, flush_logs, harness_env

ORG_PREFIX = "scale-erasure-"
# The providers both sides run: set in this process before any server module reads its
# settings, and required of the server under test.
FREE_PROVIDERS = {
    "LOOM_EMBEDDING_MODEL": "fake-ngram-1024",
    "LOOM_EMBEDDING_DIM": "1024",
    "LOOM_LLM_PROVIDER": "fake",
}
EMAIL = "ana.ruiz@acme.test"
# (name, email, the meeting store's user id); the first is the person erased.
PEOPLE = (
    ("Ana Ruiz", EMAIL, "zoom-ana"),
    ("Ben Ortiz", "ben.ortiz@acme.test", "zoom-ben"),
    ("Cleo Park", "cleo.park@acme.test", "zoom-cleo"),
    ("Dev Rao", "dev.rao@acme.test", "zoom-dev"),
)
TURNS = 100  # a meeting's turns: the person says turns 1, 5, 9, …
HELD_EVERY = 10  # a meeting whose rotation is a multiple of this is the held `board` source's
QUOTED_EVERY = 5  # the speaker leg's: one whose rotation is a multiple of this has a decision
SPAN_DAYS = 730  # meetings spread over two years back from now
STANDUP, BOARD = "standup", "board"
RETENTION_DAYS = 365
PROBE_TAG = "bench.erasure_scale"  # the harness's own statements, left out of every count
# The tags of the server's timer loops, which an idle server issues too: counted apart from
# a phase's own statements.
TIMER_TAGS = (
    "analysis.probe",
    "auth.keyring_refresh",
    "boot.provider_configuration_refresh",
    "ch.schema_guard",
    "code.repos_refresh",
    "grant_cache.poll",
    "instances.heartbeat",
    "live.egress_hosts_refresh",
    "otel.probe.state",
    "provider.participant_heartbeat",
    "refresh",
    "revocation.refresh",
    "runtime_overrides.refresh",
    "tracker.sources_refresh",
    "vector_codes_state.reprobe",
)
# A seeding write's tries past a retry-shortly refusal, and the longest wait between two:
# together, about 4 minutes, they outlast the 60 s claim on a meeting's address a failed
# try can leave (`source_claims.SOURCE_CLAIM_S`) and a server heartbeat that failed under
# the seed's load, which closes the vector copy's write gate until the next one lands.
SEED_TRIES = 12
SEED_BACKOFF_MAX_S = 30
SAMPLE_S = 1.0
RECOVERY_SCAN = 1000  # sagas a recovery scan reads to find this run's
STATUS_POLL_S = 2.0
SAGA_MAX_S = 6 * 3600  # a saga still running then is recorded as it stands
PASSES_MAX = 400  # worker passes a phase runs at most
MUTATIONS_MAX_S = 3600  # the wait for a phase's mutations to finish
BURST_GAP_S = 60  # decision-table mutations created this far apart belong to two bursts
RESTART_WAIT_S = 300  # the wait for ClickHouse and the server to answer after a restart
SETUP_TRIES = 10  # a call that sets a run up, sent again while the server says to retry
SETUP_WAIT_S = 5.0  # the wait before it when the refusal names none
NO_ERASURE = str(uuid.UUID(int=0))  # an erasure id no store holds
TOKEN_TTL_S = 24 * 3600
HTTP_TIMEOUT_S = 600.0


# ---- measuring a phase ----


def _rss_kib(pid: int) -> int:
    """A process's resident memory now, from /proc; 0 when it is gone."""
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return 0


class Sampler(threading.Thread):
    """Every SAMPLE_S, ClickHouse's tracked memory, the resident memory of this process
    and of the server (`server_pid`, 0 for none), and the host's one-minute load average;
    `peaks` holds the largest of each memory and the samples ClickHouse did not answer, so
    a peak with gaps says so, and `host_load()` the load's mean and peak: on a shared host
    the other work's load is part of every time."""

    def __init__(self, env: dict[str, str], server_pid: int) -> None:
        super().__init__(daemon=True)
        self.ch = ch_client(env)
        self.server_pid = server_pid
        self.peaks = {
            "clickhouse_mib": 0.0,
            "server_mib": 0.0,
            "harness_mib": 0.0,
            "missed_samples": 0,
        }
        self.loads: list[float] = []
        self.done = threading.Event()

    def host_load(self) -> dict[str, float]:
        return {
            "mean": round(sum(self.loads) / len(self.loads), 1),
            "max": round(max(self.loads), 1),
        }

    def run(self) -> None:
        while not self.done.wait(SAMPLE_S):
            self.sample()

    def sample(self) -> None:
        from clickhouse_connect.driver.exceptions import ClickHouseError

        self.loads.append(os.getloadavg()[0])
        now = {
            "server_mib": _rss_kib(self.server_pid) / 1024 if self.server_pid else 0.0,
            "harness_mib": _rss_kib(os.getpid()) / 1024,
        }
        try:
            tracked = self.ch.query(
                "SELECT value FROM system.metrics WHERE metric = 'MemoryTracking'",
                settings={"log_comment": PROBE_TAG},
            ).result_rows[0][0]
            now["clickhouse_mib"] = int(tracked) / 2**20
        except ClickHouseError:  # refused when short of memory: the peak has a gap
            self.peaks["missed_samples"] += 1
        for k, v in now.items():
            self.peaks[k] = max(self.peaks[k], round(v, 1))


@dataclass
class Phase:
    """One measured phase: its wall time and what the stores did in it."""

    name: str
    started: float = field(default_factory=time.time)
    seconds: float = 0.0
    out: dict[str, Any] = field(default_factory=dict)


def _query(ch: Any, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = ch.query(
        sql, parameters=params, settings={"log_comment": PROBE_TAG}
    ).result_rows
    return rows


def statements(ch: Any, a: float, b: float) -> dict[str, Any]:
    """What the window's statements read and held, those of the server's timer loops
    (`TIMER_TAGS`) counted apart, and the others by their tag's first word."""
    tag = "splitByChar(' ', log_comment)[1]"
    where = (
        "type != 'QueryStart' AND log_comment != {probe:String} "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})"
    )
    span = {"probe": PROBE_TAG, "a": int(a * 1e6), "b": int(b * 1e6), "timers": list(TIMER_TAGS)}
    by_kind = {
        bool(timer): row
        for timer, *row in _query(
            ch,
            f"SELECT {tag} IN {{timers:Array(String)}} AS timer, count(), sum(read_rows), "
            "sum(read_bytes), sum(written_rows), max(memory_usage), "
            "countIf(type != 'QueryFinish'), sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) "
            f"FROM system.query_log WHERE {where} GROUP BY timer",
            **span,
        )
    }
    own = by_kind.get(False, (0,) * 7)
    timers = by_kind.get(True, (0,) * 7)
    tags = _query(
        ch,
        f"SELECT {tag} AS t, count(), sum(read_bytes) FROM system.query_log WHERE {where} "
        "AND t NOT IN {timers:Array(String)} GROUP BY t ORDER BY sum(read_bytes) DESC LIMIT 6",
        **span,
    )
    return {
        "statements": int(own[0]),
        "read_rows": int(own[1] or 0),
        "read_mib": round(int(own[2] or 0) / 2**20, 1),
        "written_rows": int(own[3] or 0),
        "max_statement_mib": round(int(own[4] or 0) / 2**20, 1),
        "failed_statements": int(own[5]),
        "cpu_s": round(int(own[6] or 0) / 1e6, 1),
        "top_tags": [
            {"tag": t or "-", "statements": n, "read_mib": round(r / 2**20, 1)} for t, n, r in tags
        ],
        "timer_loops": {
            "statements": int(timers[0]),
            "read_mib": round(int(timers[2] or 0) / 2**20, 1),
        },
    }


def bursts(rows: Sequence[tuple[int, int, int]], start: float) -> list[dict[str, Any]]:
    """Mutations as (created, finished, done) epoch seconds, oldest first, grouped into
    bursts whose creations are at most BURST_GAP_S apart: each burst's start from `start`,
    its mutations, and the seconds from its first creation to its last finish (None while
    one runs)."""
    groups: list[list[tuple[int, int, int]]] = []
    for row in rows:
        if not groups or row[0] - groups[-1][-1][0] > BURST_GAP_S:
            groups.append([])
        groups[-1].append(row)
    return [
        {
            "at_s": round(g[0][0] - start),
            "mutations": len(g),
            "finished_s": max(f for _, f, _ in g) - g[0][0] if all(d for _, _, d in g) else None,
        }
        for g in groups
    ]


def _unfinished(ch: Any, since: float) -> int:
    return int(
        _query(
            ch,
            "SELECT count() FROM system.mutations WHERE database = 'loom' AND NOT is_done "
            "AND create_time >= toDateTime({a:UInt32})",
            a=int(since),
        )[0][0]
    )


def mutations(ch: Any, a: float, b: float) -> dict[str, Any]:
    """The mutations the window created, by table, the wait until they finished, the
    decision tables' bursts (`bursts`: a speaker erasure's decision purge waits on its own
    for `PURGE_SETTLE_S`), and the part work they did (MutatePart events from the window's
    start to their end)."""
    from server.memory.store.decision_purge import MUTATION_TABLES

    window = {"a": int(a), "b": int(b) + 1}
    by_table = _query(
        ch,
        "SELECT table, count() FROM system.mutations WHERE database = 'loom' "
        "AND create_time BETWEEN toDateTime({a:UInt32}) AND toDateTime({b:UInt32}) "
        "GROUP BY table ORDER BY count() DESC",
        **window,
    )
    waited = time.monotonic()
    while _unfinished(ch, a) and time.monotonic() - waited < MUTATIONS_MAX_S:
        time.sleep(2)
    left = _unfinished(ch, a)
    drained = time.time()
    decision_runs = _query(
        ch,
        "SELECT toUnixTimestamp(create_time), toUnixTimestamp(finish_time), is_done "
        "FROM system.mutations WHERE database = 'loom' AND table IN {t:Array(String)} "
        "AND create_time BETWEEN toDateTime({a:UInt32}) AND toDateTime({b:UInt32}) "
        "ORDER BY create_time",
        t=list(MUTATION_TABLES),
        **window,
    )
    flush_logs(ch, log="PART_LOG")
    parts = _query(
        ch,
        "SELECT count(), sum(duration_ms), max(peak_memory_usage), sum(read_bytes) "
        "FROM system.part_log WHERE database = 'loom' AND event_type = 'MutatePart' "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        a=int(a * 1e6),
        b=int(drained * 1e6),
    )[0]
    return {
        "created": sum(n for _, n in by_table),
        "by_table": {t: n for t, n in by_table},
        "finished_after_s": round(drained - b, 1),
        "unfinished": left,
        "decision_bursts": bursts(decision_runs, a),
        "parts_mutated": int(parts[0]),
        "part_work_s": round(int(parts[1] or 0) / 1000, 1),
        "max_part_mib": round(int(parts[2] or 0) / 2**20, 1),
        "part_read_mib": round(int(parts[3] or 0) / 2**20, 1),
    }


class Probe:
    """Measures phases: `with probe.phase(name) as p:` records `p` in `phases`."""

    def __init__(self, env: dict[str, str], server_pid: int) -> None:
        self.env = env
        self.ch = ch_client(env)
        self.server_pid = server_pid
        self.phases: dict[str, dict[str, Any]] = {}

    @contextmanager
    def phase(self, name: str, *, drain: bool = True) -> Iterator[Phase]:
        # The sampler connects before the window opens: its client's setup statements carry
        # no tag and are not the phase's.
        sampler = Sampler(self.env, self.server_pid)
        p = Phase(name)
        sampler.sample()
        sampler.start()
        t0 = time.monotonic()
        try:
            yield p
        finally:
            p.seconds = round(time.monotonic() - t0, 2)
            sampler.done.set()
            sampler.join()
            ended = time.time()
            flush_logs(self.ch, log="QUERY_LOG")
            measured = {
                "seconds": p.seconds,
                **p.out,
                "clickhouse": statements(self.ch, p.started, ended),
                "memory_peak": sampler.peaks,
                "host_load": sampler.host_load(),
            }
            if drain:
                measured["mutations"] = mutations(self.ch, p.started, ended)
            self.phases[name] = measured
            print(name, json.dumps(measured, default=str)[:1500], flush=True)


@dataclass
class Run:
    """One leg's run: its arguments, its probe, and its record, saved even when the leg
    fails."""

    args: argparse.Namespace
    probe: Probe
    record: dict[str, Any]

    @property
    def org(self) -> str:
        return str(self.record["org"])


# ---- the stores and the server ----


def own_stores(ch: Any) -> None:
    """Refuse a ClickHouse whose documents or memory rows name an org of another harness or
    of anyone: the legs load, remove and purge, and the workers they run walk every org."""
    other = _query(
        ch,
        "SELECT (SELECT count() FROM loom.documents WHERE NOT startsWith(org, {p:String})) "
        "+ (SELECT count() FROM loom.memory WHERE NOT startsWith(org, {p:String}))",
        p=ORG_PREFIX,
    )[0][0]
    if other:
        raise SystemExit(
            f"this ClickHouse holds {other} document and memory rows of orgs not named "
            f"{ORG_PREFIX}…: point the harness only at stores of its own"
        )


def free_server(base_url: str) -> dict[str, Any]:
    """The server's build and providers; SystemExit unless it names its commit, which the
    record keeps, embeds as this process does (`FREE_PROVIDERS`) and its LLM is the fake
    client."""
    health = httpx.get(f"{base_url}/v1/health", timeout=30).json()
    build = health.get("build_commit")
    if build in (None, "", "unknown"):
        raise SystemExit("the server names no commit: start it with LOOM_BUILD_COMMIT set")
    model, dims = health.get("embedding_model"), health.get("embedding_dim_configured")
    want = (FREE_PROVIDERS["LOOM_EMBEDDING_MODEL"], int(FREE_PROVIDERS["LOOM_EMBEDDING_DIM"]))
    if (model, dims) != want or health.get("fake_llm") is not True:
        raise SystemExit(
            f"the server embeds with {model!r} at {dims} dimensions, a fake LLM: "
            f"{health.get('fake_llm')}; start it with "
            + " ".join(f"{k}={v}" for k, v in FREE_PROVIDERS.items())
        )
    return {"build": build, "embedding_model": model, "embedding_dim": dims}


def clickhouse_of(ch: Any) -> dict[str, Any]:
    """The ClickHouse the run used: its version, its container's memory and the share of it
    ClickHouse lets itself use."""
    version, cap, limit = _query(
        ch,
        "SELECT version(), (SELECT value FROM system.asynchronous_metrics "
        "WHERE metric = 'CGroupMemoryTotal'), (SELECT value FROM system.server_settings "
        "WHERE name = 'max_server_memory_usage')",
    )[0]
    return {
        "version": version,
        "memory_cap_gib": round(float(cap or 0) / 2**30, 2),
        "memory_limit_gib": round(int(limit) / 2**30, 2),
    }


def new_org(leg: str, size: int, spread: int = 1) -> str:
    return f"{ORG_PREFIX}{leg}-{size}-{spread}-{uuid.uuid4().hex[:6]}"


def namespaces_of(spread: int) -> list[str]:
    return [f"ns{n:03d}" for n in range(spread)]


async def _connect() -> Any:
    """This process's ClickHouse client and the reads a server's boot makes first."""
    from server.code.app.index import repo_registry
    from server.core.ch import get_client
    from server.wiring import wire

    wire()
    ch = get_client()
    await ch.connect()
    await repo_registry.refresh_db_repos(force=True)
    return ch


_LOOP: asyncio.AbstractEventLoop | None = None


def in_process[T](call: Callable[[], Awaitable[T]]) -> T:
    """`call()` with this process's ClickHouse client connected, on the one event loop
    this process runs server code on, as a server or a workers pod runs one: the server's
    module-level locks and caches bind to the loop that first used them."""
    global _LOOP

    async def inside() -> T:
        from server.memory.app import after_write, graph_write_marks, intent_marks

        ch = await _connect()
        try:
            return await call()
        finally:
            # The work the calls left to run after them, as a server's shutdown waits.
            await after_write.drain()
            await intent_marks.drain()
            await graph_write_marks.drain(timeout_s=5.0)
            await ch.disconnect()

    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
    return _LOOP.run_until_complete(inside())


class Server:
    """The server under test, called as an org admin or a platform admin with tokens
    signed by the `--env` file's key."""

    def __init__(self, base_url: str, org: str) -> None:
        from server.auth import keyring
        from server.auth.jwt import mint_token

        keyring.load_for_offline_mint()
        self.org = org
        self.http = httpx.Client(base_url=base_url, timeout=HTTP_TIMEOUT_S)
        self.tokens = {
            role: mint_token(
                f"bench-{role}@acme.test",
                org,
                ["*"],
                [role],
                ttl_seconds=TOKEN_TTL_S,
                is_service_account=False,
            )
            for role in ("org_admin", "platform_admin")
        }

    def call(self, op: str, body: dict[str, Any], role: str = "org_admin") -> httpx.Response:
        auth = {"Authorization": f"Bearer {self.tokens[role]}"}
        return self.http.post(f"/v1/{op}", json={"org": self.org, **body}, headers=auth)

    def ok(self, op: str, body: dict[str, Any], role: str = "org_admin") -> dict[str, Any]:
        return _answer(op, self.call(op, body, role))

    def setup(self, op: str, body: dict[str, Any], role: str = "org_admin") -> dict[str, Any]:
        """`ok` for a call that sets a run up, which no phase measures: a 503 that says to
        retry (`retryable`, or a `retry_after_s`) is sent again after the wait it names
        (SETUP_WAIT_S when it names none), up to SETUP_TRIES tries. After a restart the
        server refuses so until the reads it gates on catch up: SCIM provisioning
        (`AUTH_UNAVAILABLE`), the fleet's heartbeats (`holds_not_ready`)."""
        for _ in range(SETUP_TRIES - 1):
            r = self.call(op, body, role)
            detail = _detail(r) if r.status_code == 503 else {}
            if not (detail.get("retryable") or detail.get("retry_after_s")):
                break
            time.sleep(float(detail.get("retry_after_s") or SETUP_WAIT_S))
        else:
            r = self.call(op, body, role)
        return _answer(op, r)


def _detail(r: httpx.Response) -> dict[str, Any]:
    try:
        detail = r.json().get("detail")
    except ValueError:
        return {}
    return detail if isinstance(detail, dict) else {}


def _answer(op: str, r: httpx.Response) -> dict[str, Any]:
    if r.status_code != 200:
        raise SystemExit(f"{op}: {r.status_code} {r.text[:800]}")
    out: dict[str, Any] = r.json()
    return out


async def _fleet_live(since_ms: int) -> bool:
    """Whether a server beat since `since_ms` (epoch milliseconds) and the fleet gates read
    every live server as current. A heartbeat the restart cut leaves a server's row live
    only until its window passes, and until its next beat the gates refuse: a legal hold's
    placement (`holds_not_ready`), a confirmed retention (`rollout_incomplete`)."""
    from server.auth import machines
    from server.core import instances
    from server.core.ch import get_client

    ch = get_client()
    beats = await ch.query_all(
        f"SELECT count() AS n FROM {instances.TABLE}"
        " WHERE heartbeat_at >= fromUnixTimestamp64Milli({t:Int64})",
        {"t": since_ms},
    )
    if not int(beats[0]["n"]):
        return False
    return await machines.fleet_state(ch, instances.schema_version()) is True


def _answers(probe: Probe, srv: Server, since_ms: int) -> bool:
    """Whether ClickHouse takes a new connection, the server beat since `since_ms` and the
    fleet gates read it live (`_fleet_live`), and it answers a signed call."""
    from clickhouse_connect.driver.exceptions import ClickHouseError

    try:
        probe.ch = ch_client(probe.env)
    except ClickHouseError:
        return False
    try:
        if not in_process(lambda: _fleet_live(since_ms)):
            return False
    except Exception:  # noqa: BLE001 — a ClickHouse still starting is asked again
        return False
    try:
        return srv.call("erasure.status", {"erasure_id": NO_ERASURE}).status_code == 200
    except httpx.HTTPError:
        return False


def restart(run: Run, srv: Server) -> None:
    """Restart ClickHouse with `--restart`, when given, and wait until it and the server
    answer and the server has beaten since: what ClickHouse's memory held of the writes
    before is gone."""
    if not run.args.restart:
        return
    subprocess.run(
        shlex.split(run.args.restart), check=True, capture_output=True, timeout=RESTART_WAIT_S
    )
    restarted_ms = int(time.time() * 1000)
    until = time.monotonic() + RESTART_WAIT_S
    while not _answers(run.probe, srv, restarted_ms):
        if time.monotonic() > until:
            raise SystemExit(f"nothing answered {RESTART_WAIT_S} s after the restart")
        time.sleep(2)
    run.record["restarts"] = run.record.get("restarts", 0) + 1


# ---- the corpus ----


@dataclass(frozen=True, slots=True)
class Slice:
    """The meetings one seeding process writes: indexes `first` to `last` (exclusive) of
    an org's meetings, meeting i in namespace i % len(namespaces)."""

    org: str
    namespaces: tuple[str, ...]
    first: int
    last: int
    meetings: int  # of the whole org
    quoted_every: int
    concurrency: int


def rotation(meeting: int, spread: int) -> int:
    """The meeting's position in its namespace plus the namespace's number: a multiple of
    n picks one meeting in n of the org, spread over its namespaces."""
    return meeting // spread + meeting % spread


def is_held(meeting: int, spread: int) -> bool:
    return rotation(meeting, spread) % HELD_EVERY == 0


def is_quoted(meeting: int, spread: int, every: int) -> bool:
    return every > 0 and rotation(meeting, spread) % every == 0


def source_of(org: str, namespace: str, name: str) -> Any:
    from server.knowledge.domain.sources import KnowledgeSource

    source_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{namespace}/{name}"))
    return KnowledgeSource(
        org=org, namespace=namespace, name=name, kind="recording", source_id=source_id
    )


# Made-up words a turn's text is drawn from, so no two turns or decisions read alike: a
# corpus of near-copies would make every decision a conflict of every other.
VOCAB = tuple(f"{c}{v}{e}" for c in "bdfgklmnprstvz" for v in "aeiou" for e in ("n", "r", "l", ""))


def words(meeting: int, turn: int) -> str:
    pick = random.Random(meeting * 1000 + turn)
    said = " ".join(pick.choice(VOCAB) for _ in range(14))
    return f"In meeting {meeting} turn {turn} we settle {said}."


def meeting_at(meeting: int, meetings: int, now: datetime) -> datetime:
    """When meeting `meeting` of `meetings` was held: spread evenly over SPAN_DAYS back
    from `now`, so a retention of RETENTION_DAYS passes about half of them."""
    return now - timedelta(days=SPAN_DAYS * meeting / meetings)


async def write_meeting(src: Any, meeting: int, at: datetime) -> str:
    """Meeting `meeting` as a recording source's sync pass writes it; its address."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.app.source_sync_recording import listing_meta
    from server.knowledge.domain.discussion import DiscussionItem, Participant
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.domain.transcripts import Entry, recording_turn_map
    from server.memory.domain.provenance import pipeline_actor

    people = [Participant(*p) for p in PEOPLE]
    mid = f"{src.namespace}{meeting:08d}"
    stamp = at.isoformat().replace("+00:00", "Z")
    f = {
        "id": f"rec-{mid}",
        "name": f"{src.name.title()} {meeting}",
        "modifiedTime": stamp,
        "start": stamp,
        "uri": f"https://api.zoom.us/v2/meetings/{mid}/recordings",
        "meeting_id": mid,
    }
    entries = [
        Entry(12.0 * k, 12.0 * k + 10.0, PEOPLE[k % 4][0], words(meeting, k)) for k in range(TURNS)
    ]
    text, tm = recording_turn_map(entries, recording_start=at, item_time=at, participants=people)
    item = DiscussionItem(listing_meta(f), str(f["name"]), text, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        if not await discussion_writes.write_item(src, f, item, ingested_format="transcript"):
            raise RuntimeError(f"meeting {meeting} was not written")
    return str(f["uri"])


async def write_decision(org: str, namespace: str, uri: str, meeting: int) -> None:
    """A decision the extractor mined from `uri`, its one quote the person's first turn."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app import decision_lineage
    from server.memory.app.decision import handle_decision_record
    from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
    from server.memory.domain.provenance import pipeline_actor
    from server.memory.store import memory_rows_by_identity_keys

    said = words(meeting, 0)
    scenario = f"item-{meeting:08d}"
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                category="design:fake",
                scenario=scenario,
                reasoning=f"{PEOPLE[0][0]}: {said}",
                outcome=f"{PEOPLE[0][0]}: {said}",
                confidence=0.5,
                source_class="derived",
                source_resource_id=f"knowledge:{namespace}/{uri}#{scenario}",
            )
        )
    ident = (org, namespace, EXTRACTOR_AGENT, "-", "-", str(out.memory_key))
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    edge = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=namespace,
        source_uri=uri,
        section=scenario,
        doc_revision=1,
        doc_metadata={},
        quotes=[Quote(said, 1, PEOPLE[0][0], None, None, None, "")],
        check_flags=(),
    )
    await decision_lineage.record_mined(org, [(row, edge)])


async def _again[T](call: Callable[[], Awaitable[T]]) -> tuple[T, int]:
    """`call()` and the times it was retried: again after a refusal that says to retry
    (ClickHouse short of memory, a store that did not answer, a write fence's admission
    past its deadline, a meeting written whose older chunks were not retired, a statement
    past its time bound, an address a failed try still claims, a vector copy whose gate
    could not confirm the fleet, a suppression or opt-out list that could not be read), up
    to SEED_TRIES tries in all: the seeding's own load, not what a leg measures."""
    from server.core.errors import BackendTimeoutError, BackendUnavailableError, OverloadedError
    from server.knowledge.app.attribution_optout import OptOutUnreadable
    from server.knowledge.app.suppression import SuppressionUnreadable

    retried = (
        OverloadedError,
        BackendUnavailableError,
        BackendTimeoutError,
        SuppressionUnreadable,
        OptOutUnreadable,
    )
    for retries in range(SEED_TRIES - 1):
        try:
            return await call(), retries
        except retried:
            await asyncio.sleep(min(2 ** (retries + 1), SEED_BACKOFF_MAX_S))
    return await call(), SEED_TRIES - 1


async def _seed(part: Slice) -> int:
    now = datetime.now(UTC)
    gate = asyncio.Semaphore(part.concurrency)
    spread = len(part.namespaces)
    retried = 0

    async def one(i: int) -> None:
        nonlocal retried
        ns = part.namespaces[i % spread]
        src = source_of(part.org, ns, BOARD if is_held(i, spread) else STANDUP)
        async with gate:
            at = meeting_at(i, part.meetings, now)
            uri, n = await _again(lambda: write_meeting(src, i, at))
            retried += n
            if is_quoted(i, spread, part.quoted_every):
                _, n = await _again(lambda: write_decision(part.org, ns, uri, i))
                retried += n

    await asyncio.gather(*(one(i) for i in range(part.first, part.last)))
    return retried


def seed_slice(part: Slice) -> int:
    """One seeding process's meetings; the writes it retried."""
    return in_process(lambda: _seed(part))


def register_sources(org: str, namespaces: Sequence[str]) -> None:
    async def register() -> None:
        from server.knowledge.store import sources

        for ns in namespaces:
            for name in (STANDUP, BOARD):
                await sources.insert_source(source_of(org, ns, name))

    in_process(register)


def seed(run: Run, namespaces: Sequence[str], meetings: int, quoted_every: int) -> Server:
    """Register both sources of each namespace and write the org's meetings from `--first`,
    in chunks of `--seed-chunk` (all in one for 0), each a phase of `--seed-procs`
    processes, with ClickHouse restarted before each and after the last (`restart`), so
    no chunk starts from the memory earlier writes left and the measured phases start
    fresh; the server, signed in as the org. `record["seed"]["through"]` is the meeting a
    failed seed resumes from."""
    args = run.args
    srv = Server(args.base_url, run.org)
    register_sources(run.org, namespaces)
    done = run.record.setdefault(
        "seed", {"through": args.first, "seconds": 0.0, "retries": 0, "chunks": 0}
    )
    step = args.seed_chunk or meetings
    for a in range(args.first, meetings, step):
        b = min(a + step, meetings)
        width = -(-(b - a) // args.seed_procs)
        parts = [
            Slice(
                org=run.org,
                namespaces=tuple(namespaces),
                first=lo,
                last=min(lo + width, b),
                meetings=meetings,
                quoted_every=quoted_every,
                concurrency=args.concurrency,
            )
            for lo in range(a, b, width)
        ]
        restart(run, srv)
        with run.probe.phase(f"seed {a}-{b}", drain=False) as p:
            with ProcessPoolExecutor(len(parts), mp_context=get_context("spawn")) as pool:
                retried = sum(pool.map(seed_slice, parts))
            p.out.update(meetings=b - a, retries=retried)
        done.update(
            through=b,
            seconds=round(done["seconds"] + p.seconds, 1),
            retries=done["retries"] + retried,
            chunks=done["chunks"] + 1,
        )
    restart(run, srv)
    done["process_peak_mib"] = round(
        resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1
    )
    return srv


# ---- running workers here, as a workers pod runs them ----


Pass = tuple[str, Callable[[], Awaitable[Any]]]  # a worker's name and its pass
CUT = "cut_at_deadline"  # a pass the deadline cancelled, as the supervisor cancels one


async def supervised(
    name: str, run_pass: Callable[[], Awaitable[Any]], cursor: str = ""
) -> tuple[Any, Any]:
    """`run_pass()` as the supervisor runs a pass of worker `name`: under a fresh pass
    context that carries `cursor` and the pass's deadline, cancelled at that deadline, and
    stopped and cleared after; its outcome (CUT when cancelled) and its context."""
    from server.workers import pass_context
    from server.workers.registry import pass_deadline_seconds

    deadline = pass_deadline_seconds(name)
    ctx = pass_context.begin(name, resume_cursor=cursor)
    ctx.deadline_at = time.monotonic() + deadline
    try:
        async with asyncio.timeout(deadline):
            return await run_pass(), ctx
    except TimeoutError:
        return CUT, ctx
    finally:
        ctx.stopped.set()
        pass_context.clear()


def _summary(runs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "passes": len(runs),
        "seconds": round(sum(r["seconds"] for r in runs), 2),
        "pass_seconds_max": max((r["seconds"] for r in runs), default=0.0),
        "behind": sum(1 for r in runs if r["behind"]),
        "cut_at_deadline": sum(1 for r in runs if r["outcome"] == CUT),
        "outcomes": runs[:3] + runs[-2:] if len(runs) > 5 else runs,
    }


async def worker_passes(
    workers: Sequence[Pass], done: Callable[[], Awaitable[bool]]
) -> dict[str, Any]:
    """Each worker's pass in turn, back to back, as the supervisor runs it (`supervised`),
    the last cursor a pass left carried to the worker's next, until `done()` or PASSES_MAX
    rounds; each worker's passes and outcomes."""
    cursors = {name: "" for name, _ in workers}
    runs: dict[str, list[dict[str, Any]]] = {name: [] for name, _ in workers}
    rounds = 0
    while rounds < PASSES_MAX and not await done():
        for name, run_pass in workers:
            t = time.monotonic()
            outcome, ctx = await supervised(name, run_pass, cursors[name])
            # A pass that leaves no cursor keeps the last, as the supervisor keeps it.
            cursors[name] = ctx.cursor or cursors[name]
            runs[name].append(
                {
                    "seconds": round(time.monotonic() - t, 2),
                    "behind": ctx.behind,
                    "outcome": outcome,
                }
            )
        rounds += 1
    return {"rounds": rounds, "finished": await done(), **{n: _summary(r) for n, r in runs.items()}}


@contextmanager
def swapped(module: Any, **functions: Callable[..., Any]) -> Iterator[None]:
    """`module`'s functions of these names replaced while the block runs, its own again
    after, however the block ends."""
    originals = {name: getattr(module, name) for name in functions}
    for name, fn in functions.items():
        setattr(module, name, fn)
    try:
        yield
    finally:
        for name, fn in originals.items():
            setattr(module, name, fn)


@contextmanager
def timed_calls(*targets: tuple[Any, str, str]) -> Iterator[dict[str, list[tuple[int, float]]]]:
    """Each call of each `(module, function, parameter)` while the block runs, as (the size
    of that parameter, the addresses or keys it names; its seconds), by function. The
    module's functions are its own again after the block, however it ends (`swapped`)."""
    calls: dict[str, list[tuple[int, float]]] = {name: [] for _, name, _ in targets}

    def timed(
        name: str, param: str, fn: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        signature = inspect.signature(fn)

        async def call(*a: Any, **kw: Any) -> Any:
            named = signature.bind_partial(*a, **kw).arguments.get(param) or ()
            t = time.monotonic()
            try:
                return await fn(*a, **kw)
            finally:
                calls[name].append((len(named), time.monotonic() - t))

        return call

    with ExitStack() as stack:
        for module, name, param in targets:
            stack.enter_context(
                swapped(module, **{name: timed(name, param, getattr(module, name))})
            )
        yield calls


def call_summary(calls: dict[str, list[tuple[int, float]]]) -> dict[str, Any]:
    """Per function: calls, the largest size one named, and the seconds of the slowest and
    of all."""
    return {
        name: {
            "calls": len(c),
            "largest": max((n for n, _ in c), default=0),
            "slowest_s": round(max((s for _, s in c), default=0.0), 2),
            "total_s": round(sum(s for _, s in c), 2),
        }
        for name, c in calls.items()
    }


async def _count(sql: str, **params: Any) -> int:
    from server.core.ch import get_client

    rows = await get_client().query_all(sql, params)
    return int(next(iter(rows[0].values()))) if rows else 0


async def live_documents(
    org: str, namespace: str, *, before: datetime | None = None, source: str = ""
) -> int:
    """Live heads of the namespace; with `before`, of meetings held before it alone, and
    with `source`, of that source's alone."""
    return await _count(
        "SELECT count() AS n FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND superseded_at IS NULL "
        "AND dated_at < {before:DateTime} AND ({tag:String} = '' OR has(tags, {tag:String}))",
        org=org,
        ns=namespace,
        before=before or datetime(2200, 1, 1),
        tag=f"source:{source}" if source else "",
    )


async def removals_open(org: str) -> int:
    """Privacy removal records of the org still waiting for the purge."""
    return await _count(
        "SELECT count() AS n FROM loom.document_removals FINAL WHERE org = {org:String} "
        "AND kind = 'privacy' AND state = 'removed'",
        org=org,
    )


async def decision_rows(org: str) -> int:
    """Rows of the org's decisions in `loom.memory`, every version: none once purged."""
    return await _count(
        "SELECT count() AS n FROM loom.memory WHERE org = {org:String} "
        "AND memory_type = 'decision'",
        org=org,
    )


# ---- legs ----


def saga_row(ch: Any, erasure_id: str) -> dict[str, Any]:
    """The saga's ledger row as it stands: its status, step, attempts and reason, and the
    seconds since its last checkpoint."""
    got = ch.query(
        "SELECT status, current_step, attempts, failure_reason, "
        "dateDiff('second', last_checkpoint_at, now()) AS idle_s "
        "FROM loom.erasure_requests FINAL WHERE id = {id:UUID}",
        parameters={"id": erasure_id},
        settings={"log_comment": PROBE_TAG},
    )
    return dict(zip(got.column_names, got.result_rows[0], strict=True))


# The erasure recovery pass's scans of the ledger: the sagas it resumes, and those whose
# attempts are spent, which it abandons.
RECOVERY_SCANS = ("list_stuck_in_progress", "list_unabandoned_exhausted")


async def recover_own(erasure_id: str) -> bool:
    """The erasure recovery worker's pass (`recovery.run_pass`) as the supervisor runs it
    (`supervised`), its scans (`RECOVERY_SCANS`) narrowed to this run's saga, so another
    run's saga left in the store is not resumed inside this run's window; whether it
    resumed the saga."""
    from server.erasure.store import ledger
    from server.erasure.workers import recovery

    def own(scan: Callable[..., Awaitable[list[Any]]]) -> Callable[..., Awaitable[list[Any]]]:
        async def read(**kw: Any) -> list[Any]:
            rows = await scan(**(kw | {"batch_size": RECOVERY_SCAN}))
            return [r for r in rows if str(r["id"]) == erasure_id]

        return read

    async def one() -> bool:
        with swapped(ledger, **{name: own(getattr(ledger, name)) for name in RECOVERY_SCANS}):
            return (await recovery.run_pass()).resumed > 0

    outcome, _ = await supervised("erasure_recovery", one)
    return outcome is not False  # a pass cut at its deadline had resumed it


STALLED = "no checkpoint for the stale threshold"  # a run that stopped, not handed off


def follow_saga(
    read: Callable[[], dict[str, Any]],
    recover: Callable[[], bool],
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Follow the saga's ledger row (`read`) to its end and run the recovery worker's part,
    which the server runs none of: `recover()` is one pass for this saga, True when it
    resumed it. A run the request handed off gets a pass at once, as when the worker's pass
    is due; once a pass has run, the next comes a worker interval later, as the supervisor
    spaces them; a failed saga, or one whose run stopped checkpointing (`STALLED`: its
    process died or hung), gets a pass each interval, as the worker resumes one whose last
    checkpoint is `stale_threshold_seconds` old. The end: completed, abandoned with its
    attempts spent, or failed or stalled with no pass resuming it within that threshold and
    two intervals more. Each step's first sighting and each failure or stall, in seconds
    from the start, the passes run and those that resumed the saga, and its attempts."""
    from server.erasure.domain.failure_reason import ABANDONED_REASON_PREFIX, SPEAKER_HANDED_OFF
    from server.erasure.workers import recovery
    from server.settings import settings

    interval = settings.erasure_recovery_interval_seconds
    stale_s = recovery.RecoveryConfig().stale_threshold_seconds
    give_up_s = stale_s + 2 * interval
    started = clock()
    steps: dict[str, float] = {}
    failures: list[dict[str, Any]] = []
    passes = resumes = 0
    failed_since: float | None = None
    row = read()
    while (now := clock()) - started < SAGA_MAX_S:
        at = round(now - started, 1)
        steps.setdefault(str(row["current_step"]), at)
        state, reason = row["status"], str(row["failure_reason"])
        if state == "completed" or reason.startswith(ABANDONED_REASON_PREFIX):
            break
        handed_off = state == "in_progress" and reason == SPEAKER_HANDED_OFF
        stalled = state == "in_progress" and not handed_off and int(row["idle_s"]) >= stale_s
        if state == "failed" or stalled:
            if failed_since is None:
                failed_since = now
                failures.append(
                    {"at_s": at, "attempt": int(row["attempts"]), "reason": reason or STALLED}
                )
            elif now - failed_since > give_up_s:
                break  # no pass took it
            sleep(interval)
        elif handed_off:
            if passes:
                sleep(interval)
        else:
            failed_since = None  # running again
            sleep(STATUS_POLL_S)
            row = read()
            continue
        passes += 1
        if recover():
            resumes += 1
            if failed_since is not None:
                # From the failure to the end of the pass that resumed it.
                failures[-1]["resumed_after_s"] = round(clock() - failed_since, 1)
                failed_since = None
        row = read()
    return {
        "step_first_seen_s": steps,
        "recovery_passes": passes,
        "resumes": resumes,
        "attempts": int(row["attempts"]),
        "failures": failures,
    }


RECEIPT_KEYS = (
    "status",
    "residue_count",
    "documents_rewritten",
    "turns_removed",
    "decisions_purged",
    "found_after_preview",
    "held_skipped",
    "deleted_documents_purged",
    "failure_reason",
)


async def _held(org: str) -> set[str]:
    """The namespaces of `org` whose board source an active hold names already."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT DISTINCT namespace FROM loom.legal_holds FINAL WHERE org = {org:String}"
        " AND state = 'active' AND has(targets.value, {board:String})",
        {"org": org, "board": BOARD},
    )
    return {str(r["namespace"]) for r in rows}


def place_holds(srv: Server, namespaces: Sequence[str]) -> None:
    """A hold on each namespace's board source, but on none an earlier run of a continued
    seed placed (`--org`): a second hold of the same source would hold nothing more."""
    held = in_process(lambda: _held(srv.org))
    for ns in namespaces:
        if ns in held:
            continue
        srv.setup(
            "knowledge.legal_hold.place",
            {
                "namespace": ns,
                "reason": "Board minutes preserved for the audit",
                "targets": [{"kind": "source", "value": BOARD}],
            },
        )


def preview_summary(answer: dict[str, Any], body: bytes) -> dict[str, Any]:
    blocks = answer.get("namespaces") or []
    return {
        "answer_kib": round(len(body) / 1024, 1),
        "namespaces_answered": len(blocks),
        "unchecked_namespaces": len(answer.get("unchecked_namespaces") or []),
        "documents_listed": sum(len(b.get("documents") or []) for b in blocks),
        "documents_more": sum(int(b.get("documents_more") or 0) for b in blocks),
        "held_listed": sum(1 for b in blocks for d in b.get("documents") or [] if d.get("on_hold")),
        "decisions_quoting": sum(len(b.get("decisions_quoting") or []) for b in blocks),
        "truncated": bool(answer.get("truncated")),
    }


def erasure_total(rounds: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The rounds' erasure phases together: their time, statuses, summed receipt counts,
    recovery passes and what their statements read and mutated."""
    counts = [k for k in RECEIPT_KEYS if k not in ("status", "failure_reason")]
    return {
        "rounds": len(rounds),
        "seconds": round(sum(r["seconds"] for r in rounds), 1),
        "statuses": [r["receipt"]["status"] for r in rounds],
        "receipt": {k: sum(int(r["receipt"].get(k) or 0) for r in rounds) for k in counts},
        "recovery_passes": sum(r["recovery_passes"] for r in rounds),
        "resumes": sum(r["resumes"] for r in rounds),
        "read_mib": round(sum(r["clickhouse"]["read_mib"] for r in rounds), 1),
        "statements": sum(r["clickhouse"]["statements"] for r in rounds),
        "mutations": sum(r["mutations"]["created"] for r in rounds),
    }


def erase(probe: Probe, srv: Server, phase: str, body: dict[str, Any]) -> dict[str, Any]:
    """The phase of one `erasure.request`, followed to its end (`follow_saga`); its record."""
    with probe.phase(phase) as p:
        t = time.monotonic()
        erasure_id = str(srv.ok("erasure.request", body)["erasure_id"])
        p.out["request_s"] = round(time.monotonic() - t, 2)
        p.out.update(
            follow_saga(
                lambda: saga_row(probe.ch, erasure_id),
                lambda: in_process(lambda: recover_own(erasure_id)),
            )
        )
        status = srv.ok("erasure.status", {"erasure_id": erasure_id})
        p.out["receipt"] = {key: status.get(key) for key in RECEIPT_KEYS}
    return probe.phases[phase]


def speaker(run: Run) -> None:
    """Seed the meetings, hold each namespace's board source, then preview and erase in
    rounds, each over the namespaces the previous preview left unchecked."""
    from loom.erasure import speaker_request_from_preview

    args, probe = run.args, run.probe
    spread, meetings = args.namespaces, args.turns // TURNS
    names = namespaces_of(spread)
    run.record.update(
        turns=meetings * TURNS,
        meetings=meetings,
        namespaces=spread,
        held_meetings=sum(is_held(i, spread) for i in range(meetings)),
        quoted_meetings=sum(is_quoted(i, spread, args.quoted_every) for i in range(meetings)),
    )
    srv = seed(run, names, meetings, args.quoted_every)
    place_holds(srv, names)
    pending = names
    rounds: list[dict[str, Any]] = []
    while pending:
        k = len(rounds) + 1
        request = {"namespaces": pending, "identifiers": {"emails": [EMAIL]}}
        with probe.phase(f"preview {k}", drain=False) as p:
            r = srv.call("erasure.speaker_preview", request)
            if r.status_code != 200:
                raise SystemExit(f"preview {k}: {r.status_code} {r.text[:800]}")
            answer = r.json()
            p.out.update(preview_summary(answer, r.content))
        unchecked = list(answer.get("unchecked_namespaces") or [])
        if len(unchecked) >= len(pending):
            raise SystemExit(f"preview {k} checked none of its {len(pending)} namespaces")
        body = speaker_request_from_preview(
            {"request": request, "answer": answer},
            requester="privacy@acme.test",
            reference=f"T-{k}",
        )
        rounds.append(erase(probe, srv, f"erasure {k}", body))
        run.record["erasure"] = erasure_total(rounds)
        pending = unchecked


BARE_MAPS = """
INSERT INTO loom.discussion_turns
    (org, namespace, source_uri, revision, doc_id, kind, item_type, time_precision, version)
SELECT {org:String}, concat('ns', leftPad(toString(number), 7, '0')),
    concat('zoom://bare/', toString(number)), 1, generateUUIDv4(), 'meeting',
    'meeting_transcript', 'turn', 1
FROM numbers({n:UInt32})
"""
ORG_PREVIEW_SETTING = "erasure_preview_org_max_namespaces"


def org_preview(run: Run) -> None:
    """An org-wide preview over `--namespaces` namespaces, each holding one meeting map that
    names no one, written in one statement; the person speaks in none of them."""
    from server.settings import Settings

    args, probe = run.args, run.probe
    run.record["namespaces"] = args.namespaces
    probe.ch.command(BARE_MAPS, parameters={"org": run.org, "n": args.namespaces})
    srv = Server(args.base_url, run.org)
    restart(run, srv)
    raised = args.namespaces > Settings.model_fields[ORG_PREVIEW_SETTING].default
    if raised:
        srv.setup(
            "admin/settings.set",
            {"name": ORG_PREVIEW_SETTING, "value": args.namespaces},
            "platform_admin",
        )
        time.sleep(3)  # every server adopts a runtime override within its refresh
    try:
        with probe.phase("preview", drain=False) as p:
            r = srv.call(
                "erasure.speaker_preview", {"namespaces": ["*"], "identifiers": {"emails": [EMAIL]}}
            )
            p.out["status_code"] = r.status_code
            if r.status_code == 200:
                p.out.update(preview_summary(r.json(), r.content))
            else:
                p.out["answer"] = r.text[:500]
    finally:
        if raised:
            srv.setup(
                "admin/settings.set", {"name": ORG_PREVIEW_SETTING, "clear": True}, "platform_admin"
            )


def run_workers(
    probe: Probe, phase: str, workers: Sequence[Pass], done: Callable[[], Awaitable[bool]]
) -> None:
    """One measured phase of worker passes run here, with each removal, document purge and
    decision purge call they make timed."""
    from server.knowledge.app import document_removals
    from server.knowledge.store import document_purge as purge_store
    from server.memory.app import decision_purge

    targets = (
        (document_removals, "privacy_remove", "uris"),
        (purge_store, "purge_documents", "uris"),
        (decision_purge, "purge_decisions", "keys"),
    )
    with probe.phase(phase) as p, timed_calls(*targets) as calls:
        p.out.update(in_process(lambda: worker_passes(workers, done)))
        p.out["calls"] = call_summary(calls)


def purge(run: Run) -> None:
    """A recording source of `--documents` meetings, each with a decision mined from it,
    removed with its documents; then the sync passes until no copy is live, and the
    decision cascade's and the document purge's passes in turn until no removal record
    waits and no decision row is left."""
    from server.knowledge.app import source_sync
    from server.knowledge.workers import document_purge
    from server.memory.app import decision_cascade

    args, probe, org, ns = run.args, run.probe, run.org, "ns000"
    run.record["documents"] = args.documents
    srv = seed(run, [ns], args.documents, quoted_every=1)
    with probe.phase("remove_call", drain=False) as p:
        for name in (STANDUP, BOARD):
            p.out[f"{name}_documents_pending"] = srv.ok(
                "knowledge.source.remove",
                {
                    "namespace": ns,
                    "name": name,
                    "confirm": name,
                    "delete_documents": True,
                    "reason": "privacy",
                    "requester": "privacy@acme.test",
                },
            ).get("documents_pending")

    async def removed() -> bool:
        return await live_documents(org, ns) == 0

    async def gone() -> bool:
        return await removals_open(org) == 0 and await decision_rows(org) == 0

    async def sync() -> Any:
        return await source_sync.run_sync(org=org, namespace=ns)

    run_workers(probe, "sync_removal", [(source_sync.WORKER, sync)], removed)
    workers = [
        (decision_cascade.WORKER, decision_cascade.run),
        (document_purge.WORKER, document_purge.run_pass),
    ]
    run_workers(probe, "cascade_and_purge", workers, gone)


def make_due(ch: Any, org: str, namespace: str, name: str, change_id: str) -> None:
    """A newer version of the pending change's row, due a minute ago: its hour has passed."""
    got = ch.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} AND change_id = {id:String}",
        parameters={"org": org, "ns": namespace, "name": name, "id": change_id},
        settings={"log_comment": PROBE_TAG},
    )
    row = dict(zip(got.column_names, got.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))


def retention(run: Run) -> None:
    """A recording source of `--documents` meetings over two years; a retention of
    RETENTION_DAYS confirmed and due, then the governance and purge workers until every
    meeting past it is purged."""
    from server.knowledge.workers import document_purge, source_governance

    args, probe, org, ns = run.args, run.probe, run.org, "ns000"
    run.record["documents"] = args.documents
    srv = seed(run, [ns], args.documents, quoted_every=0)
    at = {"namespace": ns, "name": STANDUP, "retention_days": RETENTION_DAYS}
    with probe.phase("retention_call", drain=False) as p:
        preview = srv.ok("knowledge.source.set_retention", {**at, "dry_run": True})
        would = preview["would_delete"]
        opened = srv.ok(
            "knowledge.source.set_retention",
            {**at, "confirm": STANDUP, "preview_sha256": would["preview_sha256"]},
        )
        p.out["would_delete"] = would["documents"]
    run.record["would_delete"] = would["documents"]
    make_due(probe.ch, org, ns, STANDUP, opened["pending_change"]["id"])
    cut = (datetime.now(UTC) - timedelta(days=RETENTION_DAYS)).replace(tzinfo=None)

    async def swept() -> bool:
        return await live_documents(org, ns, before=cut, source=STANDUP) == 0

    async def purged() -> bool:
        return await removals_open(org) == 0

    governance = [("knowledge_source_governance", source_governance.run_pass)]
    run_workers(probe, "governance", governance, swept)
    run_workers(probe, "document_purge", [(document_purge.WORKER, document_purge.run_pass)], purged)


# ---- the command line ----


def host() -> dict[str, Any]:
    """The machine the run used, without its name."""
    mem = Path("/proc/meminfo").read_text().split("\n", 1)[0].split()[1]
    return {
        "cores": os.cpu_count(),
        "memory_gib": round(int(mem) / 2**20),
        "python": sys.version.split()[0],
    }


def save(path: str, key: str, result: dict[str, Any]) -> None:
    """Merge `result` into the runs file under `key`."""
    p = Path(path)
    runs = json.loads(p.read_text()) if p.exists() else {}
    runs[key] = result
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(runs, indent=2, sort_keys=True, default=str) + "\n")


LEGS: dict[str, Callable[[Run], None]] = {
    "speaker": speaker,
    "org-preview": org_preview,
    "purge": purge,
    "retention": retention,
}
SEEDED = ("speaker", "purge", "retention")  # the legs `--org` and `--first` continue


def _key(args: argparse.Namespace) -> str:
    if args.leg == "speaker":
        return f"speaker/{args.turns}/{args.namespaces}"
    if args.leg == "org-preview":
        return f"org-preview/{args.namespaces}"
    return f"{args.leg}/{args.documents}"


def _org(args: argparse.Namespace) -> str:
    """The run's org: `--org`, one of this leg's, or a new one. Refuses the arguments the
    leg does not take: `--quoted-every` outside the speaker leg (the purge leg quotes every
    meeting, the retention leg none), and `--first` with no `--org`."""
    if args.leg != "speaker" and args.quoted_every != QUOTED_EVERY:
        raise SystemExit("--quoted-every is the speaker leg's: a purge quotes every meeting")
    if args.org:
        if args.leg not in SEEDED or not args.org.startswith(f"{ORG_PREFIX}{args.leg}-"):
            raise SystemExit(f"--org continues the seed of an org {ORG_PREFIX}{args.leg}-…")
        return str(args.org)
    if args.first:
        raise SystemExit("--first continues the seed of an --org")
    size = {"speaker": args.turns, "org-preview": args.namespaces}.get(args.leg, args.documents)
    return new_org(args.leg, size, args.namespaces if args.leg == "speaker" else 1)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n", 1)[0])
    ap.add_argument("leg", choices=sorted(LEGS))
    ap.add_argument("--turns", type=int, default=10_000)
    ap.add_argument("--namespaces", type=int, default=1)
    ap.add_argument("--documents", type=int, default=1_000)
    ap.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--server-pid", type=int, default=0, help="sampled for its resident memory")
    ap.add_argument(
        "--env", default=".env", help="the settings file of the stores and the signing key"
    )
    ap.add_argument("--seed-procs", type=int, default=2)
    ap.add_argument("--concurrency", type=int, default=8, help="writes at once per process")
    ap.add_argument("--seed-chunk", type=int, default=0, help="meetings a chunk; 0: one chunk")
    ap.add_argument(
        "--restart",
        default="",
        help="the command that restarts ClickHouse before each seeding chunk and after the last",
    )
    ap.add_argument("--org", default="", help="continue this org's seed and its record in --out")
    ap.add_argument("--first", type=int, default=0, help="the meeting the seed continues from")
    ap.add_argument(
        "--quoted-every",
        type=int,
        default=QUOTED_EVERY,
        help="the speaker leg's; the purge leg quotes every meeting, the retention leg none",
    )
    ap.add_argument("--out", default="")
    return ap


# The arguments a record leaves out: where this machine's server, file and output are.
LOCAL_ARGS = ("base_url", "server_pid", "env", "out")


# The phases that leave an org's data as its seed wrote it.
READ_ONLY_PHASES = ("seed ", "preview")


def changed_since_seed(phases: Iterable[str]) -> list[str]:
    """The phases that changed the org's data after its seed (an erasure, a removal, a
    retention and the passes after them): a seed continued after one would measure a
    smaller job under the same key."""
    return [name for name in phases if not name.startswith(READ_ONLY_PHASES)]


def carried(args: argparse.Namespace) -> dict[str, Any]:
    """What a continued seed (`--org`) takes from the record of its key in `--out` when an
    earlier run of that org left it: the seed's totals, its phases and the restarts, to
    which this run adds its own. Refuses an org a phase changed after its seed
    (`changed_since_seed`) and a `--quoted-every` other than the seed's."""
    p = Path(args.out)
    if not (args.org and args.out and p.exists()):
        return {}
    prior = json.loads(p.read_text()).get(_key(args)) or {}
    if prior.get("org") != args.org or "seed" not in prior:
        return {}
    phases = prior["phases"]
    if changed := changed_since_seed(phases):
        raise SystemExit(f"{args.org} changed after its seed ({', '.join(changed)}): seed anew")
    seeded_with = prior["args"]["quoted_every"]
    if args.quoted_every != seeded_with:
        raise SystemExit(f"{args.org} was seeded with --quoted-every {seeded_with}")
    return {
        "seed": prior["seed"],
        "restarts": int(prior.get("restarts", 0)),
        "phases": {k: v for k, v in phases.items() if k.startswith("seed ")},
    }


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    # Before any server module reads its settings: this process and the seeding processes
    # it spawns read the probe's file and run the providers the server must run.
    os.environ["LOOM_ENV_FILE"] = args.env
    os.environ.update(FREE_PROVIDERS)
    probe = Probe(harness_env(args.env), args.server_pid)
    own_stores(probe.ch)
    earlier = carried(args)
    probe.phases.update(earlier.pop("phases", {}))
    run = Run(
        args,
        probe,
        {
            "leg": args.leg,
            "org": _org(args),
            "args": {k: v for k, v in vars(args).items() if k not in LOCAL_ARGS}
            | {"restart": bool(args.restart)},
            "server": free_server(args.base_url),
            "clickhouse": clickhouse_of(probe.ch),
            "host": host(),
        }
        | earlier,
    )
    started = time.monotonic()
    try:
        LEGS[args.leg](run)
    except BaseException as e:
        run.record["error"] = f"{type(e).__name__}: {e}"[:1000]
        if "seed" in run.record and not changed_since_seed(probe.phases):
            print(f"continue with --org {run.org} --first {run.record['seed']['through']}")
        raise
    finally:
        run.record.update(phases=probe.phases, seconds=round(time.monotonic() - started))
        if args.out:
            save(args.out, _key(args), run.record)
    print(json.dumps(run.record, indent=2, default=str)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
