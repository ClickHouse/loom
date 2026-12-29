"""The load test of the documents-at-scale harness: the target-rate mix of reads against
the loaded corpus, open loop, with bursts, while another namespace runs at its peak and a
back-fill writes beside it. Each consumer class sends under its own token, and the
deployment's rate limits stay in force: the harness never raises them.

Set `LOOM_CH_ANALYSIS_ENABLED=true` on the dedicated test server for the insights calls.
The mix (`MIX`) is 60% search (half of it filtered by source or date, a fifth literal),
15% fetch, 10% catalogue, 5% insights, 5% assistant answers and 5% live reads. Arrivals
take entries in shuffled blocks of 100, each block holding every entry's exact share,
from a generator seeded by `--seed`. The main schedule runs `--sustain-s` seconds at
`--search-rate / 0.6` arrivals a second, with a `--burst-s` burst at `--burst-rate / 0.6`
from each `--bursts` offset. The peak namespace's searches (`--peak-rate`, the `peak`
token) and the back-fill's `knowledge.bulk_add` batches of 50 documents
(`--backfill-docs-per-hour`, the `sync` token) are open loops of their own beside it.
Nothing retries.

Before the schedule each entry's request is sent once. An entry whose op the build does
not serve, whose request field it refuses or ignores, or whose answer lacks what the
entry reads is not built: its slots stay empty and the run is withheld. A probe refused
for its token refuses the setup instead. A run is withheld too when its sends start
more than 5% below the schedule in any segment, when it reaches `--spend-cap-usd` or
cannot read its spend, and against a server with auth off. Searches rerank as the
deployment does, so the bars include its reranker.

With `--restart-command` the run restarts a ClickHouse replica under the load: the
command, `{replica}` replaced by `--restart-replica`, runs once `--restart-at` seconds
into the main schedule and must exit 0 once the replica answers again. The searches the
main schedule starts in the `RESTART_WINDOW_S` from then are the `restart` row, their
p95 held to `RESTART_P95_MS`, with the share whose answer names a namespace `cold`: a
search a graph could not serve because a replica has not loaded it since it started. A
command that fails, that runs past `RESTART_WINDOW_S` (it is then stopped), or that the
run stopped before, withholds the row.

Every row ends with a verdict (`bench._gate.VERDICTS`). An entry's bars are judged on its
answered calls in the sustained segments, each quantile by its confidence interval, and
more than 1% of its calls failing other than by a 429 fails it. Sustained segments too
short to give every bar the answered calls that can pass it refuse the setup, naming the
`--sustain-s` that is long enough; at the default rates the default 2,400 s is. The run
rows are `rate`, `refusals` (any 429, at any tier, fails), `answers` (tokens per answer;
a replayed answer refused for its token budget or context bound fails), `links` and
`facets` (the worst of the entries that read links or facets) and `core` (the worst of
the other entries with a bar), and the run's verdict is the worst of every row and
entry. Exit 0 when every row passes, 1 on a failed or unresolved row, 2 when the server,
a token, an input file or the schedule refuses the setup, 3 for a withheld run.

`--arms` names arms (`ARMS`, `bench/documents_scale_arms.py`) measured after the base
schedule, each under the mix at the design rate in a window of its own and judged as a row
of the report (`arms.<name>`), the run's verdict the worst of every row and arm. An arm's
checks run before the base schedule and write nothing: one that cannot run is withheld,
and the base schedule runs either way. The arms that read the observed source share one
setup, run once before the first of them with no mix running
(`bench/documents_scale_observed.py`). The `per-item` arm (`bench/documents_scale_per_item.py`)
needs the ClickHouse authority: `--arms` naming it on a Postgres-authority deployment
refuses the setup. `--dry-run` prints the order, the checks and each arm's wall time and
calls nothing.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_load.py --size full \\
        --tokens tokens.json --limits limits.json --spend-cap-usd 150
"""

from __future__ import annotations

import argparse
import asyncio
import bisect
import json
import math
import os
import random
import shlex
import signal
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, nullcontext, suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, get_args

import httpx

from bench import documents_scale as ds
from bench import documents_scale_admission as dsa
from bench import documents_scale_arms as arms
from bench import documents_scale_corpus as cf
from bench import documents_scale_observed as dso
from bench import documents_scale_per_item as dpi
from bench._gate import Verdict, worst
from bench.notion_upstream import bind_address
from bench.scale_load import (
    EMBED_DIM,
    EMBED_MODEL,
    ERROR_SHARE,
    LoopResult,
    _pct,
    _save,
    answer_of,
    bar_verdict,
    bounded_samples,
    call_outcome,
    ch_client,
    flush_logs,
    harness_env,
    is_error,
    op_reads,
    open_loop_at,
    rate_shortfall,
    refused_429,
    schedule,
    unbuilt,
)

if TYPE_CHECKING:
    from tests.integration._fake_idp import FakeIdP

ConsumerClass = Literal["bot", "answer_app", "mcp_user", "sync", "peak"]
CONSUMERS: Final[tuple[ConsumerClass, ...]] = get_args(ConsumerClass)
TOKEN_KEYS: Final = (*CONSUMERS, "admin")
Group = Literal["search", "fetch", "catalogue", "insights", "assistant", "live"]
# The run row an entry's verdict counts toward; '' for an entry reported on its own.
RunRow = Literal["core", "links", "facets", ""]
GROUP_ROWS: Final[tuple[RunRow, ...]] = tuple(r for r in get_args(RunRow) if r)
# Every run row a report holds, judged (`judge`) or withheld (`withhold_all`).
RUN_ROWS: Final = ("rate", "refusals", "answers", *GROUP_ROWS)

SEARCH_SHARE: Final = 0.6  # the mix's share of searches: arrivals are the search rate over it
BLOCK: Final = 100  # arrivals of one shuffled block, which holds every share exactly
NS_PEAK: Final = ds.NS_B  # another namespace of the bench org, searched at its peak
NS_FACETS: Final = "facets"
MIRROR_KIND: Final[cf.AccessKind] = "grouped"
MIRROR_NS: Final = cf.mirror_namespace(MIRROR_KIND)
MIRROR_READER: Final = "R10"  # the grouped model's reader of a tenth of the mirror
LINK_SEEDS: Final = 200  # the documents of `a` a link walk starts from
LIVE_SOURCE: Final = "bench-live"
FACET_TEAMS: Final = 50  # values of the facet a count filters on
BACKFILL_BATCH: Final = 50
# The mix's design rates and in-flight cap: searches a second sustained and in a burst,
# on the peak namespace, back-filled documents an hour, and requests in flight a stream.
SEARCH_RATE: Final = 3.0
BURST_RATE: Final = 10.0
PEAK_RATE: Final = 3.0
BACKFILL_DOCS_PER_HOUR: Final = 100_000
MAX_IN_FLIGHT: Final = 512
SPEND_POLL_S: Final = 30.0
REQUEST_TIMEOUT_S: Final = 130.0
BOUND_REFUSALS: Final = ("token_budget", "context_bound")
# Codes that refuse the token a probe was sent with, not the build: the setup is wrong.
TOKEN_REFUSALS: Final = ("AUTH_INSUFFICIENT", "NAMESPACE_NOT_ACCESSIBLE")
SUSTAINED: Final = "sustained"
# `--limits` roles, and the bench namespace each names.
LIMIT_ROLES: Final = {
    "corpus": ds.NS_A,
    "mirror": MIRROR_NS,
    "peak": NS_PEAK,
    "facets": NS_FACETS,
    "backfill": ds.NS_BACKFILL,
}
# The namespaces each consumer class reads, which its token must list. MCP's
# `loom_search` searches the token's home, which for the `mcp_user` viewer is the first
# namespace it lists: the mirror, ahead of `a`, where its link reads go.
CLASS_NAMESPACES: Final[dict[ConsumerClass, tuple[str, ...]]] = {
    "bot": (ds.NS_A, NS_FACETS),
    "answer_app": (ds.NS_A,),
    "mcp_user": (MIRROR_NS, ds.NS_A),
    "sync": (ds.NS_BACKFILL,),
    "peak": (NS_PEAK,),
}
# The op behind each MCP tool the mix calls, and behind each side stream, whose
# statements their calls are charged.
MCP_OPS: Final = {"loom_search": "search.query", "loom_fetch": "knowledge.get"}
STREAM_OPS: Final = {"peak": "search.query", "backfill": ds.BULK_ADD}
AUTH_OFF: Final = "auth is off: consumer-class tiers are not exercised"
# The restart step: the seconds after the restart whose searches the `restart` row judges
# (their p95 is held to `RESTART_P95_MS`).
RESTART_WINDOW_S: Final = 600.0


class SetupRefused(Exception):
    """The server, a token or an input file refuses the run's setup (exit 2)."""


# --- the mix ------------------------------------------------------------------------------


@dataclass
class LoadRun:
    """What a load run's requests read: the documents run (its server, store, shape and
    generator), each consumer class's bearer header, and the replayed questions; and what
    its arms read (`documents_scale_arms.ArmRun`): the served identity provider, the plan
    and mirror an arm's window runs the mix at, what the arms keep, the network, the mix's
    spend so far, and the corpus the mirror holds."""

    docs: ds.Run
    headers: dict[str, dict[str, str]]
    questions: list[dict[str, Any]]
    idp: FakeIdP | str | None = None
    plan: Plan | None = None
    mirrored: tuple[Any, cf.Reader] | str = ""
    held: dict[str, Any] = field(default_factory=dict)
    transport: httpx.AsyncBaseTransport | None = None
    spent_usd: float = 0.0
    arm_ch: Any = None
    corpus: cf.CorpusSpec | None = None  # the mirror's, once `mirror_reader` staged it

    @property
    def org(self) -> str:
        return ds.ORG

    @property
    def base_url(self) -> str:
        return self.docs.base_url

    @property
    def env(self) -> dict[str, str]:
        return self.docs.env

    @property
    def ch(self) -> Any:
        """The arms' own ClickHouse client: the mix's spend poller reads on `docs.ch`."""
        if self.arm_ch is None:
            self.arm_ch = ch_client(self.docs.env)
        return self.arm_ch

    @property
    def admin(self) -> dict[str, str]:
        return self.headers["admin"]

    def _sustained(self) -> float:
        assert self.plan is not None
        return next(s.rate for s in self.plan.parts if s.name == SUSTAINED)

    def entry_rate(self, entry: str) -> float:
        """The mix's arrivals a second of `entry` at the sustained rate."""
        return MIX_BY_NAME[entry].share * self._sustained()

    async def mix_window[T](
        self, name: str, seconds: float, extra: Callable[[], Awaitable[T]]
    ) -> tuple[arms.MixWindow, T]:
        """`extra` beside the mix at the sustained rate for up to `seconds`, with no burst
        and no restart, under what is left of the spend cap. The mix stops when `extra`
        returns, and is judged over the part it ran."""
        assert self.plan is not None
        plan = replace(
            self.plan,
            parts=(Segment(SUSTAINED, 0.0, seconds, self._sustained()),),
            spend_cap_usd=max(self.plan.spend_cap_usd - self.spent_usd, 0.0),
            restart=None,
        )
        report, value = await run_mix(self, plan, self.mirrored, extra, ends_with_extra=True)
        self.spent_usd += float((report.get("spend") or {}).get("usd") or 0.0)
        return arms.MixWindow(name, report), value


Body = Callable[[LoadRun, random.Random], dict[str, Any]]


@dataclass(frozen=True)
class MixEntry:
    """One kind of request of the mix: its share of arrivals, the wire op (or
    `mcp:<tool>`, a `tools/call` through `POST /mcp`), the class that sends it, and its
    bars on the op's own latency in milliseconds (None: no bar)."""

    name: str
    share: float
    op: str
    consumer: ConsumerClass
    group: Group
    body: Body
    p95_ms: float | None
    p50_ms: float | None = None
    p99_ms: float | None = None
    # Request fields the build must take, or the entry is not built.
    needs: tuple[str, ...] = ()
    # Answer fields (a dotted path for a nested one) that must hold something, or the
    # entry is not built: an answer without them measures a read of nothing.
    reads: tuple[str, ...] = ()
    # The namespace an MCP search, which names none, must be addressed to: its answer's
    # `namespace_defaulted`, or the token refuses the setup.
    home: str = ""
    row: RunRow = "core"

    @property
    def tool(self) -> str:
        return self.op.removeprefix("mcp:") if self.op.startswith("mcp:") else ""

    @property
    def wire_op(self) -> str:
        """The op whose statements the entry's calls run."""
        return MCP_OPS.get(self.tool, self.tool) if self.tool else self.op

    @property
    def bars(self) -> tuple[tuple[float, float], ...]:
        """(quantile, bar) of each bar the entry is held to."""
        pairs = ((0.95, self.p95_ms), (0.50, self.p50_ms), (0.99, self.p99_ms))
        return tuple((q, bar) for q, bar in pairs if bar is not None)


def _doc_uri(shape: ds.Shape, d: int) -> str:
    """The address of document `d` of `a`, as the loader writes it (`ds._rows_sql`)."""
    big = shape.a_largest_docs
    return f"src{0 if d < big else 1 + (d - big) % (ds.SOURCES - 1):02}/doc{d}"


def _any_doc(run: LoadRun, rng: random.Random) -> str:
    return _doc_uri(run.docs.shape, rng.randrange(run.docs.shape.a_docs))


def _seed(run: LoadRun, rng: random.Random) -> str:
    return _doc_uri(run.docs.shape, rng.randrange(LINK_SEEDS))


def _search(namespace: str | None, query: str, **extra: Any) -> dict[str, Any]:
    """A `search.query` of `namespace` alone, reranked as the deployment reranks, so the
    bars include its reranker. None names no namespace, as an MCP `loom_search` does: it
    searches the token's home whatever it names."""
    where = {"namespace": namespace} if namespace else {}
    return {
        "org": ds.ORG,
        **where,
        "query": query,
        "top_k": ds.TOP_K,
        "namespace_scope": "this",
        **extra,
    }


def _in_a(**extra: Any) -> dict[str, Any]:
    return {"org": ds.ORG, "namespace": ds.NS_A, **extra}


def _literal(run: LoadRun, rng: random.Random) -> dict[str, Any]:
    planted = ds.PLANT_EVERY * rng.randrange(run.docs.shape.a_chunks // ds.PLANT_EVERY)
    return _search(ds.NS_A, rng.choice(ds.literals(planted)), literal="auto")


def _question(run: LoadRun, rng: random.Random) -> dict[str, Any]:
    asked = rng.choice(run.questions)
    return _in_a(**asked)


# The source filter reads `uri_prefix`, the corpus's sources, and the date filter
# `since`, on the dated time (`ds.DATED_SINCE`): every document of the load is created at
# one time, so a creation-date filter would keep all of them or none. The permissioned
# search keeps every hit (`min_similarity: 0`), so its answer shows what the reader read.
MIX: Final[tuple[MixEntry, ...]] = (
    MixEntry(
        "search.plain",
        0.09,
        "search.query",
        "bot",
        "search",
        lambda run, rng: _search(ds.NS_A, ds.query_text(rng)),
        1500,
        p99_ms=3000,
    ),
    MixEntry(
        "search.permissioned",
        0.09,
        "mcp:loom_search",
        "mcp_user",
        "search",
        lambda run, rng: _search(None, ds.query_text(rng), min_similarity=0.0),
        2000,
        needs=("min_similarity",),
        reads=("knowledge.results",),
        home=MIRROR_NS,
    ),
    MixEntry(
        "search.source",
        0.15,
        "search.query",
        "bot",
        "search",
        lambda run, rng: _search(
            ds.NS_A, ds.query_text(rng), uri_prefix=[f"src{rng.randrange(ds.SOURCES):02}/"]
        ),
        1500,
        needs=("uri_prefix",),
    ),
    MixEntry(
        "search.date",
        0.15,
        "search.query",
        "answer_app",
        "search",
        lambda run, rng: _search(ds.NS_A, ds.query_text(rng), since=ds.DATED_SINCE),
        1500,
        needs=("since",),
    ),
    MixEntry(
        "search.literal", 0.12, "search.query", "bot", "search", _literal, 1500, needs=("literal",)
    ),
    MixEntry(
        "fetch.one",
        0.08,
        "knowledge.get",
        "bot",
        "fetch",
        lambda run, rng: _in_a(source_uri=_any_doc(run, rng)),
        300,
    ),
    MixEntry(
        "fetch.twenty",
        0.03,
        "knowledge.get",
        "answer_app",
        "fetch",
        lambda run, rng: _in_a(items=[{"source_uri": _any_doc(run, rng)} for _ in range(20)]),
        800,
        needs=("items",),
    ),
    MixEntry(
        "links.depth1",
        0.03,
        "mcp:loom_fetch",
        "mcp_user",
        "fetch",
        lambda run, rng: _in_a(source_uri=_seed(run, rng), links={"depth": 1}),
        300,
        needs=("links",),
        reads=("graph",),
        row="links",
    ),
    MixEntry(
        "links.walk3",
        0.01,
        "knowledge.get",
        "bot",
        "fetch",
        lambda run, rng: _in_a(source_uri=_seed(run, rng), links={"depth": 3}),
        1000,
        needs=("links",),
        reads=("graph",),
        row="links",
    ),
    MixEntry(
        "catalog", 0.05, "knowledge.catalog", "answer_app", "catalogue", lambda r, g: _in_a(), 500
    ),
    MixEntry("list", 0.03, "knowledge.list", "bot", "catalogue", lambda r, g: _in_a(limit=50), 500),
    MixEntry(
        "facet.counts",
        0.02,
        "search.query",
        "bot",
        "catalogue",
        lambda run, rng: _search(
            NS_FACETS,
            ds.query_text(rng),
            facets={"team": [f"team-{rng.randrange(FACET_TEAMS)}"]},
            facet_counts=["kind", "severity"],
        ),
        1000,
        needs=("facets", "facet_counts"),
        reads=("facet_counts",),
        row="facets",
    ),
    MixEntry(
        "insights.query",
        0.04,
        "insights.query",
        "answer_app",
        "insights",
        lambda run, rng: _in_a(
            sql="SELECT count() FROM docs_source",
            doc_sets={"source": {"uri_prefix": [f"src{rng.randrange(ds.SOURCES):02}/"]}},
            limit=100,
        ),
        4000,
        needs=("doc_sets",),
    ),
    MixEntry(
        "facet.aggregate",
        0.01,
        "knowledge.query",
        "bot",
        "insights",
        lambda run, rng: {
            "org": ds.ORG,
            "namespace": NS_FACETS,
            "datasets": [{"kind": "facets", "fields": ["kind", "severity"]}],
            "group_by": [{"column": {"column": "kind"}}, {"column": {"column": "severity"}}],
            "aggregates": [{"fn": "count", "name": "items"}],
            "limit": 100,
        },
        3000,
        needs=("kind",),
        reads=("rows",),
        row="facets",
    ),
    MixEntry(
        "assistant.ask",
        0.05,
        "assistant.ask",
        "answer_app",
        "assistant",
        _question,
        60_000,
        p50_ms=30_000,
        p99_ms=100_000,
    ),
    MixEntry(
        "live.query",
        0.05,
        "live.query",
        "bot",
        "live",
        lambda run, rng: _in_a(source=LIVE_SOURCE, query=ds.query_text(rng)),
        None,
        row="",
    ),
)
MIX_BY_NAME: Final = {e.name: e for e in MIX}
# The arms `--arms` names, measured after the base schedule in the order given.
ARMS: Final[dict[str, arms.Arm]] = {
    "observed": dso.OBSERVED_ARM,
    "recheck": dso.RECHECK_ARM,
    "admission": dsa.ADMISSION_ARM,
    "per-item": dpi.ARM,
}
# The p95 the restart step's searches are held to: a plain search's bar.
RESTART_P95_MS: Final = float(MIX_BY_NAME["search.plain"].p95_ms or 0)


def slots(entries: Sequence[MixEntry], arrivals: int, rng: random.Random) -> list[int]:
    """The entry index each of `arrivals` takes: shuffled blocks of `BLOCK`, each holding
    exactly `round(share * BLOCK)` slots of every entry."""
    block = [i for i, e in enumerate(entries) for _ in range(round(e.share * BLOCK))]
    if len(block) != BLOCK:
        raise ValueError(f"the shares fill {len(block)} slots of a block of {BLOCK}")
    out: list[int] = []
    while len(out) < arrivals:
        rng.shuffle(block)
        out += block
    return out[:arrivals]


@dataclass(frozen=True)
class Segment:
    """One piece of the main schedule: `sustained` or `burst <n>`, from `start` for
    `seconds`, at `rate` arrivals a second."""

    name: str
    start: float
    seconds: float
    rate: float

    @property
    def end(self) -> float:
        return self.start + self.seconds


def segments(
    sustain_s: float, bursts: Sequence[float], burst_s: float, search_rate: float, burst_rate: float
) -> list[Segment]:
    """The main schedule: the sustained rate with a burst from each offset of `bursts`.
    Bursts that overlap, or one that ends past `sustain_s`, refuse the setup."""
    out: list[Segment] = []
    at = 0.0
    for n, b in enumerate(sorted(bursts), 1):
        if b < at or b + burst_s > sustain_s:
            raise SetupRefused(
                f"the burst at {b:g} s overlaps another or ends past --sustain-s {sustain_s:g}"
            )
        if b > at:
            out.append(Segment(SUSTAINED, at, b - at, search_rate / SEARCH_SHARE))
        out.append(Segment(f"burst {n}", b, burst_s, burst_rate / SEARCH_SHARE))
        at = b + burst_s
    if sustain_s > at:
        out.append(Segment(SUSTAINED, at, sustain_s - at, search_rate / SEARCH_SHARE))
    return out


def short_schedule(parts: Sequence[Segment], search_rate: float) -> str:
    """Why the sustained segments are too short for every bar of the mix to pass, or '':
    an entry's share of their arrivals below the fewest answered calls that bound its
    quantile (`bounded_samples`) leaves the bar unresolved whatever the server does.
    Names the `--sustain-s`, to the minute, that is long enough at `search_rate`."""
    rate = search_rate / SEARCH_SHARE
    arrivals = rate * sum(s.seconds for s in parts if s.name == SUSTAINED)
    need = {
        f"{e.name} p{q * 100:g}": bounded_samples(q) * BLOCK / round(e.share * BLOCK)
        for e in MIX
        for q, _bar in e.bars
    }
    short = [bar for bar, n in need.items() if n > arrivals]
    if not short:
        return ""
    bursts = sum(s.seconds for s in parts if s.name != SUSTAINED)
    enough = math.ceil((max(need.values()) / rate + bursts) / 60) * 60
    return (
        f"the sustained segments' {arrivals:,.0f} arrivals give too few answered calls to "
        f"pass {', '.join(short)}: run --sustain-s {enough} or longer"
    )


def segment_at(parts: Sequence[Segment], due: float) -> str:
    return next((s.name for s in parts if s.start <= due < s.end), parts[-1].name)


# --- transport ----------------------------------------------------------------------------


def mcp_outcome(r: httpx.Response) -> tuple[str, dict[str, Any]]:
    """The outcome of a `tools/call` answer and what it holds: `ok` with the tool's
    structured result; else a 429 or a rate-limit refusal as `refused_429` names it, or
    `<status>:<code>` from the JSON-RPC error's `data` or the tool result's structured
    error (`tool` where it names no status), with that error."""
    if not r.is_success:
        return call_outcome(r), {}
    try:
        body = r.json()
    except ValueError:
        return f"{r.status_code}:not_json", {}
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        data = error.get("data")
        data = data if isinstance(data, dict) else {}
        return _refusal(data.get("status") or "rpc", data.get("code") or error.get("code"), data)
    result = body.get("result") if isinstance(body, dict) else None
    result = result if isinstance(result, dict) else {}
    held = result.get("structuredContent")
    held = held if isinstance(held, dict) else {}
    if result.get("isError"):
        return _refusal(held.get("status") or "tool", held.get("code", ""), held)
    return "ok", held


def _refusal(status: Any, code: Any, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if code == "RATE_LIMITED" or str(status) == "429":
        return refused_429(data.get("tier"), code), data
    return f"{status}:{code}", data


class Consumers:
    """One client per consumer class, each carrying its class's bearer token, with at
    most `max_in_flight` connections (the `sync` class's carries the back-fill), and the
    MCP session of each class that calls a tool. `transport` replaces the network in
    tests."""

    def __init__(
        self,
        run: LoadRun,
        max_in_flight: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        limits = httpx.Limits(max_connections=max_in_flight)
        timeout = httpx.Timeout(REQUEST_TIMEOUT_S)
        self.clients = {
            c: httpx.AsyncClient(
                base_url=run.docs.base_url,
                headers=run.headers[c],
                limits=limits,
                timeout=timeout,
                transport=transport,
            )
            for c in CONSUMERS
        }
        self.sessions: dict[str, str] = {}

    async def __aenter__(self) -> Consumers:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.gather(*(c.aclose() for c in self.clients.values()))

    async def open_sessions(self, entries: Iterable[MixEntry]) -> None:
        """`initialize` once for each class that calls a tool; its session id is sent on
        every call after it. A refused handshake refuses the setup."""
        for consumer in sorted({e.consumer for e in entries if e.tool}):
            hello = {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "bench-load-mix", "version": "1"},
                },
            }
            r = await self.clients[consumer].post("/mcp", json=hello)
            session = r.headers.get("mcp-session-id")
            if r.status_code != 200 or not session:
                raise SetupRefused(f"MCP initialize as {consumer} answered {r.status_code}")
            self.sessions[consumer] = session

    async def send(
        self, consumer: ConsumerClass, op: str, body: dict[str, Any], n: int
    ) -> tuple[str, Any]:
        """One request to `op` (a wire op, or `mcp:<tool>`) as `consumer`: its outcome and
        what its answer holds. An HTTP answer's body is parsed only by a caller that
        needs it: a probe, or a replayed answer's run id."""
        client = self.clients[consumer]
        if op.startswith("mcp:"):
            call = {"name": op.removeprefix("mcp:"), "arguments": body}
            rpc = {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": call}
            r = await client.post(
                "/mcp", json=rpc, headers={"Mcp-Session-Id": self.sessions[consumer]}
            )
            return mcp_outcome(r)
        r = await client.post(f"/v1/{op}", json=body)
        return call_outcome(r), r


def _at(answer: dict[str, Any], path: str) -> Any:
    """What an answer holds at the dotted `path`, or None."""
    held: Any = answer
    for key in path.split("."):
        held = held.get(key) if isinstance(held, dict) else None
    return held


def token_refused(outcome: str) -> bool:
    """Whether a probe's outcome refuses its token (a 401, a 403, or a tool result's
    refusal of the namespace or the role), which no build would serve."""
    status, _, code = outcome.partition(":")
    return status in ("401", "403") or code in TOKEN_REFUSALS


def not_built(entry: MixEntry, outcome: str, answer: dict[str, Any]) -> str:
    """Why the build that gave `outcome` and `answer` to the entry's probe has not built
    the entry, or ''."""
    if why := unbuilt(entry.op, outcome, answer, entry.needs):
        return why
    if outcome != "ok":
        return f"the probe answered {outcome}"
    empty = [f for f in entry.reads if not _at(answer, f)]
    return f"the answer holds no {', '.join(empty)}" if empty else ""


async def probe(run: LoadRun, consumers: Consumers, entries: Sequence[MixEntry]) -> dict[str, str]:
    """Each entry's request sent once, at `limit: 1` where it names a limit: the
    entries that are not built, with why. A probe refused for its token, or an MCP
    search addressed to another namespace than the entry's `home`, refuses the setup
    naming the class: a token that cannot read what the entry reads is no missing
    feature."""
    reasons: dict[str, str] = {}
    for n, entry in enumerate(entries):
        body = entry.body(run, run.docs.rng)
        if "limit" in body:
            body["limit"] = 1
        try:
            outcome, held = await consumers.send(entry.consumer, entry.op, body, n)
        except httpx.HTTPError as e:
            reasons[entry.name] = f"the probe failed: {type(e).__name__}"
            continue
        if token_refused(outcome):
            raise SetupRefused(f"the {entry.consumer} token is refused {entry.name}: {outcome}")
        answer = answer_of(held)
        if entry.home and outcome == "ok":
            landed = answer.get("namespace_defaulted") or "its own namespace"
            if landed != entry.home:
                raise SetupRefused(
                    f"the {entry.consumer} token's {entry.tool} searches {landed}, not "
                    f"{entry.home}: list {entry.home} first among its namespaces"
                )
        if why := not_built(entry, outcome, answer):
            reasons[entry.name] = why
    return reasons


# --- the run ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    """One request sent: its entry (or side stream), class, schedule segment, outcome
    and time; an answer's run id, whether it was refused for a token bound, when it was
    due in the main schedule (seconds from its start), and whether a search's answer
    names a namespace `cold` (`named_cold`, read in the restart step's window alone)."""

    entry: str
    consumer: str
    segment: str
    outcome: str
    ms: float
    run_id: str = ""
    bound: bool = False
    due: float = 0.0
    cold: bool = False


def named_cold(held: Any) -> bool:
    """Whether a search's answer names a namespace in `vector_index_skipped` with reason
    `cold`: its graph was not read since a replica has not loaded it, and its fallback
    answered. `search.query` nests the search's answer under `knowledge`."""
    answer = answer_of(held)
    skipped = _at(answer, "knowledge.vector_index_skipped") or []
    return any(isinstance(s, dict) and s.get("reason") == "cold" for s in skipped)


def bound_refusal(held: Any) -> bool:
    """Whether a refused answer names a token budget or a context bound as its reason or
    code."""
    detail = answer_of(held).get("detail")
    if not isinstance(detail, dict):
        return False
    said = {str(detail.get(k, "")).lower() for k in ("reason", "code")}
    return bool(said & set(BOUND_REFUSALS))


@dataclass
class Driven:
    """What the schedule did: every call, each stream's loop, and the spend poller's
    last reading (`spend_cap_at` set once the cap stopped the run, `spend_unread` once
    a failed reading did)."""

    calls: list[Call] = field(default_factory=list)
    loops: dict[str, LoopResult] = field(default_factory=dict)
    spent_usd: float = 0.0
    spend_cap_at: float | None = None
    spend_unread: str = ""
    started: float = 0.0
    ended: float = 0.0
    # The restart command's exit status and seconds; None while it has not run, and
    # with `restart_stopped`, once it ran past `RESTART_WINDOW_S` and was stopped.
    restart_exit: int | None = None
    restart_s: float = 0.0
    restart_stopped: bool = False


@dataclass(frozen=True)
class Restart:
    """The restart step: `command`, `{replica}` replaced by `replica`, run `at` seconds
    into the main schedule."""

    command: str
    replica: str
    at: float

    def window(self, due: float) -> bool:
        """Whether a send due `due` seconds into the schedule falls in the
        `RESTART_WINDOW_S` from the restart."""
        return self.at <= due < self.at + RESTART_WINDOW_S


def hook_shell(command: str, replica: str) -> str:
    """The shell command a restart hook runs for `replica`: `command` with each
    `{replica}` replaced by the name, shell-quoted, so the name is one word whatever it
    holds. The class run's hook takes the same form."""
    return command.replace("{replica}", shlex.quote(replica))


@dataclass(frozen=True)
class Plan:
    """The run's schedules: the main one's segments and the built entries, the side
    streams' rates, the spend cap, the in-flight cap and the restart step, if any."""

    parts: tuple[Segment, ...]
    entries: tuple[MixEntry, ...]
    peak_rate: float
    backfill_docs_per_s: float
    spend_cap_usd: float
    max_in_flight: int
    restart: Restart | None = None


def spent_since(ch: Any, start: float) -> float:
    """The provider cost the bench org's calls recorded since `start`."""
    return float(
        ch.query(
            "SELECT sum(upstream_cost_usd) FROM loom.agent_events "
            "WHERE org = {org:String} AND ts >= fromUnixTimestamp64Milli({start:Int64})",
            parameters={"org": ds.ORG, "start": int(start * 1000)},
        ).result_rows[0][0]
        or 0
    )


async def poll_spend(
    run: LoadRun, plan: Plan, driven: Driven, stop: asyncio.Event, done: asyncio.Event
) -> None:
    """Read the spend every `SPEND_POLL_S` until `done`, and once more after it; at the
    cap, or at a reading that fails, set `stop`: no send starts after it, and the ones
    in flight finish. A run whose spend cannot be read is not run past its cap."""
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), SPEND_POLL_S)
        except TimeoutError:
            pass
        try:
            driven.spent_usd = await asyncio.to_thread(spent_since, run.docs.ch, driven.started)
        except Exception as e:  # noqa: BLE001 — an unread spend stops the run, not the poller
            driven.spend_unread = f"spend unreadable: {type(e).__name__}: {str(e)[:200]}"
            stop.set()
            return
        if driven.spent_usd >= plan.spend_cap_usd and driven.spend_cap_at is None:
            driven.spend_cap_at = driven.spent_usd
            stop.set()


async def restart_replica(restart: Restart, driven: Driven, stop: asyncio.Event) -> None:
    """Run the restart step's command `restart.at` seconds from now, the main schedule's
    start, unless the run stops first; record its exit status and how long it ran. A
    command still running `RESTART_WINDOW_S` later is stopped with every process it
    started, so the run still ends and writes its report."""
    try:
        await asyncio.wait_for(stop.wait(), restart.at)
        return
    except TimeoutError:
        pass
    t = time.perf_counter()
    # A process group of its own, which the stop ends whole.
    proc = await asyncio.create_subprocess_shell(
        hook_shell(restart.command, restart.replica), start_new_session=True
    )
    try:
        driven.restart_exit = await asyncio.wait_for(proc.wait(), RESTART_WINDOW_S)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        driven.restart_stopped = True
    driven.restart_s = time.perf_counter() - t


async def drive(
    run: LoadRun,
    plan: Plan,
    consumers: Consumers,
    rng: random.Random,
    stop: asyncio.Event | None = None,
) -> Driven:
    """The main schedule, the peak namespace's searches and the back-fill (on the `sync`
    client), started together, each with at most `plan.max_in_flight` sends in flight,
    and the spend poller and the restart step beside them, until the schedule ends or
    `stop` is set. The schedule's and the peak's bodies are drawn before the start and
    the back-fill's in threads, so drawing one delays no send."""
    parts = plan.parts
    span = parts[-1].end
    every = schedule([(s.seconds, s.rate) for s in parts])
    built = {e.name for e in plan.entries}
    main = [
        (t, MIX[k])
        for t, k in zip(every, slots(MIX, len(every), rng), strict=True)
        if MIX[k].name in built
    ]
    bodies = [entry.body(run, rng) for _t, entry in main]
    peak_times = schedule([(span, plan.peak_rate)])
    peak_bodies = [_search(NS_PEAK, ds.query_text(rng)) for _ in peak_times]
    driven = Driven(started=time.time())
    stop = stop if stop is not None else asyncio.Event()
    done = asyncio.Event()

    async def send_main(i: int) -> None:
        due, entry = main[i]
        segment = segment_at(parts, due)
        t = time.perf_counter()
        try:
            outcome, held = await consumers.send(entry.consumer, entry.op, bodies[i], i)
        except httpx.HTTPError as e:
            outcome, held = type(e).__name__, None
        ms = (time.perf_counter() - t) * 1000
        run_id, bound = "", False
        if entry.op == "assistant.ask" and held is not None:
            run_id = str(answer_of(held).get("run_id") or "") if outcome == "ok" else ""
            bound = outcome != "ok" and bound_refusal(held)
        # An answer is parsed for its skipped namespaces only in the restart's window.
        restart = plan.restart
        cold = bool(
            restart and restart.window(due) and entry.group == "search" and outcome == "ok"
        ) and named_cold(held)
        driven.calls.append(
            Call(entry.name, entry.consumer, segment, outcome, ms, run_id, bound, due, cold)
        )

    async def send_peak(i: int) -> None:
        t = time.perf_counter()
        try:
            outcome, _held = await consumers.send("peak", "search.query", peak_bodies[i], i)
        except httpx.HTTPError as e:
            outcome = type(e).__name__
        driven.calls.append(Call("peak", "peak", "peak", outcome, (time.perf_counter() - t) * 1000))

    def wrote(outcome: str, ms: float) -> None:
        driven.calls.append(Call("backfill", "sync", "backfill", outcome, ms))

    cap = plan.max_in_flight
    poller = asyncio.create_task(poll_spend(run, plan, driven, stop, done))
    restarting = (
        asyncio.create_task(restart_replica(plan.restart, driven, stop)) if plan.restart else None
    )
    try:
        loops = await asyncio.gather(
            open_loop_at([t for t, _e in main], cap, send_main, span_s=span, stop=stop),
            open_loop_at(peak_times, cap, send_peak, span_s=span, stop=stop),
            ds.backfill_writer(
                consumers.clients["sync"],
                rng,
                plan.backfill_docs_per_s,
                span,
                batch=BACKFILL_BATCH,
                answered=wrote,
                stop=stop,
                max_in_flight=cap,
            ),
        )
    finally:
        done.set()
        await poller
        if restarting is not None:
            # A step whose time the schedule did not reach does not run after it.
            stop.set()
            await restarting
    driven.ended = time.time()
    driven.loops = dict(zip(("main", "peak", "backfill"), loops, strict=True))
    return driven


# --- verdicts -----------------------------------------------------------------------------


def _ms(values: Sequence[float], q: float) -> float:
    return round(_pct(list(values), q), 1)


@dataclass(frozen=True)
class EntryReport:
    """An entry's row: its calls and answers, its latency over the sustained segments'
    answered calls, every outcome, and its verdict."""

    name: str
    op: str
    consumer: str
    calls: int
    ok: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    outcomes: dict[str, int]
    verdict: str
    reason: str


def judge_entry(entry: MixEntry, calls: Sequence[Call], withheld: str = "") -> EntryReport:
    """The entry's row. Each bar is judged by `bar_verdict` on the answered calls of the
    sustained segments, and the worst is the row's; more than `ERROR_SHARE` of its calls
    failing other than by a 429 fails it. `withheld` (the entry is not built) withholds
    it."""
    ok = [c.ms for c in calls if c.outcome == "ok" and c.segment == SUSTAINED]
    errors = sum(is_error(c.outcome) for c in calls)
    judged = [bar_verdict(ok, q, bar) for q, bar in entry.bars]
    if calls and errors > ERROR_SHARE * len(calls):
        judged.append(("fail", f"errors {errors / len(calls):.1%}"))
    if not calls:
        judged.append(("withheld", "no call was sent"))
    if withheld:
        judged = [("withheld", withheld)]
    verdict = worst(v for v, _r in judged)
    return EntryReport(
        entry.name,
        entry.op,
        entry.consumer,
        len(calls),
        sum(c.outcome == "ok" for c in calls),
        _ms(ok, 0.50),
        _ms(ok, 0.95),
        _ms(ok, 0.99),
        dict(Counter(c.outcome for c in calls)),
        verdict,
        "; ".join(r for v, r in judged if v == verdict) or "every bar holds",
    )


def _row(verdict: Verdict, reason: str, **figures: Any) -> dict[str, Any]:
    return {"verdict": verdict, "reason": reason, **figures}


def rate_row(parts: Sequence[Segment], loops: dict[str, LoopResult]) -> dict[str, Any]:
    """Each segment's and side stream's start, seconds, scheduled and achieved rates,
    dispatch lag and skipped sends; a segment more than 5% below its schedule withholds
    the run."""
    measured = [(s.name, s.start, loops["main"].window(s.start, s.end)) for s in parts]
    measured += [(name, 0.0, loops[name]) for name in ("peak", "backfill") if name in loops]
    shown, short = [], []
    for name, start, r in measured:
        why = rate_shortfall(r)
        shown.append(
            {
                "segment": name,
                "start": start,
                "seconds": r.span_s,
                "scheduled_rate": round(r.scheduled_rate, 3),
                "achieved_rate": round(r.achieved_rate, 3),
                "lag_p99_ms": round(r.lag_p99_ms, 1),
                "skipped": r.skipped,
                "shortfall": why,
            }
        )
        if why:
            short.append(f"{name} {start:g}-{start + r.span_s:g} s: {why}")
    if short:
        return _row("withheld", "; ".join(short), segments=shown)
    return _row("pass", "every segment started its sends on schedule", segments=shown)


def refusals_row(calls: Sequence[Call]) -> dict[str, Any]:
    """429s by tier and consumer class over every stream: any one fails the row."""
    by: dict[str, Counter[str]] = defaultdict(Counter)
    for c in calls:
        if c.outcome.startswith("429:"):
            by[c.outcome.removeprefix("429:")][c.consumer] += 1
    total = sum(sum(n.values()) for n in by.values())
    tiers = {tier: dict(n) for tier, n in sorted(by.items())}
    if total:
        return _row("fail", f"{total} requests were refused with a 429", by_tier=tiers)
    return _row("pass", "no request was refused with a 429", by_tier=tiers)


def answers_row(
    calls: Sequence[Call], tokens: dict[str, int], logged_refusals: int, built: bool
) -> dict[str, Any]:
    """Tokens per answer at p50, p95 and p99 over the replayed answers' runs, and the
    answers refused for a token budget or context bound, counted from the answers and
    from the event ledger: any one fails the row."""
    asked = [c for c in calls if c.entry == "assistant.ask"]
    answered: list[float] = sorted(tokens.values())
    refused = sum(c.bound for c in asked)
    figures = {
        "replayed": len(asked),
        "answered": len(answered),
        "tokens_p50": _pct(answered, 0.50),
        "tokens_p95": _pct(answered, 0.95),
        "tokens_p99": _pct(answered, 0.99),
        "bound_refusals": {"answers": refused, "events": logged_refusals},
    }
    if not built:
        return _row("withheld", "assistant.ask is not built", **figures)
    if refused or logged_refusals:
        n = max(refused, logged_refusals)
        return _row("fail", f"{n} answers were refused for a token bound", **figures)
    if not answered:
        return _row("withheld", "no replayed answer recorded its tokens", **figures)
    return _row("pass", "no replayed answer was refused for a token bound", **figures)


def group_row(name: RunRow, reports: Sequence[EntryReport]) -> dict[str, Any]:
    """The worst verdict of the entries that count toward `name`, naming them."""
    rows = [r for r in reports if MIX_BY_NAME[r.name].row == name]
    verdict = worst(r.verdict for r in rows)
    named = [f"{r.name}: {r.reason}" for r in rows if r.verdict == verdict]
    return _row(verdict, "; ".join(named), entries=[r.name for r in rows])


def restart_row(restart: Restart, driven: Driven) -> dict[str, Any]:
    """The restart step's row: the searches the main schedule started in the
    `RESTART_WINDOW_S` from the restart, their p95 judged against `RESTART_P95_MS` by
    `bar_verdict`, and the share whose answer names a namespace `cold`. More than
    `ERROR_SHARE` of them failing other than by a 429 fails it; a command that failed,
    that ran past the window or that the run stopped before withholds it."""
    figures: dict[str, Any] = {"replica": restart.replica, "at_s": restart.at}
    if driven.restart_exit is None and not driven.restart_stopped:
        return _row("withheld", "the run stopped before the restart", **figures)
    figures["command_s"] = round(driven.restart_s, 1)
    if driven.restart_stopped:
        reason = f"the restart command ran past {RESTART_WINDOW_S:g} s and was stopped"
        return _row("withheld", reason, **figures)
    if driven.restart_exit:
        return _row("withheld", f"the restart command exited {driven.restart_exit}", **figures)
    searches = [
        c
        for c in driven.calls
        if c.entry in MIX_BY_NAME
        and MIX_BY_NAME[c.entry].group == "search"
        and restart.window(c.due)
    ]
    ok = [c.ms for c in searches if c.outcome == "ok"]
    judged = bar_verdict(ok, 0.95, RESTART_P95_MS)
    verdict, reason = worst([judged[0]]), judged[1]
    errors = sum(is_error(c.outcome) for c in searches)
    if searches and errors > ERROR_SHARE * len(searches):
        verdict, reason = "fail", f"errors {errors / len(searches):.1%}"
    cold = sum(c.cold for c in searches)
    figures |= {
        "calls": len(searches),
        "ok": len(ok),
        "p95_ms": _ms(ok, 0.95),
        "cold_share": round(cold / len(ok), 3) if ok else None,
    }
    return _row(verdict, reason, **figures)


def answer_tokens(ch: Any, run_ids: Sequence[str]) -> tuple[dict[str, int], int]:
    """Each replayed answer's run's tokens, and the event ledger's refusals for a token
    bound among those runs."""
    if not run_ids:
        return {}, 0
    rows = ch.query(
        "SELECT run_id, sum(input_tokens) + sum(output_tokens) AS tokens, "
        "countIf(lower(error_code) IN {bounds:Array(String)}) AS bound_refusals "
        "FROM loom.agent_events WHERE org = {org:String} AND run_id IN {runs:Array(String)} "
        "GROUP BY run_id",
        parameters={"org": ds.ORG, "runs": list(run_ids), "bounds": list(BOUND_REFUSALS)},
    ).result_rows
    return {str(r[0]): int(r[1]) for r in rows}, sum(int(r[2]) for r in rows)


def stream_report(calls: Sequence[Call]) -> dict[str, Any]:
    """A side stream's or a burst's calls, answers, latency and outcomes, with no bar."""
    ok = [c.ms for c in calls if c.outcome == "ok"]
    return {
        "calls": len(calls),
        "ok": len(ok),
        "p50_ms": _ms(ok, 0.50),
        "p95_ms": _ms(ok, 0.95),
        "p99_ms": _ms(ok, 0.99),
        "outcomes": dict(Counter(c.outcome for c in calls)),
    }


def judge(
    plan: Plan,
    driven: Driven,
    unbuilt: dict[str, str],
    tokens: dict[str, int],
    logged_refusals: int,
    keep: Callable[[str, Any], None],
) -> Verdict:
    """Every row, each passed to `keep` once judged, then the run's verdict, the worst
    row's. A rate shortfall, the spend cap or an unread spend makes no row evidence: every
    row is withheld with it."""
    calls = driven.calls
    by_entry: dict[str, list[Call]] = defaultdict(list)
    for c in calls:
        by_entry[c.entry].append(c)
    reports = [judge_entry(e, by_entry[e.name], unbuilt.get(e.name, "")) for e in MIX]
    rows: dict[str, dict[str, Any]] = {
        "rate": rate_row(plan.parts, driven.loops),
        "refusals": refusals_row(calls),
        "answers": answers_row(calls, tokens, logged_refusals, "assistant.ask" not in unbuilt),
        **{name: group_row(name, reports) for name in GROUP_ROWS},
    }
    if plan.restart:
        rows["restart"] = restart_row(plan.restart, driven)
    withheld_by = []
    if driven.spend_cap_at is not None:
        withheld_by.append(f"spend cap reached at ${driven.spend_cap_at:.2f}")
    if driven.spend_unread:
        withheld_by.append(driven.spend_unread)
    if rows["rate"]["verdict"] == "withheld":
        withheld_by.append(rows["rate"]["reason"])
    judged = {f"entries.{r.name}": asdict(r) for r in reports}
    judged.update({f"rows.{name}": row for name, row in rows.items()})
    for path, row in judged.items():
        if withheld_by:
            row.update(verdict="withheld", reason="; ".join(withheld_by))
        keep(path, row)
    for burst in sorted({s.name for s in plan.parts if s.name != SUSTAINED}):
        keep(f"bursts.{burst}", stream_report([c for c in calls if c.segment == burst]))
    for side in STREAM_OPS:
        keep(f"streams.{side}", stream_report(by_entry[side]))
    if unbuilt:
        withheld_by.append(f"not built: {', '.join(sorted(unbuilt))}")
    run = worst(row["verdict"] for row in judged.values())
    keep("verdict", {"verdict": run, "reasons": withheld_by})
    return run


def withhold_all(reason: str, keep: Callable[[str, Any], None]) -> Verdict:
    """Every entry and run row withheld with `reason`, nothing measured."""
    for e in MIX:
        keep(f"entries.{e.name}", _row("withheld", reason, op=e.op, consumer=e.consumer))
    for name in RUN_ROWS:
        keep(f"rows.{name}", _row("withheld", reason))
    keep("verdict", {"verdict": "withheld", "reasons": [reason]})
    return "withheld"


# --- setup --------------------------------------------------------------------------------


def read_tokens(path: Path) -> dict[str, str]:
    """`--tokens`: one bearer token per consumer class and the admin's."""
    try:
        tokens = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a tokens file: {e}") from e
    if not isinstance(tokens, dict):
        raise SetupRefused(f"{path} is not a JSON object of tokens")
    missing = [k for k in TOKEN_KEYS if not isinstance(tokens.get(k), str) or not tokens[k]]
    if missing:
        raise SetupRefused(f"{path} names no token for {', '.join(missing)}")
    return {k: tokens[k] for k in TOKEN_KEYS}


@dataclass(frozen=True)
class LimitRow:
    """One `--limits` row: an override of the org's or a bench namespace's bucket."""

    scope: str  # "org", or the name of the bench namespace a role names
    op_class: str
    capacity: float
    rate: float

    def key(self) -> dict[str, str]:
        return {"org": ds.ORG} if self.scope == "org" else {"namespace": self.scope}


def read_limits(path: Path) -> list[LimitRow]:
    """`--limits`: a JSON list of `{scope, op_class, capacity, rate}`, `scope` either
    `org` or `namespace:<role>` with a role of `LIMIT_ROLES`."""
    try:
        rows = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a limits file: {e}") from e
    out: list[LimitRow] = []
    for row in rows if isinstance(rows, list) else [rows]:
        try:
            scope = str(row["scope"])
            role = scope.removeprefix("namespace:")
            if scope != "org" and (role == scope or role not in LIMIT_ROLES):
                raise ValueError(
                    f"scope {scope!r} is not org or namespace:<{'|'.join(LIMIT_ROLES)}>"
                )
            out.append(
                LimitRow(
                    "org" if scope == "org" else LIMIT_ROLES[role],
                    str(row["op_class"]),
                    float(row["capacity"]),
                    float(row["rate"]),
                )
            )
        except (KeyError, TypeError, ValueError) as e:
            raise SetupRefused(f"{path}: {row!r} is not a limits row: {e}") from e
    return out


def read_questions(path: Path | None, rng: random.Random, n: int = 200) -> list[dict[str, Any]]:
    """`--questions` (JSONL of `{question, history?}`), or `n` built from the corpus's
    query words."""
    if path is None:
        return [
            {"question": f"What do the documents say about {ds.query_text(rng, 3)}?"}
            for _ in range(n)
        ]
    try:
        lines = path.read_text().splitlines()
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path} is not a questions file: {e}") from e
    out = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            q = json.loads(line)
        except ValueError as e:
            raise SetupRefused(f"{path}:{lineno} is not JSON: {e}") from e
        if not isinstance(q, dict) or not isinstance(q.get("question"), str):
            raise SetupRefused(f"{path}:{lineno}: {line[:80]!r} is not {{question, history?}}")
        out.append({k: q[k] for k in ("question", "history") if k in q})
    if not out:
        raise SetupRefused(f"{path} holds no question")
    return out


def check_tokens(base_url: str, headers: dict[str, dict[str, str]]) -> None:
    """Each consumer class's token answers `knowledge.list` on each namespace it reads."""
    with httpx.Client(base_url=base_url, timeout=60) as http:
        for consumer in CONSUMERS:
            for ns in CLASS_NAMESPACES[consumer]:
                r = http.post(
                    "/v1/knowledge.list",
                    json={"org": ds.ORG, "namespace": ns, "limit": 1},
                    headers=headers[consumer],
                )
                if r.status_code != 200:
                    raise SetupRefused(
                        f"the {consumer} token answered {r.status_code} on knowledge.list in "
                        f"{ns}: {r.text[:200]}"
                    )


def apply_limits(
    base_url: str, admin: dict[str, str], rows: Sequence[LimitRow], applied: list[LimitRow]
) -> None:
    """Install each row through `admin/ratelimit.set`, appending it to `applied` once set,
    so that the caller clears exactly those."""
    with httpx.Client(base_url=base_url, timeout=60, headers=admin) as http:
        for row in rows:
            body = {**row.key(), "op_class": row.op_class, "capacity": row.capacity}
            r = http.post("/v1/admin/ratelimit.set", json={**body, "rate": row.rate})
            if r.status_code != 200:
                raise SetupRefused(f"ratelimit.set {body} answered {r.status_code}: {r.text[:200]}")
            applied.append(row)


def clear_limits(base_url: str, admin: dict[str, str], applied: Sequence[LimitRow]) -> None:
    """Clear exactly the overrides the run set; a key left set is printed."""
    with httpx.Client(base_url=base_url, timeout=60, headers=admin) as http:
        for row in applied:
            body = {**row.key(), "op_class": row.op_class, "clear": True}
            try:
                r = http.post("/v1/admin/ratelimit.set", json=body)
                left = "" if r.status_code == 200 else f"{r.status_code}: {r.text[:200]}"
            except httpx.HTTPError as e:
                left = type(e).__name__
            if left:
                print(f"the override {body} is still set ({left}): clear it by hand", flush=True)


def limits_record(applied: Sequence[LimitRow]) -> Any:
    """What the report says of the limits: `defaults`, or the overrides beside the
    defaults of the op classes they name."""
    from server.core.ratelimit import DEFAULT_LIMITS, DEFAULT_ORG_LIMITS

    if not applied:
        return "defaults"

    def limit(table: dict[str, Any], op_class: str) -> dict[str, float]:
        d = table.get(op_class, table["default"])
        return {"capacity": d.capacity, "rate": d.rate}

    classes = sorted({r.op_class for r in applied})
    return {
        "overrides": [asdict(r) for r in applied],
        "namespace_defaults": {c: limit(DEFAULT_LIMITS, c) for c in classes},
        "org_defaults": {c: limit(DEFAULT_ORG_LIMITS, c) for c in classes},
    }


def mirror_reader(
    run: LoadRun, mirror_rows: int, spec: cf.CorpusSpec | None = None
) -> tuple[Any, cf.Reader] | str:
    """The grouped mirror the permissioned search reads, installed unless an earlier run
    left it, and its reader of a tenth, whose directory row and the mirror's listing are
    written: or why the mirror cannot be served. The mirror holds the rows of `spec`, a
    staged corpus of the server's model, or by default the permissioned leg's generated
    corpus. The listing is written here, before the probe, since `Listing` refreshes it
    in a thread of its own that the probe would race: a mirror with no listing, or one
    older than the server's stale bound, admits no reader."""
    from bench.documents_scale_remedy import (
        install_mirror,
        refresh_listing,
        served_store,
        with_server_client,
        write_principals,
    )

    if refused := served_store(run.docs.base_url, run.docs.env):
        return refused
    if spec is None:
        # The permissioned leg's own generated corpus, so a mirror it left is read as it is.
        spec = cf.random_corpus(EMBED_MODEL, EMBED_DIM, mirror_rows, ds.Permissioned().queries)
        cf.stage(run.docs.ch, spec)
    run.corpus = spec
    mirror = install_mirror(run.docs.ch, MIRROR_KIND, mirror_rows, spec)
    reader = next(r for r in cf.layout(MIRROR_KIND)[1] if r.name == MIRROR_READER)
    write_principals(run.docs.ch, mirror, [reader])
    with_server_client(lambda server: refresh_listing(server, mirror, [reader]))
    return mirror, reader


def _print_row(name: str, row: dict[str, Any]) -> None:
    figures = ""
    if "p95_ms" in row:
        figures = f" ({row['ok']}/{row['calls']} answered, p95 {row['p95_ms']} ms)"
    print(f"{name}: {row['verdict']}{figures} — {row['reason']}", flush=True)


def run_load(args: argparse.Namespace) -> int:
    """The `load-mix` leg, from its parsed arguments: the exit status."""
    requested = check_arms(args)
    if args.dry_run:
        return dry_run(args, requested)
    env = harness_env(args.env)
    base_url = args.base_url or env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SetupRefused("no server: pass --base-url or set LOOM_BASE_URL")
    tokens = read_tokens(args.tokens)
    limits = read_limits(args.limits) if args.limits else []
    rng = random.Random(args.seed)
    questions = read_questions(args.questions, rng)
    parts = tuple(
        segments(args.sustain_s, args.bursts, args.burst_s, args.search_rate, args.burst_rate)
    )
    if short := short_schedule(parts, args.search_rate):
        raise SetupRefused(short)
    restart = restart_step(args)
    shape = ds.SIZES[args.size]
    out = args.out or f"bench/out/documents_scale/load-mix-{shape.name}.json"
    result: dict[str, Any] = {"size": shape.name, "server": ds.free_server(base_url)}
    result["host"] = {"cores": os.cpu_count(), "load_1m": round(os.getloadavg()[0], 1)}

    def keep(path: str, value: Any) -> None:
        place(result, path, value)
        _save(out, result)
        if isinstance(value, dict) and "verdict" in value and "reason" in value:
            _print_row(path, value)

    if not ds.auth_on(base_url):
        withhold_all(AUTH_OFF, keep)
        return 3
    ch = ch_client(env)
    ds.own_document_stores(ch)
    result["load"] = ds.ensure_loaded(ch, shape) or {}
    headers = {k: {"Authorization": f"Bearer {t}"} for k, t in tokens.items()}
    docs = ds.Run(
        base_url,
        env,
        ch,
        shape,
        args.sustain_s,
        rng,
        result["load"],
        ds.Tokens(ops=headers["bot"], admin=headers["admin"]),
    )
    run = LoadRun(docs, headers, questions)
    plan = run.plan = Plan(
        parts,
        MIX,
        args.peak_rate,
        args.backfill_docs_per_hour / 3600,
        args.spend_cap_usd,
        args.max_in_flight,
        restart,
    )
    check_tokens(base_url, headers)
    ds.serves_loaded_store(base_url, headers["bot"])
    mirrored = run.mirrored = mirror_reader(run, args.mirror_rows)
    applied: list[LimitRow] = []
    with ExitStack() as stack:
        # Served for the run's length: the identity provider the deployment signs the
        # arms' people in through, and what the arms that share a setup serve.
        run.idp = stack.enter_context(arms.serving_idp(args, wanted=bool(requested)))
        served = {s.name: stack.enter_context(s.serve(run, args)) for s in shared_of(requested)}
        try:
            apply_limits(base_url, headers["admin"], limits, applied)
            result["limits"] = limits_record(applied)
            verdict = asyncio.run(_measured(run, plan, mirrored, keep, args, requested, served))
        finally:
            clear_limits(base_url, headers["admin"], applied)
    print(f"load-mix --size {shape.name}: {verdict}; wrote {out}")
    return {"pass": 0, "withheld": 3}.get(verdict, 1)


def check_arms(args: argparse.Namespace) -> list[str]:
    """The requested arms in order, once each; an unknown arm, `per-item` on a deployment
    of the Postgres authority, or a source arm without a readable `--upstream-cert` and
    `--upstream-key` or with an `--upstream-bind` that is no address (`bind_address`),
    refuses the setup before any call."""
    requested = list(dict.fromkeys(args.arms))
    if unknown := [n for n in requested if n not in ARMS]:
        raise SetupRefused(f"no such arm: {', '.join(unknown)}; the arms are {', '.join(ARMS)}")
    if dpi.NAME in requested and (why := dpi.authority_refusal()):
        raise SetupRefused(why)
    if sourced := ", ".join(n for n in requested if ARMS[n].shared is dso.OBSERVED):
        for flag in ("upstream_cert", "upstream_key"):
            path = getattr(args, flag)
            if not path or not Path(path).is_file() or not os.access(path, os.R_OK):
                raise SetupRefused(
                    f"--{flag.replace('_', '-')} must name a readable file for the arms {sourced}"
                )
        try:
            bind_address(args.upstream_bind)
        except ValueError as e:
            raise SetupRefused(f"--upstream-bind for the arms {sourced}: {e}") from None
    return requested


def shared_of(requested: Sequence[str]) -> list[arms.Shared]:
    """The setups the requested arms share, once each, in the order the arms name them."""
    out: list[arms.Shared] = []
    for name in requested:
        shared = ARMS[name].shared
        if shared is not None and shared not in out:
            out.append(shared)
    return out


def dry_run(args: argparse.Namespace, requested: Sequence[str]) -> int:
    """The run's order, its checks and each requested arm's wall time, calling nothing."""
    print(
        f"1. parse checks: arms {', '.join(requested) or 'none'} known; upstream files "
        "readable; --upstream-bind is host:port; the per-item arm on the ClickHouse authority"
    )
    if requested:
        print(
            f"2. checks, writing nothing: the identity provider on {args.idp_host}:"
            f"{args.idp_port}; people sign in through it"
        )
        for shared in shared_of(requested):
            print(f"   {shared.name}: {shared.describe(args)}")
        for name in requested:
            print(f"   {name}: its own checks")
    else:
        print("2. checks: none (no arm)")
    print(f"3. the base schedule: {args.sustain_s:g} s")
    seen: set[str] = set()
    for k, name in enumerate(requested, 4):
        arm = ARMS[name]
        setup = ""
        if arm.shared is not None and arm.shared.name not in seen:
            seen.add(arm.shared.name)
            setup = f", after the {arm.shared.name} setup with no mix running"
        print(f"{k}. arm {name}: {arms.wall(arm.wall_s(args))} under the mix{setup}")
    return 0


async def preflight_arms(
    run: LoadRun,
    args: argparse.Namespace,
    requested: Sequence[str],
    served: Mapping[str, str],
) -> dict[str, str]:
    """Why each requested arm cannot run, writing nothing: the people's checks, then the
    checks its setup shares with others (run once), then its own."""
    if not requested:
        return {}
    people = await arms.people_preflight(run)
    shared_why: dict[str, str | None] = {}
    out: dict[str, str] = {}
    for name in requested:
        arm = ARMS[name]
        why = people
        if not why and arm.shared is not None:
            key = arm.shared.name
            if key not in shared_why:
                shared_why[key] = served.get(key) or await arm.shared.preflight(run, args)
            why = shared_why[key]
        why = why or await arm.preflight(run, args)
        if why:
            out[name] = why
            print(f"arms.{name}: withheld before the base schedule — {why}", flush=True)
    return out


async def measure_arms(
    run: LoadRun,
    args: argparse.Namespace,
    requested: Sequence[str],
    withheld: Mapping[str, str],
    keep: Callable[[str, Any], None],
) -> dict[str, dict[str, Any]]:
    """Each requested arm's row, in order, kept at `arms.<name>`: a withheld one's
    reason, else its measure, after its shared setup has run once. A setup that raises
    withholds its arms and a measure that raises leaves its arm unresolved, each naming
    the error, so the run still reports every arm. Then each setup that ran is torn down
    when the run asks for it (`Shared.teardown_wanted`)."""
    rows: dict[str, dict[str, Any]] = {}
    set_up: dict[str, str | None] = {}
    assert run.plan is not None
    for name in requested:
        arm = ARMS[name]
        why = withheld.get(name)
        if not why and run.spent_usd >= run.plan.spend_cap_usd:
            row = arms.ArmResult(unresolved=[f"spend cap reached at ${run.spent_usd:.2f}"]).row()
        else:
            if not why and arm.shared is not None:
                if arm.shared.name not in set_up:
                    print(f"{arm.shared.name} setup, with no mix running", flush=True)
                    set_up[arm.shared.name] = await _setup_of(arm.shared, run, args)
                why = set_up[arm.shared.name]
            row = arms.withheld_row(why) if why else await _measure_of(arm, run, args)
        rows[name] = row
        keep(f"arms.{name}", row)
    for shared in shared_of(requested):
        if shared.name in set_up and shared.teardown_wanted(args):
            try:
                torn = await shared.teardown(run, args)
            except Exception as e:  # noqa: BLE001 — a failed teardown must not lose the report
                torn = {"error": f"{type(e).__name__}: {e}"}
            keep(f"teardown.{shared.name}", torn)
    return rows


async def _setup_of(shared: arms.Shared, run: LoadRun, args: argparse.Namespace) -> str | None:
    """`shared`'s setup: why its arms cannot run, an error it raised among the reasons."""
    try:
        return await shared.setup(run, args)
    except Exception as e:  # noqa: BLE001 — one setup must not lose the run's report
        return f"the {shared.name} setup raised {type(e).__name__}: {e}"


async def _measure_of(arm: arms.Arm, run: LoadRun, args: argparse.Namespace) -> dict[str, Any]:
    """`arm`'s row, or an unresolved one naming the error its measure raised."""
    try:
        return await arm.measure(run, args)
    except Exception as e:  # noqa: BLE001 — one arm must not lose the run's report
        return arms.ArmResult(unresolved=[f"the arm raised {type(e).__name__}: {e}"]).row()


async def _measured(
    run: LoadRun,
    plan: Plan,
    mirrored: tuple[Any, cf.Reader] | str,
    keep: Callable[[str, Any], None],
    args: argparse.Namespace,
    requested: Sequence[str],
    served: Mapping[str, str],
) -> Verdict:
    """The requested arms' checks, the base schedule, then the arms: the run's verdict,
    the worst of every row and arm."""
    base: dict[str, Any] = {}

    def kept(path: str, value: Any) -> None:
        if path == "spend":
            run.spent_usd = float(value["usd"])
        if path == "verdict":
            base.update(value)
        keep(path, value)

    withheld = await preflight_arms(run, args, requested, served)
    verdict = await _measure(run, plan, mirrored, kept)
    rows = await measure_arms(run, args, requested, withheld, keep)
    if not rows:
        return verdict
    verdict = worst([verdict, *(r["verdict"] for r in rows.values())])
    reasons = list(base.get("reasons") or [])
    reasons += [f"arms.{n}: {r['reason']}" for n, r in rows.items() if r["verdict"] != "pass"]
    keep("verdict", {"verdict": verdict, "reasons": reasons})
    return verdict


def place(result: dict[str, Any], path: str, value: Any) -> None:
    """`value` at `path` of the report: `section.name`, or a section of its own."""
    section, _, name = path.partition(".")
    if name:
        result.setdefault(section, {})[name] = value
    else:
        result[section] = value


def cut_short(plan: Plan, driven: Driven, seconds: float) -> Plan:
    """`plan` as far as its first `seconds`, the part a schedule stopped then ran, with
    `driven`'s loops read as far as that too (`LoopResult.window`), so the sends the stop
    left unstarted count as no shortfall; `plan` unchanged when it ended before."""
    if not 0 < seconds < plan.parts[-1].end:
        return plan
    driven.loops = {name: loop.window(0.0, seconds) for name, loop in driven.loops.items()}
    parts = tuple(
        replace(s, seconds=min(s.seconds, seconds - s.start))
        for s in plan.parts
        if s.start < seconds
    )
    return replace(plan, parts=parts)


def in_flight_median(calls: Sequence[Call], span_s: float) -> int:
    """The median, over each second of the main schedule's `span_s`, of its calls in
    flight then: each from its due time for as long as it took."""
    main = [c for c in calls if c.segment not in ("peak", "backfill")]
    starts = sorted(c.due for c in main)
    ends = sorted(c.due + c.ms / 1000 for c in main)
    counts = [
        bisect.bisect_right(starts, t) - bisect.bisect_right(ends, t)
        for t in range(math.ceil(span_s))
    ]
    return statistics.median_low(counts) if counts else 0


async def run_mix[T](
    run: LoadRun,
    plan: Plan,
    mirrored: tuple[Any, cf.Reader] | str,
    extra: Callable[[], Awaitable[T]],
    *,
    ends_with_extra: bool = False,
) -> tuple[dict[str, Any], T]:
    """The mix at `plan`, probed, driven and judged as `run_load` does, with `extra` (a
    leg's own stream) started beside its schedule: the mix's report and what `extra`
    returned. The leg sizes `plan`'s schedule to its stream, so the stream runs under
    the mix from start to end; with `ends_with_extra` the mix stops when `extra` returns
    and is judged over the part it ran."""
    report: dict[str, Any] = {}
    got: list[T] = []

    async def beside() -> None:
        got.append(await extra())

    await _measure(
        run,
        plan,
        mirrored,
        lambda path, value: place(report, path, value),
        beside,
        ends_with_extra=ends_with_extra,
    )
    return report, got[0]


async def _measure(
    run: LoadRun,
    plan: Plan,
    mirrored: tuple[Any, cf.Reader] | str,
    keep: Callable[[str, Any], None],
    extra: Callable[[], Awaitable[None]] | None = None,
    *,
    ends_with_extra: bool = False,
) -> Verdict:
    """Probe, drive and judge, with the mirror's listing kept fresh throughout and
    `extra` running beside the schedule; with `ends_with_extra`, the schedule stops when
    `extra` returns or raises, and is judged up to then (`cut_short`)."""
    from bench.documents_scale_remedy import Listing

    stop = asyncio.Event()
    ended: list[float] = []

    async def beside() -> None:
        assert extra is not None
        try:
            await extra()
        finally:
            if ends_with_extra and not stop.is_set():
                ended.append(time.time())
                stop.set()

    listing = nullcontext() if isinstance(mirrored, str) else Listing(mirrored[0], [mirrored[1]])
    with listing:
        async with Consumers(run, plan.max_in_flight) as consumers:
            await consumers.open_sessions(MIX)
            unbuilt = await probe(run, consumers, MIX)
            if isinstance(mirrored, str):
                unbuilt["search.permissioned"] = mirrored
            keep("not_built", unbuilt)
            built = tuple(e for e in MIX if e.name not in unbuilt)
            mix = drive(run, replace(plan, entries=built), consumers, run.docs.rng, stop)
            if extra is None:
                driven = await mix
            else:
                driven, _ = await asyncio.gather(mix, beside())
    if ended:
        plan = cut_short(plan, driven, ended[0] - driven.started)
    ch = run.docs.ch
    flush_logs(ch, log="query_log")
    calls_by_op = Counter(
        STREAM_OPS[c.entry] if c.entry in STREAM_OPS else MIX_BY_NAME[c.entry].wire_op
        for c in driven.calls
    )
    keep(
        "statements",
        {
            op: op_reads(ch, op, driven.started, driven.ended, n)
            for op, n in sorted(calls_by_op.items())
        },
    )
    keep("spend", {"usd": round(driven.spent_usd, 2), "cap_usd": plan.spend_cap_usd})
    keep("in_flight_median", in_flight_median(driven.calls, plan.parts[-1].end))
    tokens, logged = answer_tokens(ch, [c.run_id for c in driven.calls if c.run_id])
    return judge(plan, driven, unbuilt, tokens, logged, keep)


def restart_step(args: argparse.Namespace) -> Restart | None:
    """The restart step `--restart-command` asks for, or None. A command with no replica,
    or a restart whose `RESTART_WINDOW_S` ends past `--sustain-s`, refuses the setup."""
    if not args.restart_command:
        return None
    if not args.restart_replica:
        raise SetupRefused("--restart-command needs --restart-replica")
    at = args.restart_at
    if at < 0 or at + RESTART_WINDOW_S > args.sustain_s:
        raise SetupRefused(
            f"the restart at {at:g} s needs {RESTART_WINDOW_S:g} s of --sustain-s "
            f"{args.sustain_s:g} after it"
        )
    return Restart(args.restart_command, args.restart_replica, at)


def _offsets(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


def _names(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--size", choices=tuple(ds.SIZES), required=True)
    p.add_argument(
        "--tokens",
        type=Path,
        required=True,
        help=f"a JSON object of one bearer token each: {', '.join(TOKEN_KEYS)}",
    )
    p.add_argument(
        "--limits",
        type=Path,
        help="a JSON list of {scope: org | namespace:<role>, op_class, capacity, rate} "
        f"overrides set for the run and cleared after it; roles: {', '.join(LIMIT_ROLES)}",
    )
    p.add_argument(
        "--spend-cap-usd",
        type=float,
        required=True,
        help="the provider spend at which no further request starts",
    )
    p.add_argument(
        "--search-rate", type=float, default=SEARCH_RATE, help="searches a second, sustained"
    )
    p.add_argument(
        "--burst-rate", type=float, default=BURST_RATE, help="searches a second in a burst"
    )
    p.add_argument(
        "--sustain-s",
        type=float,
        default=2400,
        help="the main schedule's seconds: by default the shortest, to the minute, whose "
        "sustained segments give every bar enough answered calls to pass at the default rates",
    )
    p.add_argument("--burst-s", type=float, default=60, help="the seconds of each burst")
    p.add_argument(
        "--bursts", type=_offsets, default=[600.0, 1200.0], help="each burst's start offset (s)"
    )
    p.add_argument(
        "--peak-rate",
        type=float,
        default=PEAK_RATE,
        help="searches a second on the peak namespace",
    )
    p.add_argument(
        "--backfill-docs-per-hour",
        type=float,
        default=BACKFILL_DOCS_PER_HOUR,
        help="the back-fill's rate",
    )
    p.add_argument("--questions", type=Path, help="JSONL of {question, history?} to replay")
    p.add_argument(
        "--mirror-rows",
        type=int,
        default=ds.TARGET_ROWS,
        help="rows of the mirror the permissioned search reads",
    )
    p.add_argument(
        "--max-in-flight",
        type=int,
        default=MAX_IN_FLIGHT,
        help="requests in flight in each stream: the main schedule, the peak searches and "
        "the back-fill; a send due while that many run is skipped and counted",
    )
    p.add_argument(
        "--restart-command",
        help="a shell command that restarts one ClickHouse replica, with {replica} for its "
        f"name, and exits 0 once the replica answers again, within {RESTART_WINDOW_S:g} s "
        "or it is stopped; run once at --restart-at",
    )
    p.add_argument("--restart-replica", help="the replica --restart-command restarts")
    p.add_argument(
        "--restart-at",
        type=float,
        default=1500.0,
        help="the seconds into the main schedule the replica restarts at",
    )
    p.add_argument(
        "--arms",
        type=_names,
        default=[],
        help=f"comma-separated arms measured after the base schedule: {', '.join(ARMS)}",
    )
    arms.add_idp_args(p)
    dso.add_args(p)
    dpi.add_args(p)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print the order, the checks and each arm's wall time, and call nothing",
    )
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--env", default=".env")
    p.add_argument("--base-url", help="the server under test; default: LOOM_BASE_URL")
    p.add_argument("--out", help="default: bench/out/documents_scale/load-mix-<size>.json")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run_load(args)
    except SetupRefused as e:
        print(f"setup refused: {e}", file=sys.stderr)
        return 2
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        # A documents-scale helper that refuses the server or the store says why.
        print(f"setup refused: {e.code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
