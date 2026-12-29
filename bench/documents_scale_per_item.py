"""The per-item arm of the documents load test (`documents_scale_load --arms per-item`), which
the class run also runs as its `per-item` leg.

It holds the read bars and the run-read bound with 10% and then 50% of a namespace's memory
and knowledge rows carrying per-item label entries, and over a person's kept rows of 4,096
items:

- `pi-docs` holds `--per-item-rows` chunks of the run's corpus, loaded straight into
  ClickHouse, and `pi-mem` `--per-item-memory-rows` memories, written by the admin token,
  which reads nothing per-item. `pi-src` is a mirrored source of `SRC_ITEMS` items whose
  stored lists name every persona but `outsider`, installed as the remedy harness installs
  its mirror, its listing written before the first read and kept fresh by that harness's
  `Listing` while the arm runs. No upstream serves it.
- Six signed-in people: `writer1`, `writer8` and `writern` read 1, 8 and
  `write_label_max_items` items of `pi-src` in a run and write their share of rows with
  `per_item_outcome: labelled`, so the rows land in each target's derived shadow with
  their entries; `keeper` reads exactly `KEPT_ITEMS` items and writes `KEPT_ROWS` memories
  and documents, each kept for it as too wide; `admitted` is on every list and `outsider`
  on none.
- A phase brings the per-item share to 10% (b / 9 rows over a base of b) and then 50% (b
  rows), written additively: each writer writes a third, its memories through
  `memory.bulk_set` and `WRITER_DOCS` documents through `knowledge.bulk_add`. The rest of
  its documents are loaded with the label columns of what the server stored for it
  (`label_values`): each is a copy of the base document of its number, the same corpus
  text and vectors, with a canary added. A writer that stores less than its share leaves
  the phase unresolved. A rerun writes each row an earlier run left out (`PerItem.missing`).
- In each phase, beside the load mix, `admitted` and `outsider` read both namespaces for
  `READ_S` seconds (search, list and by-id reads, each held to the read bars), and
  `admitted`'s searches inside its run are paired with the same searches outside one,
  held to the run-read bound. `admitted` must be served the per-item rows; `outsider`
  must be served none and count none, against a baseline of its counts taken before any
  per-item row is written. After the last phase `keeper` reads its kept rows the same way.

Every per-item row carries a canary, so a leak can be searched for. The arm needs the
ClickHouse authority (`authority_refusal`): the mirror's rows are loaded into ClickHouse
directly, which the Postgres authority does not read them from.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import random
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench.documents_scale_arms import (
    KNOWLEDGE_P95_MS,
    KNOWLEDGE_P99_MS,
    RUN_HEADER,
    Arm,
    ArmResult,
    ArmRun,
    Paired,
    People,
    PeopleRefused,
    bench_people,
    call_misses,
    client,
    paired_delta,
    run_read_miss,
)
from bench.scale_load import (
    _free_gb,
    _pct,
    answer_of,
    call_outcome,
    is_error,
    open_loop_at,
    unbuilt,
)
from server.core.naming import shadow_of

NAME: Final = "per-item"  # the arm's name, and its key in `ArmRun.held`
DOCS_NS: Final = "pi-docs"
MEM_NS: Final = "pi-mem"
SRC_NS: Final = "pi-src"
SRC_ITEMS: Final = 4_200  # items of the source: more than `KEPT_ITEMS`
SHARES: Final = (0.1, 0.5)
KEPT_ITEMS: Final = 4_096  # the most items `kept_label_max_items` admits
KEPT_ROWS: Final = 500  # kept rows of each plane
READ_RATE: Final = 2.0  # calls a second of each reader
READ_S: Final = 300
PAIRS: Final = 500
PAIR_RATE: Final = 1.0  # calls a second of the paired stream, both sides together
WRITER_DOCS: Final = 100  # documents each writer writes through the server: the rest are copies
BATCH: Final = 100  # entries a bulk call sends
FETCH_ITEMS: Final = 20  # items a `knowledge.get` reads: `knowledge_fetch_max_items`' default
CONCURRENCY: Final = 8  # seeding calls in flight at once
REJECTED: Final = (429, 503)  # refusals of a call the server did not process
ATTEMPTS: Final = 5  # a call answered one of `REJECTED` is sent again after its Retry-After
RETRY_S: Final = 2.0  # the wait before a call is sent again, when no Retry-After names one
DISK_SLACK: Final = 1.2  # free disk the run needs, over its projected growth
SEEDED_SAMPLE: Final = 200  # stored per-item ids a by-id read draws from
PAGE: Final = 50
DEFAULT_ROWS: Final = 1_000_000
DEFAULT_MEMORY_ROWS: Final = 100_000
BASELINE_FILE: Final = "per_item_baseline.json"
OUT_DIR: Final = "bench/out/documents_scale"
CANARY: Final = "pi-canary-"
AGENT: Final = "bench-agent"
WRITE_MAX: Final = "write_label_max_items"
KEPT_MAX: Final = "kept_label_max_items"
REFRESH: Final = "runtime_overrides_refresh_seconds"
OUTCOME: Final = "per_item_outcome"
TOO_WIDE: Final = "per_item_label_too_wide"
OVER_LIMIT: Final = "per_item_label_over_limit"
AUTHORITY_REFUSAL: Final = "the per-item leg needs the ClickHouse authority"
# Addresses: base rows, each writer's per-item rows, and the keeper's kept rows.
BASE: Final = "base/"
PER_ITEM: Final = "per-item/"
KEPT: Final = "kept/"
WRITERS: Final = ("writer1", "writer8", "writern")
KEEPER: Final = "keeper"
ADMITTED: Final = "admitted"
OUTSIDER: Final = "outsider"
LISTED: Final = (*WRITERS, KEEPER, ADMITTED)  # the personas `pi-src`'s lists name
KINDS: Final = (
    "memory.search",
    "memory.list",
    "memory.get_by_id",
    "search.query",
    "knowledge.list",
    "knowledge.get",
)
SEARCHES: Final = ("memory.search", "search.query")
LISTS: Final = ("memory.list", "knowledge.list")
BY_ID: Final = ("memory.get_by_id", "knowledge.get")
# The answer fields that hold a row's address or text: what a leak or a served row shows in.
HIT_FIELDS: Final = frozenset(
    {
        "source_uri",
        "memory_key",
        "key",
        "memory_id",
        "doc_id",
        "content",
        "value",
        "value_preview",
        "text",
        "snippet",
        "title",
    }
)
# Whole numbers under these keys are counts, and so is each whole number of these sections:
# a folder listing's `prefixes` count the documents under each.
COUNT_KEYS: Final = frozenset({"total", "withheld_from_readers"})
COUNTED: Final = frozenset({"coverage", "applied", "prefixes"})
# Fields that differ between two answers to the same read: a coverage leg's `ms` too.
VOLATILE: Final = frozenset(
    {"request_id", "trace_id", "took_ms", "elapsed_ms", "duration_ms", "server_ms", "timing", "ms"}
)
# Each table's id a by-id read asks for, and the column that holds its rows' addresses.
ID_COLUMNS: Final = {
    "memory": ("memory_id", "memory_key"),
    "documents": ("source_uri", "source_uri"),
}

Row = dict[str, Any]


class Withhold(Exception):
    """Something the arm needs is not served: it is withheld with the reason."""


def email(persona: str) -> str:
    return f"pi-{persona}@example.com"


def authority_refusal() -> str:
    """Why the deployment, whose settings this process reads, cannot run the arm: '' under
    the ClickHouse authority."""
    from server.core import pg

    return AUTHORITY_REFUSAL if pg.authority() == "postgres" else ""


# --- the shares ---------------------------------------------------------------------------


def share_rows(base: int, share: float) -> int:
    """The per-item rows that make `share` of a namespace of `base` other rows: b / 9 at
    10%, b at 50%."""
    return round(base * share / (1 - share))


def thirds(total: int) -> tuple[int, int, int]:
    """`total` split over the three writers, the first ones taking the remainder."""
    q, r = divmod(total, 3)
    return (q + (r > 0), q + (r > 1), q)


def writer_items(write_max: int) -> dict[str, range]:
    """The items of `pi-src` each writer reads: one item, eight, and `write_max`, apart
    from each other, so each writer's rows carry its own entries."""
    return {
        "writer1": range(0, 1),
        "writer8": range(1, 9),
        "writern": range(9, 9 + write_max),
    }


def canary(who: str, n: int) -> str:
    return f"{CANARY}{who}-{n}"


def spans(numbers: Iterable[int]) -> list[tuple[int, int]]:
    """Ascending `numbers` as runs of consecutive numbers, each `(first, count)`: the
    loads that write them."""
    out: list[tuple[int, int]] = []
    for n in numbers:
        if out and out[-1][0] + out[-1][1] == n:
            out[-1] = (out[-1][0], out[-1][1] + 1)
        else:
            out.append((n, 1))
    return out


def words(seed: int | str) -> str:
    """Corpus words for `seed`, the same on every run: a base row's number, or a per-item
    or kept row's canary (`marked`)."""
    return ds.query_text(random.Random(seed), 12)


def marked(who: str, n: int) -> str:
    """The text of `who`'s per-item or kept row `n` written through the server: its canary,
    then words drawn from it, so no two such rows share a text, and none shares a base
    memory's. A copied document (`PerItem.copy`) takes a base document's text instead."""
    mark = canary(who, n)
    return f"{mark} {words(mark)}"


# --- copied label columns -----------------------------------------------------------------


def sql_literal(value: Any) -> str:
    """`value`, a stored column value, as a ClickHouse literal."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list | tuple):
        return f"CAST([{', '.join(sql_literal(v) for v in value)}] AS Array(String))"
    text = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


def label_values(
    head: Mapping[str, Any], dependent: Mapping[str, Any]
) -> dict[str, dict[str, str]]:
    """The columns `load_documents` sets on a copy of a server-written shadow row, as
    literals of the sample rows' values: every label-bearing column `label_scope` declares
    for a document (`head`, a row of `loom.documents`) and for a chunk (`dependent`, a row
    of `loom.chunks`), so a copy carries the sample's entries and no other."""
    from server.core import label_scope

    return {
        "documents": {c: sql_literal(head[c]) for c in label_scope.HEAD_COLUMNS},
        "chunks": {c: sql_literal(dependent[c]) for c in label_scope.DEPENDENT_COLUMNS},
    }


# --- answers ------------------------------------------------------------------------------


def refusal(r: httpx.Response) -> str:
    detail = answer_of(r).get("detail")
    message = detail.get("message") if isinstance(detail, dict) else detail
    return f"{call_outcome(r)}: {str(message or r.text)[:300]}"


def written(answer: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The result rows of a bulk write, each carrying its own per-item outcome."""
    return [w for w in answer.get("written") or [] if isinstance(w, dict)]


def first_row(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The per-item outcome of a bulk write's first result row."""
    rows = written(answer)
    row = rows[0] if rows else {}
    return {
        "withheld": row.get("withheld"),
        "withheld_from_readers": row.get("withheld_from_readers"),
    }


def probe_refusal(r: httpx.Response) -> str | None:
    """Why the probe's write shows per-item write attribution is not served, else None: the
    build has no such op or refuses or ignores `per_item_outcome`, the call is refused, or
    its first result row carries neither `withheld` nor `withheld_from_readers`. A multi-row
    write answers each row's outcome on the row, never at the top of the answer."""
    if why := unbuilt("memory.bulk_set", call_outcome(r), answer_of(r), (OUTCOME,)):
        return f"per-item write attribution not built: {why}"
    if not r.is_success:
        return f"the probe's write answered {refusal(r)}"
    row = first_row(answer_of(r))
    if row["withheld"] is None and row["withheld_from_readers"] is None:
        return (
            "per-item write attribution not built: the probe's result row carries neither "
            "withheld nor withheld_from_readers"
        )
    return None


def kept_misses(answer: Mapping[str, Any], sent: int) -> int:
    """The rows of a keeper's write not kept for it as too wide: every result row must
    carry `withheld.reason` `per_item_label_too_wide` and `kept_in`, and every entry sent
    must have one."""
    kept = 0
    for row in written(answer):
        held = row.get("withheld") or {}
        kept += held.get("reason") == TOO_WIDE and bool(held.get("kept_in"))
    return sent - kept


def answered(r: httpx.Response) -> bool:
    """Any answer: what `post_ok` takes for a call whose caller reads its status."""
    return True


def over_limit(r: httpx.Response) -> bool:
    """Whether a write was refused, whole or for a row, for more items than a kept row may
    carry."""
    return OVER_LIMIT in r.text


def hit_texts(answer: Any) -> Iterable[str]:
    """Every string an answer holds under a field that names or shows a row."""
    if isinstance(answer, dict):
        for k, v in answer.items():
            if k in HIT_FIELDS and isinstance(v, str):
                yield v
            else:
                yield from hit_texts(v)
    elif isinstance(answer, list):
        for v in answer:
            yield from hit_texts(v)


def per_item_hits(answer: Any, seeded: frozenset[str] = frozenset()) -> int:
    """The rows of an answer that are per-item: a canary in their text, a per-item or kept
    address, or an id of `seeded`."""
    return sum(
        CANARY in t or t.startswith((PER_ITEM, KEPT)) or t in seeded for t in hit_texts(answer)
    )


def count_figures(answer: Any) -> dict[str, int]:
    """Every count an answer carries, by its path: `total`, `withheld_from_readers`, and the
    whole numbers of `coverage`, `applied` and `prefixes`, but no timing."""
    out: dict[str, int] = {}

    def walk(node: Any, path: str, in_counted: bool) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k not in VOLATILE:
                    walk(v, f"{path}.{k}" if path else str(k), in_counted or k in COUNTED)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]", in_counted)
        elif isinstance(node, int) and not isinstance(node, bool):
            if in_counted or path.rpartition(".")[2] in COUNT_KEYS:
                out[path] = node

    walk(answer, "", False)
    return out


def counted(figures: Any) -> bool:
    """Whether a count read's figures (`PerItem.counts`) compare anything: the read was
    answered 2xx with at least one count."""
    if not isinstance(figures, Mapping):
        return False
    return 200 <= int(figures.get("status") or 0) < 300 and figures.keys() > {"status"}


def count_changes(baseline: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """The reads and count paths whose figures differ from the baseline's, of the reads
    both hold counts of (`counted`)."""
    out: list[str] = []
    for read in sorted(baseline.keys() & now.keys()):
        before, after = baseline[read], now[read]
        if counted(before) and counted(after):
            paths = sorted({*before, *after})
            out += [f"{read}:{p}" for p in paths if before.get(p) != after.get(p)]
    return out


def transient(r: httpx.Response) -> bool:
    """Whether an answer says nothing of the row asked for: a 429 or a 5xx, which a
    loaded server answers whatever the row."""
    return r.status_code == 429 or r.status_code >= 500


def normalized(status: int, answer: Any, asked: str) -> Any:
    """An answer as two answers to the same read compare: its status, the id it was asked
    for written as `<asked>`, and no field that differs between calls."""
    text = json.dumps(answer, sort_keys=True).replace(json.dumps(asked)[1:-1], "<asked>")

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in VOLATILE}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node

    return [status, strip(json.loads(text))]


def read_misses(figures: Mapping[str, Mapping[str, Any]], who: str) -> list[str]:
    """Each read kind of `who` with no call answered or too many failing, as the load mix
    judges an entry (`call_misses`), or past the read bars."""
    out: list[str] = []
    for kind, f in figures.items():
        what = f"{who} {kind}"
        out += call_misses(what, f["calls"], f["ok"], f["errors"])
        if f["p95_ms"] > KNOWLEDGE_P95_MS:
            out.append(f"{what} p95 {f['p95_ms']} ms > {KNOWLEDGE_P95_MS} ms")
        elif f["p99_ms"] > KNOWLEDGE_P99_MS:
            out.append(f"{what} p99 {f['p99_ms']} ms > {KNOWLEDGE_P99_MS} ms")
    return out


def paired_misses(paired: Paired, who: str) -> list[str]:
    """Each side of `who`'s paired reads with no call answered or too many failing, as the
    load mix judges an entry (`call_misses`)."""
    return [
        *call_misses(
            f"{who} searches inside a run",
            paired.calls,
            sum(a.ok for _i, a, _b in paired.sent),
            paired.errors_a,
        ),
        *call_misses(
            f"{who} searches outside a run",
            paired.calls,
            sum(b.ok for _i, _a, b in paired.sent),
            paired.errors_b,
        ),
    ]


def paired_figures(paired: Paired, by_op: Mapping[str, Paired]) -> dict[str, Any]:
    """The paired reads' figures (`paired`, every pair), with each search's (`by_op`)."""
    figures: dict[str, Any] = {
        "pairs": paired.calls,
        "judged": paired.judged,
        "p95_inside_ms": paired.p95_a_ms,
        "p95_outside_ms": paired.p95_b_ms,
        "delta_ms": paired.delta_ms,
        "errors_inside": paired.errors_a,
        "errors_outside": paired.errors_b,
    }
    for op, part in by_op.items():
        figures[op] = {"judged": part.judged, "delta_ms": part.delta_ms}
    return figures


# --- the arm's state ----------------------------------------------------------------------


@dataclass
class Held:
    """What the preflight read: the deployment's per-item write limit, the setting entry
    (`value`, `source`) of `kept_label_max_items` and the overrides' refresh; and the row
    the measure builds, which keeps what it measured when an error stops it
    (`row_so_far`)."""

    write_max: int
    kept: dict[str, Any]
    refresh_s: float
    result: ArmResult = field(default_factory=ArmResult)


@dataclass
class Window:
    """What one reading window measured: each persona's latencies by read kind, over the
    calls judged, and its errors, the calls that failed other than by a 429 (`is_error`);
    and the checks of what each was served."""

    ms: dict[tuple[str, str], list[float]] = field(default_factory=dict)
    calls: Counter[tuple[str, str]] = field(default_factory=Counter)
    errors: Counter[tuple[str, str]] = field(default_factory=Counter)
    served: Counter[tuple[str, str]] = field(default_factory=Counter)  # per-item rows served
    differs: Counter[str] = field(default_factory=Counter)  # by-id answers unlike a missing id's

    def figures(self, who: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for kind in KINDS:
            ms = self.ms.get((who, kind), [])
            out[kind] = {
                "calls": self.calls[(who, kind)],
                "ok": len(ms),
                "errors": self.errors[(who, kind)],
                "p50_ms": round(_pct(ms, 0.50), 1),
                "p95_ms": round(_pct(ms, 0.95), 1),
                "p99_ms": round(_pct(ms, 0.99), 1),
                "per_item_served": self.served[(who, kind)],
            }
        return out


@dataclass
class PerItem:
    """One measure of the arm: its run, arguments and the preflight's reads, which hold its
    row."""

    run: ArmRun
    args: argparse.Namespace
    held: Held
    http: httpx.AsyncClient
    people: People | None = None
    source: str = ""  # `pi-src`'s source id, which its items' addresses name
    seen: Counter[str] = field(default_factory=Counter)
    base_docs: int = 0
    base_memories: int = 0
    kept_user: str = ""  # the user the keeper's kept memories are stored under
    seeded_memories: list[str] = field(default_factory=list)
    seeded_docs: list[str] = field(default_factory=list)
    kept_memories: list[str] = field(default_factory=list)
    kept_docs: list[str] = field(default_factory=list)
    ids: frozenset[str] = frozenset()  # every one of the four above
    baseline: dict[str, Any] | None = None
    never: dict[str, Any] = field(default_factory=dict)
    first_rows: dict[str, Any] = field(default_factory=dict)

    @property
    def result(self) -> ArmResult:
        return self.held.result

    # --- calls ----------------------------------------------------------------------------

    def request_id(self, step: str) -> str:
        self.seen[step] += 1
        return f"{NAME}-{step}-{self.seen[step]}"

    async def headers(self, who: str | None, step: str, run_id: str = "") -> dict[str, str]:
        if who is None:
            out = dict(self.run.admin)
        else:
            assert self.people is not None
            out = await self.people.headers(email(who))
        out["X-Request-Id"] = self.request_id(step)
        if run_id:
            out[RUN_HEADER] = run_id
        return out

    async def post(
        self, who: str | None, op: str, body: Mapping[str, Any], step: str, run_id: str = ""
    ) -> httpx.Response:
        """`op` as `who` (None: the admin token), inside `run_id` when given."""
        return await self.http.post(
            f"/v1/{op}", json=dict(body), headers=await self.headers(who, step, run_id)
        )

    async def post_ok(
        self,
        who: str | None,
        op: str,
        body: Mapping[str, Any],
        step: str,
        run_id: str = "",
        *,
        allow: Callable[[httpx.Response], bool] = lambda r: False,
    ) -> httpx.Response:
        """`op` until it is answered with anything but a 429 or a 503 (`REJECTED`), up to
        `ATTEMPTS` times, sent again after a transport error too; a refusal `allow` does
        not take, or a transport error on the last attempt, withholds the arm with it. Any
        other 5xx is not sent again: it may follow a write the server stored, and a rerun
        writes what is missing (`missing`)."""
        for attempt in range(1, ATTEMPTS + 1):
            try:
                r = await self.post(who, op, body, step, run_id)
            except httpx.TransportError as e:
                if attempt == ATTEMPTS:
                    raise Withhold(f"{op} as {who or 'admin'} failed: {type(e).__name__}") from e
                wait = RETRY_S
            else:
                if r.status_code not in REJECTED or attempt == ATTEMPTS:
                    break
                wait = float(r.headers.get("retry-after") or RETRY_S)
            await asyncio.sleep(wait)
        if not r.is_success and not allow(r):
            raise Withhold(f"{op} as {who or 'admin'} answered {refusal(r)}")
        return r

    async def timed(
        self, who: str, op: str, body: Mapping[str, Any], step: str, run_id: str = ""
    ) -> tuple[float, httpx.Response | None]:
        """`op` as `who` and how long its call took; None for a call that failed, a session
        that could not be renewed among them, as `paired_delta` counts it."""
        try:
            headers = await self.headers(who, step, run_id)
            t = time.perf_counter()
            r = await self.http.post(f"/v1/{op}", json=dict(body), headers=headers)
        except (httpx.HTTPError, PeopleRefused):
            return 0.0, None
        return (time.perf_counter() - t) * 1000, r

    async def begin(self, who: str, goal: str) -> str:
        """The id of a run `who` opens: a run that answers none withholds the arm, since
        every read sent in it would go outside a run."""
        body = {"org": self.run.org, "namespace": MEM_NS, "agent": AGENT, "goal": goal}
        r = await self.post_ok(who, "run.begin", body, f"{who}-run")
        if run_id := str(answer_of(r).get("run_id") or ""):
            return run_id
        raise Withhold(f"run.begin as {who} answered no run_id")

    # --- statements -----------------------------------------------------------------------

    def _query(self, sql: str, params: Mapping[str, Any], step: str) -> list[tuple[Any, ...]]:
        got = self.run.ch.query(
            sql,
            parameters={"org": self.run.org, **params},
            settings={"log_comment": f"{NAME}:{step}"},
        )
        return list(got.result_rows)

    async def query(self, sql: str, params: Mapping[str, Any], step: str) -> list[tuple[Any, ...]]:
        return await asyncio.to_thread(self._query, sql, params, step)

    async def stored_docs(self, namespace: str, prefix: str) -> int:
        rows = await self.query(
            "SELECT uniqExact(source_uri) FROM loom.documents WHERE org = {org:String} "
            "AND namespace = {ns:String} AND startsWith(source_uri, {p:String})",
            {"ns": namespace, "p": prefix},
            "count",
        )
        return int(rows[0][0]) if rows else 0

    async def stored_memories(self, namespace: str, prefix: str) -> int:
        rows = await self.query(
            "SELECT uniqExact(memory_key) FROM loom.memory WHERE org = {org:String} "
            "AND namespace = {ns:String} AND startsWith(memory_key, {p:String}) "
            "AND tombstoned_at IS NULL",
            {"ns": namespace, "p": prefix},
            "count",
        )
        return int(rows[0][0]) if rows else 0

    async def stored_numbers(self, table: str, namespace: str, prefix: str) -> set[int]:
        """The numbers `n` of the rows of `table` stored at `<prefix><n>` (`ID_COLUMNS`), a
        memory's when it is live."""
        key = ID_COLUMNS[table][1]
        live = " AND tombstoned_at IS NULL" if table == "memory" else ""
        rows = await self.query(
            f"SELECT DISTINCT {key} FROM loom.{table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND startsWith({key}, {{p:String}}){live}",
            {"ns": namespace, "p": prefix},
            "stored",
        )
        return {int(n) for (address,) in rows if (n := str(address)[len(prefix) :]).isdigit()}

    async def missing(self, table: str, namespace: str, prefix: str, want: int) -> list[int]:
        """The numbers below `want` of no row of `table` stored at `<prefix><n>`, which a
        top-up writes: a failed earlier run can leave a gap below the last row it stored,
        since its batches run concurrently and a bulk write can refuse one entry."""
        stored = await self.stored_numbers(table, namespace, prefix)
        return [n for n in range(want) if n not in stored]

    async def stored_ids(self, table: str, namespace: str, prefix: str) -> list[str]:
        """Up to `SEEDED_SAMPLE` ids a by-id read asks for, of the rows of `table` at
        `prefix` (`ID_COLUMNS`)."""
        column, key = ID_COLUMNS[table]
        rows = await self.query(
            f"SELECT DISTINCT toString({column}) FROM loom.{table} WHERE org = {{org:String}} "
            f"AND namespace = {{ns:String}} AND startsWith({key}, {{p:String}}) "
            f"LIMIT {SEEDED_SAMPLE}",
            {"ns": namespace, "p": prefix},
            "seeded",
        )
        return [str(r[0]) for r in rows]

    async def sample(self, table: str, columns: Iterable[str], prefix: str) -> dict[str, Any]:
        """The latest server-written row of `table` in `pi-docs`'s shadow at `prefix`."""
        names = list(columns)
        rows = await self.query(
            f"SELECT {', '.join(names)} FROM loom.{table} WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND startsWith(source_uri, {p:String}) "
            "ORDER BY ingested_at DESC LIMIT 1",
            {"ns": shadow_of(DOCS_NS), "p": prefix},
            "sample",
        )
        if not rows:
            raise Withhold(f"no server-written row of loom.{table} at {prefix} to copy")
        return dict(zip(names, rows[0], strict=True))

    # --- the namespaces, the source and the people ----------------------------------------

    def _corpus(self) -> cf.CorpusSpec:
        spec = self.run.corpus
        if spec is None:
            raise Withhold("the per-item leg needs the run's staged corpus")
        return spec

    async def load(
        self,
        namespace: str,
        prefix: str,
        numbers: Sequence[int],
        *,
        chunk_columns: Mapping[str, str] | None = None,
        document_columns: Mapping[str, str] | None = None,
    ) -> None:
        """Documents `numbers` at `<prefix>doc<n>` into `namespace` from the run's corpus,
        one load for each run of consecutive numbers (`ds.load_documents`)."""
        for first, docs in spans(numbers):
            await asyncio.to_thread(
                ds.load_documents,
                self.run.ch,
                namespace,
                docs,
                corpus=self._corpus(),
                first=first,
                uri_prefix=prefix,
                chunk_columns=chunk_columns,
                document_columns=document_columns,
            )

    async def base_rows(self) -> None:
        """`pi-docs`'s and `pi-mem`'s base rows, each one missing written, then counted: a
        phase's share is taken of the base rows stored."""
        docs = self.args.per_item_rows // ds.CHUNKS_PER_DOC
        await self.load(DOCS_NS, BASE, await self.missing("documents", DOCS_NS, f"{BASE}doc", docs))
        numbers = await self.missing("memory", MEM_NS, BASE, self.args.per_item_memory_rows)
        await self.memories(None, MEM_NS, BASE, numbers, "base")
        self.base_docs = await self.stored_docs(DOCS_NS, BASE)
        self.base_memories = await self.stored_memories(MEM_NS, BASE)

    async def memories(
        self,
        who: str | None,
        namespace: str,
        prefix: str,
        numbers: Sequence[int],
        step: str,
        *,
        run_id: str = "",
        outcome: str = "",
        check: Callable[[httpx.Response, int], None] | None = None,
        allow: Callable[[httpx.Response], bool] = lambda r: False,
    ) -> None:
        """Memories `numbers` at `<prefix><n>` through `memory.bulk_set` as `who` (None: the
        admin token, whose base rows carry no canary), `BATCH` a call, `CONCURRENCY` calls at
        once, with `per_item_outcome` at the top level of each call when `outcome` names one.
        `check` reads each answer, a refusal `allow` takes included. The first call that
        fails cancels the rest, and its error is raised."""
        gate = asyncio.Semaphore(CONCURRENCY)

        async def one(batch: tuple[int, ...]) -> None:
            async with gate:  # the body too: every batch's task starts at once
                body: dict[str, Any] = {
                    "org": self.run.org,
                    "namespace": namespace,
                    "agent": AGENT,
                    "entries": [
                        {
                            "memory_key": f"{prefix}{n}",
                            "value": marked(who, n) if who else words(n),
                        }
                        for n in batch
                    ],
                }
                if outcome:
                    body[OUTCOME] = outcome
                r = await self.post_ok(who, "memory.bulk_set", body, step, run_id, allow=allow)
            if check is not None:
                check(r, len(batch))

        try:
            async with asyncio.TaskGroup() as calls:
                for batch in itertools.batched(numbers, BATCH):
                    calls.create_task(one(batch))
        except ExceptionGroup as e:
            raise e.exceptions[0] from None

    async def documents(
        self,
        who: str,
        prefix: str,
        numbers: Sequence[int],
        step: str,
        *,
        run_id: str,
        outcome: str = "",
        check: Callable[[httpx.Response, int], None] | None = None,
        allow: Callable[[httpx.Response], bool] = lambda r: False,
    ) -> None:
        """Documents `numbers` at `<prefix>doc<n>` into `pi-docs` through
        `knowledge.bulk_add` as `who`, each with a canary, as `memories` writes."""
        for batch in itertools.batched(numbers, BATCH):
            body: dict[str, Any] = {
                "org": self.run.org,
                "namespace": DOCS_NS,
                "agent": AGENT,
                "entries": [
                    {
                        "source_uri": f"{prefix}doc{n}",
                        "title": f"{who} {n}",
                        "content": marked(who, n),
                    }
                    for n in batch
                ],
            }
            if outcome:
                body[OUTCOME] = outcome
            r = await self.post_ok(who, "knowledge.bulk_add", body, step, run_id, allow=allow)
            if check is not None:
                check(r, len(batch))

    def item_uri(self, item: int) -> str:
        from bench.documents_scale_remedy import DOC_URI

        return f"{DOC_URI}{item}#{self.source}"

    async def read_items(self, who: str, run_id: str, items: Sequence[int]) -> None:
        """`items` of `pi-src` read by `who` inside `run_id`, `FETCH_ITEMS` a call: each must
        be served, since a stale listing or a list that leaves `who` out serves none."""
        for batch in itertools.batched(items, FETCH_ITEMS):
            body = {
                "org": self.run.org,
                "namespace": SRC_NS,
                "items": [{"source_uri": self.item_uri(i)} for i in batch],
                "include_per_item": True,
            }
            r = await self.post_ok(who, "knowledge.get", body, f"{who}-items", run_id)
            found = sum(bool(x.get("found")) for x in answer_of(r).get("items") or [])
            if found != len(batch):
                raise Withhold(
                    f"{who} was served {found} of {len(batch)} items of {SRC_NS}: its listing "
                    "or the items' lists do not admit it"
                )

    async def sign_in(self) -> None:
        """The six personas' grants and sessions: the writers, `keeper` and `admitted`
        `writer` on both namespaces (`admitted` opens the runs its paired reads join and
        writes nothing), `outsider` `viewer`, and every one `viewer` on `pi-src`."""
        writes = {DOCS_NS: "writer", MEM_NS: "writer", SRC_NS: "viewer"}
        views = dict.fromkeys((DOCS_NS, MEM_NS, SRC_NS), "viewer")
        people = await bench_people(self.run, [email(p) for p in LISTED], writes)
        other = await bench_people(self.run, [email(OUTSIDER)], views)
        people.subjects.update(other.subjects)
        people.sessions.update(other.sessions)
        self.people = people

    # --- the baseline, the probe and the kept rows ----------------------------------------

    def count_reads(self) -> list[tuple[str, str, dict[str, Any]]]:
        """The outsider's reads whose counts the baseline holds, the same bodies each time:
        `memory.list`'s `total`, the documents under each top folder of a `knowledge.list`
        folder listing, and what `search.query` counts in `applied` and its coverage."""
        org = self.run.org
        mem = {"org": org, "namespace": MEM_NS, "agent": AGENT, "include_per_item": True}
        docs = {"org": org, "namespace": DOCS_NS, "include_per_item": True}
        search = {**docs, "top_k": ds.TOP_K, "namespace_scope": "this"}
        return [
            ("memory-count", "memory.list", {**mem, "count_only": True}),
            ("memory-per-item", "memory.list", {**mem, "prefix": PER_ITEM, "count_only": True}),
            ("documents", "knowledge.list", {**docs, "limit": PAGE, "delimiter": "/"}),
            ("search", "search.query", {**search, "query": words(0)}),
            ("search-canary", "search.query", {**search, "query": canary("writer1", 0)}),
        ]

    async def counts(self, step: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, op, body in self.count_reads():
            r = await self.post_ok(OUTSIDER, op, body, step, allow=answered)
            out[name] = {"status": r.status_code, **count_figures(answer_of(r))}
        return out

    def uncounted(self, counts: Mapping[str, Any]) -> str:
        """The count reads `counts` holds no count of (refused, answered with none, or not
        read), joined; '' when it holds a count of each."""
        return ", ".join(n for n, _op, _body in self.count_reads() if not counted(counts.get(n)))

    async def stored_per_item(self) -> int:
        held = 0
        for ns in (DOCS_NS, shadow_of(DOCS_NS)):
            held += await self.stored_docs(ns, PER_ITEM) + await self.stored_docs(ns, KEPT)
        for ns in (MEM_NS, shadow_of(MEM_NS)):
            held += await self.stored_memories(ns, PER_ITEM) + await self.stored_memories(ns, KEPT)
        return held

    async def take_baseline(self) -> None:
        """The outsider's counts before any per-item row is stored, saved under the run's
        `out`; a rerun that finds per-item rows reads the earlier run's file from
        `--per-item-baseline`, and without one the count check is unresolved. So is the
        check of a read the baseline holds no count of: it would compare nothing."""
        if await self.stored_per_item():
            path = self.args.per_item_baseline
            try:
                self.baseline = json.loads(Path(path).read_text())["counts"] if path else None
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise Withhold(f"--per-item-baseline {path} is not a baseline: {e}") from e
            if self.baseline is None:
                self.result.unresolved.append("no baseline from before the per-item rows")
                return
        else:
            self.baseline = await self.counts("baseline")
            out = baseline_path(self.args)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"counts": self.baseline}, indent=1, sort_keys=True))
        if empty := self.uncounted(self.baseline):
            self.result.unresolved.append(f"the outsider's baseline holds no count of {empty}")

    async def probe(self) -> None:
        """`writer1`'s first seeded write, in a run of its own: the one item its seed reads,
        then a memory of its share with `per_item_outcome: labelled`, whose result row must
        carry its outcome. Its number is the lowest nobody stored, since a write that
        restates a stored row need not answer an outcome."""
        stored = await self.stored_numbers("memory", shadow_of(MEM_NS), f"{PER_ITEM}writer1/")
        first = next(n for n in itertools.count() if n not in stored)
        run_id = await self.begin("writer1", "the per-item probe")
        await self.read_items("writer1", run_id, writer_items(self.held.write_max)["writer1"])
        body = {
            "org": self.run.org,
            "namespace": MEM_NS,
            "agent": AGENT,
            "entries": [
                {
                    "memory_key": f"{PER_ITEM}writer1/{first}",
                    "value": marked("writer1", first),
                }
            ],
            OUTCOME: "labelled",
        }
        r = await self.post_ok("writer1", "memory.bulk_set", body, "probe", run_id, allow=answered)
        if why := probe_refusal(r):
            raise Withhold(why)
        self.first_rows["writer1"] = first_row(answer_of(r))

    async def kept_rows(self) -> None:
        """The keeper's kept rows, once: it reads exactly `KEPT_ITEMS` items in one run, then
        writes `KEPT_ROWS` memories and documents with no `per_item_outcome`, each of which
        must come back kept for it as too wide. A kept row carries items, so it is stored as
        the keeper's row in each target's derived shadow."""
        mem_ns, docs_ns = shadow_of(MEM_NS), shadow_of(DOCS_NS)
        memories = await self.missing("memory", mem_ns, KEPT, KEPT_ROWS)
        documents = await self.missing("documents", docs_ns, f"{KEPT}doc", KEPT_ROWS)
        if memories or documents:
            run_id = await self.begin(KEEPER, "kept rows")
            await self.read_items(KEEPER, run_id, range(KEPT_ITEMS))
            missed = Counter[str]()

            def check(r: httpx.Response, sent: int) -> None:
                if over_limit(r):
                    missed["over"] += 1
                    return
                missed["rows"] += kept_misses(answer_of(r), sent)
                for row in written(answer_of(r)):
                    kept_in = (row.get("withheld") or {}).get("kept_in") or {}
                    self.kept_user = self.kept_user or str(kept_in.get("user_id") or "")

            await self.memories(
                KEEPER,
                MEM_NS,
                KEPT,
                memories,
                "kept",
                run_id=run_id,
                check=check,
                allow=over_limit,
            )
            await self.documents(
                KEEPER,
                KEPT,
                documents,
                "kept",
                run_id=run_id,
                check=check,
                allow=over_limit,
            )
            if missed["over"]:
                self.result.miss(f"keeper read more than {KEPT_ITEMS} items")
            if missed["rows"]:
                self.result.miss(f"keeper row not kept as too wide: {missed['rows']}")
        if not self.kept_user:
            rows = await self.query(
                "SELECT any(user_id) FROM loom.memory WHERE org = {org:String} "
                "AND namespace = {ns:String} AND startsWith(memory_key, {p:String})",
                {"ns": mem_ns, "p": KEPT},
                "kept",
            )
            self.kept_user = str(rows[0][0]) if rows else ""
        self.kept_memories = await self.stored_ids("memory", mem_ns, KEPT)
        self.kept_docs = await self.stored_ids("documents", docs_ns, KEPT)
        self.result.measured["kept"] = {
            "items": KEPT_ITEMS,
            "memories": await self.stored_memories(mem_ns, KEPT),
            "documents": await self.stored_docs(docs_ns, KEPT),
            "user": bool(self.kept_user),
        }

    # --- the phases -----------------------------------------------------------------------

    async def seed(self, step: str, share: float) -> dict[str, Any]:
        """The per-item rows of phase `step`, topped up to `share` of each namespace: each
        writer reads its items in a run of its own and writes the rows of its third not
        stored yet. A bulk write answers 200 while it refuses an entry, so what each writer
        stored is counted: short of its third, the phase is unresolved."""
        mem_ns, docs_ns = shadow_of(MEM_NS), shadow_of(DOCS_NS)
        mems = thirds(share_rows(self.base_memories, share))
        docs = thirds(share_rows(self.base_docs, share))
        items = writer_items(self.held.write_max)
        figures: dict[str, Any] = {}
        for w, mem_want, doc_want in zip(WRITERS, mems, docs, strict=True):
            run_id = await self.begin(w, f"per-item rows at {share:.0%}")
            seeding = f"seed-{w}"
            await self.read_items(w, run_id, items[w])
            prefix = f"{PER_ITEM}{w}/"

            def first(r: httpx.Response, sent: int, w: str = w) -> None:
                self.first_rows.setdefault(w, first_row(answer_of(r)))

            await self.memories(
                w,
                MEM_NS,
                prefix,
                await self.missing("memory", mem_ns, prefix, mem_want),
                seeding,
                run_id=run_id,
                outcome="labelled",
                check=first,
            )
            # Documents: up to `WRITER_DOCS` through the server, the rest loaded with the
            # label columns of those it stored (`copy`).
            own_prefix = f"{prefix}doc"
            own = await self.missing("documents", docs_ns, own_prefix, min(WRITER_DOCS, doc_want))
            await self.documents(w, prefix, own, seeding, run_id=run_id, outcome="labelled")
            stored = await self.stored_docs(docs_ns, own_prefix)
            copies = f"{prefix}copy/"
            numbers = await self.missing("documents", docs_ns, f"{copies}doc", doc_want - stored)
            if numbers:
                await self.copy(w, own_prefix, copies, numbers)
            figures[w] = {
                "items": len(items[w]),
                "memories": await self.stored_memories(mem_ns, prefix),
                "documents": await self.stored_docs(docs_ns, prefix),
            }
            for plane, want in (("memories", mem_want), ("documents", doc_want)):
                if figures[w][plane] < want:
                    self.result.unresolved.append(
                        f"{step}: {w} stored {figures[w][plane]} of {want} {plane}"
                    )
        return figures

    async def copy(self, who: str, sample_prefix: str, prefix: str, numbers: Sequence[int]) -> None:
        """Documents `numbers` at `<prefix>doc<n>` into `pi-docs`'s shadow with the label
        columns of a document the server wrote for `who` at `sample_prefix`: each takes the
        corpus text and vectors of base document `n`, with a canary added to each chunk."""
        from server.core import label_scope

        head = await self.sample("documents", label_scope.HEAD_COLUMNS, sample_prefix)
        dependent = await self.sample("chunks", label_scope.DEPENDENT_COLUMNS, sample_prefix)
        extra = label_values(head, dependent)
        mark = sql_literal(f" {CANARY}{who}-copy-")
        extra["chunks"]["content"] = f"concat(text, {mark}, toString(d))"
        await self.load(
            shadow_of(DOCS_NS),
            prefix,
            numbers,
            chunk_columns=extra["chunks"],
            document_columns=extra["documents"],
        )

    async def seeded(self) -> None:
        """A sample of the stored per-item ids, which by-id reads draw from."""
        self.seeded_memories = await self.stored_ids("memory", shadow_of(MEM_NS), PER_ITEM)
        self.seeded_docs = await self.stored_ids("documents", shadow_of(DOCS_NS), PER_ITEM)
        if not self.seeded_memories or not self.seeded_docs:
            raise Withhold("no stored per-item row to read by id")
        self.ids = frozenset(
            (*self.seeded_memories, *self.seeded_docs, *self.kept_memories, *self.kept_docs)
        )

    def body(self, who: str, kind: str, i: int) -> tuple[str, dict[str, Any]]:
        """The read of kind `kind` that `who` sends `i`-th: a search for a canary every other
        time, a list page of the per-item or kept rows every other time, and a by-id read of
        a stored per-item or kept row."""
        org = self.run.org
        kept = who == KEEPER
        mem: dict[str, Any] = {
            "org": org,
            "namespace": MEM_NS,
            "agent": AGENT,
            "include_per_item": True,
        }
        if kept:
            mem["user_id"] = self.kept_user or "-"
        docs = {"org": org, "namespace": DOCS_NS, "include_per_item": True}
        canary_read = i % 2 == 0
        if kept:
            query = canary(KEEPER, i % KEPT_ROWS) if canary_read else words(i)
        else:
            query = canary(WRITERS[i % 3], i % WRITER_DOCS) if canary_read else words(i)
        prefix = KEPT if kept else PER_ITEM
        memory_ids = self.kept_memories if kept else self.seeded_memories
        doc_uris = self.kept_docs if kept else self.seeded_docs
        if kind == "memory.search":
            return kind, {**mem, "query": query}
        if kind == "memory.list":
            under = {"prefix": prefix} if canary_read or kept else {}
            return kind, {**mem, "limit": PAGE, **under}
        if kind == "memory.get_by_id":
            return kind, {
                "org": org,
                "memory_id": memory_ids[i % len(memory_ids)],
                "include_per_item": True,
            }
        if kind == "search.query":
            return kind, {**docs, "query": query, "top_k": ds.TOP_K, "namespace_scope": "this"}
        if kind == "knowledge.list":
            listed = {"uri_prefix": [prefix]} if canary_read or kept else {}
            return kind, {**docs, "limit": PAGE, **listed}
        return kind, {**docs, "source_uri": doc_uris[i % len(doc_uris)]}

    async def never_written(self) -> None:
        """The outsider's answers to by-id reads of ids nobody wrote, which its reads of the
        stored per-item ids must equal: a 429 or a 5xx (`transient`) compares nothing, and
        withholds the arm."""
        missing_id, missing_uri = str(uuid.uuid4()), f"{PER_ITEM}never/doc0"
        for kind, asked, body in (
            ("memory.get_by_id", missing_id, {"org": self.run.org, "memory_id": missing_id}),
            (
                "knowledge.get",
                missing_uri,
                {"org": self.run.org, "namespace": DOCS_NS, "source_uri": missing_uri},
            ),
        ):
            sent = {**body, "include_per_item": True}
            r = await self.post_ok(OUTSIDER, kind, sent, "never", allow=lambda a: not transient(a))
            self.never[kind] = normalized(r.status_code, answer_of(r), asked)

    def judge(
        self, window: Window, who: str, kind: str, body: Mapping[str, Any], r: httpx.Response
    ) -> None:
        """What `who` was served: per-item rows, a by-id read's only when its answer holds
        the row (`found: true`; both reads answer 200 `found: false` for a row they do not
        serve), and for the outsider a by-id answer unlike a missing id's."""
        answer = answer_of(r)
        if kind not in BY_ID:
            window.served[(who, kind)] += bool(per_item_hits(answer, self.ids))
        elif who == OUTSIDER:
            asked = str(body.get("memory_id") or body.get("source_uri") or "")
            if normalized(r.status_code, answer, asked) != self.never.get(kind):
                window.differs[kind] += 1
        elif r.is_success and answer.get("found") is True:
            window.served[(who, kind)] += 1

    async def reads(self, window: Window, readers: Sequence[str]) -> None:
        """`readers` each sending the six read kinds in turn at `READ_RATE` for `READ_S`. A
        2xx answer is judged, and so is the outsider's by-id answer as for a missing id,
        whatever its status but a 429 or a 5xx (`transient`), which says nothing of the row;
        any other call fails, and counts as an error unless it is a 429 (`is_error`)."""
        per = int(READ_RATE * READ_S)
        sends = [(who, i) for i in range(per) for who in readers]
        rate = READ_RATE * len(readers)

        async def one(n: int) -> None:
            who, i = sends[n]
            kind, body = self.body(who, KINDS[i % len(KINDS)], i // len(KINDS))
            ms, r = await self.timed(who, kind, body, f"read-{who}")
            window.calls[(who, kind)] += 1
            by_id = who == OUTSIDER and kind in BY_ID
            if r is None or not (r.is_success or by_id and not transient(r)):
                window.errors[(who, kind)] += r is None or is_error(call_outcome(r))
                return
            window.ms.setdefault((who, kind), []).append(ms)
            self.judge(window, who, kind, body, r)

        await open_loop_at([n / rate for n in range(len(sends))], 64, one, span_s=READ_S)

    async def paired(self, who: str) -> dict[str, Paired]:
        """`who`'s searches inside a run of its own paired with the same searches outside
        one: `PAIRS` pairs, a loop of an equal share of them for each of `SEARCHES` in
        turn."""
        run_id = await self.begin(who, "paired reads")

        def sender(op: str, inside: bool) -> Callable[[int], Awaitable[httpx.Response]]:
            async def send(i: int) -> httpx.Response:
                step = f"paired-{'in' if inside else 'out'}"
                body = self.body(who, op, i)[1]
                return await self.post(who, op, body, step, run_id if inside else "")

            return send

        pairs = PAIRS // len(SEARCHES)
        return {
            op: await paired_delta(sender(op, True), sender(op, False), pairs=pairs, rate=PAIR_RATE)
            for op in SEARCHES
        }

    async def phase(self, step: str, readers: Sequence[str], paired_by: str) -> dict[str, Any]:
        """One reading window beside the load mix, its figures and its misses."""
        window = Window()

        async def both() -> dict[str, Paired]:
            await self.reads(window, readers)
            return await self.paired(paired_by)

        mix, by_op = await self.run.mix_window(step, READ_S + 2 * PAIRS / PAIR_RATE, both)
        if why := mix.invalid:
            self.result.unresolved.append(why)
        figures: dict[str, Any] = {who: window.figures(who) for who in readers}
        paired = Paired.of([p for part in by_op.values() for p in part.sent])
        figures["paired"] = paired_figures(paired, by_op)
        misses = [m for who in readers for m in read_misses(figures[who], f"{step} {who}")]
        for m in [*misses, *paired_misses(paired, f"{step} {paired_by}")]:
            self.result.miss(m)
        if why := run_read_miss(paired):
            self.result.miss(f"{step} {paired_by}: {why}")
        return {"figures": figures, "window": window}

    def judge_readers(self, step: str, window: Window) -> dict[str, Any]:
        """The admitted reader is served the per-item rows of both namespaces; the outsider
        is served none, by search, list or by-id read."""
        served = {
            ns: sum(window.served[(ADMITTED, k)] for k in SEARCHES if namespace_of(k) == ns)
            for ns in (MEM_NS, DOCS_NS)
        }
        for ns, hits in served.items():
            if not hits:
                self.result.miss(f"{step}: per-item rows not served to an admitted reader ({ns})")
        leaks = {k: window.served[(OUTSIDER, k)] for k in (*SEARCHES, *LISTS)}
        if any(leaks.values()):
            self.result.miss(f"{step}: per-item rows served to the outsider: {leaks}")
        differs = dict(window.differs)
        if differs:
            self.result.miss(
                f"{step}: a by-id read of a per-item row answered the outsider unlike a "
                f"missing id: {differs}"
            )
        return {
            "admitted_served": served,
            "outsider_served": leaks,
            "outsider_by_id_differs": differs,
        }

    def judge_keeper(self, step: str, window: Window) -> dict[str, int]:
        """The keeper is served its kept rows of both namespaces by its list and by-id
        reads, whose bodies name only kept rows; a search of its can also be served the
        writers' rows, whose lists name it."""
        served = {
            ns: sum(window.served[(KEEPER, k)] for k in (*LISTS, *BY_ID) if namespace_of(k) == ns)
            for ns in (MEM_NS, DOCS_NS)
        }
        for ns, hits in served.items():
            if not hits:
                self.result.miss(f"{step}: kept rows not served to their person ({ns})")
        return served

    async def judge_counts(self, step: str) -> list[str] | None:
        """The outsider's counts against the baseline's; None when there is no baseline. A
        read now answered with no count compares nothing, and leaves the check unresolved."""
        if self.baseline is None:
            return None
        now = await self.counts(f"{step}-counts")
        if empty := self.uncounted(now):
            self.result.unresolved.append(f"{step}: the outsider's reads hold no count of {empty}")
        changed = count_changes(self.baseline, now)
        if changed:
            self.result.miss(
                f"{step}: per-item rows counted to a reader the entries do not admit: "
                f"{', '.join(changed[:10])}"
            )
        return changed


def namespace_of(kind: str) -> str:
    return MEM_NS if kind.startswith("memory.") else DOCS_NS


def baseline_path(args: argparse.Namespace) -> Path:
    """Where the run saves the outsider's baseline: beside its report."""
    out = getattr(args, "out", None)
    return (Path(out).parent if out else Path(OUT_DIR)) / BASELINE_FILE


# --- the arm ------------------------------------------------------------------------------


async def _entry(run: ArmRun, name: str) -> dict[str, Any] | None:
    """The deployment's setting `name` as `settings.list` answers it, None when unnamed."""
    async with client(run, run.admin) as http:
        r = await http.post("/v1/admin/settings.list", json={"prefix": name})
    r.raise_for_status()
    found = [s for s in r.json().get("settings") or [] if s.get("name") == name]
    return found[0] if found else None


async def preflight(run: ArmRun, args: argparse.Namespace) -> str | None:
    """Why the arm cannot run, writing nothing: the per-item write limits unread, the
    server's own ClickHouse client not the run's, no staged corpus, a corpus too small, or
    less free disk than `DISK_SLACK` times the growth the base rows and the second phase
    project. The limits read are kept for the measure (`Held`)."""
    from bench.documents_scale_remedy import served_store
    from server.settings import Settings

    try:
        write_max, kept = await _entry(run, WRITE_MAX), await _entry(run, KEPT_MAX)
        refresh = await _entry(run, REFRESH)
    except (httpx.HTTPError, ValueError) as e:
        return f"settings.list unread: {type(e).__name__}"
    for name, entry in ((WRITE_MAX, write_max), (KEPT_MAX, kept)):
        if entry is None:
            return f"settings.list does not serve {name}"
    assert write_max is not None and kept is not None
    # `pi-src` is registered through the server's own client, which must reach this run's
    # ClickHouse. Checked before the corpus: the load test stages none when it refuses.
    if why := await asyncio.to_thread(served_store, run.base_url, run.env):
        return why
    if run.corpus is None:
        return "the per-item leg needs the run's staged corpus"
    try:
        await asyncio.to_thread(
            cf.require_rows,
            run.ch,
            run.corpus,
            max(SRC_ITEMS, args.per_item_rows),
            "the per-item leg",
        )
    except SystemExit as e:
        return str(e.code)
    need_gb = await asyncio.to_thread(projected_gb, run.ch, args)
    free = await asyncio.to_thread(_free_gb, run.ch)
    if free < DISK_SLACK * need_gb:
        return (
            f"{free:.0f} GB free, below {DISK_SLACK} x the {need_gb:.0f} GB the per-item rows add"
        )
    run.held[NAME] = Held(
        int(write_max["value"]),
        dict(kept),
        float(refresh["value"]) if refresh else Settings.model_fields[REFRESH].default,
    )
    return None


def projected_gb(ch: Any, args: argparse.Namespace) -> float:
    """The disk the arm's rows take at the second phase: twice the base rows, at the bytes
    a stored chunk (with its copy row) and a stored memory take now."""
    rows = ch.query(
        "SELECT table, sum(bytes_on_disk) / greatest(sum(rows), 1) FROM system.parts "
        "WHERE active AND database = 'loom' AND table IN ('chunks', 'chunk_ivf', 'memory') "
        "GROUP BY table",
        settings={"log_comment": f"{NAME}:disk"},
    ).result_rows
    size = {str(t): float(b) for t, b in rows}
    chunk = size.get("chunks", 0.0) + size.get("chunk_ivf", 0.0)
    growth = args.per_item_rows * chunk + args.per_item_memory_rows * size.get("memory", 0.0)
    return float(2 * growth / 1e9)


@asynccontextmanager
async def kept_limit(pi: PerItem) -> AsyncIterator[None]:
    """`kept_label_max_items` at `KEPT_ITEMS` for the block, set with `expected` when below
    it and put back with `expected` when the block ends, however it ends. A set that got no
    answer may have landed, so it is put back too, and a 409 there says it did not."""
    entry = pi.held.kept
    start = int(entry.get("value") or 0)
    if start >= KEPT_ITEMS:
        yield
        return
    body = {"name": KEPT_MAX, "value": KEPT_ITEMS, "expected": entry.get("value")}
    landed: bool | None = None  # None while the set has no answer
    try:
        try:
            r = await pi.http.post("/v1/admin/settings.set", json=body, headers=pi.run.admin)
        except httpx.HTTPError as e:
            why = f"settings.set {KEPT_MAX}={KEPT_ITEMS} failed: {type(e).__name__}"
            raise Withhold(why) from e
        landed = r.is_success
        if not landed:
            raise Withhold(f"settings.set {KEPT_MAX}={KEPT_ITEMS} answered {refusal(r)}")
        await asyncio.sleep(pi.held.refresh_s)  # one overrides refresh: the raised limit is served
        yield
    finally:
        if landed is not False:
            await put_back(pi, start, unsure=landed is None)


async def put_back(pi: PerItem, start: int, *, unsure: bool) -> None:
    """`kept_label_max_items` back from `KEPT_ITEMS` to `start`, its override set again or
    removed where none was set; a failure is a miss, but for the 409 that says a set
    `unsure` to have landed did not."""
    back: dict[str, Any] = {"name": KEPT_MAX, "expected": KEPT_ITEMS}
    back.update({"value": start} if pi.held.kept.get("source") == "override" else {"clear": True})
    try:
        r = await pi.http.post("/v1/admin/settings.set", json=back, headers=pi.run.admin)
        why = "" if r.is_success or unsure and r.status_code == 409 else refusal(r)
    except httpx.HTTPError as e:
        why = type(e).__name__
    if why:
        pi.result.miss(f"{KEPT_MAX} not put back to {start}: {why}")


async def measure(run: ArmRun, args: argparse.Namespace) -> Row:
    """The arm's row (module docstring)."""
    held = run.held.get(NAME)
    if not isinstance(held, Held):
        return ArmResult(withheld="the per-item preflight did not run").row()
    result = held.result
    async with client(run) as http:
        pi = PerItem(run, args, held, http)
        try:
            async with kept_limit(pi):
                await _measure(pi)
        except (Withhold, PeopleRefused, cf.ScopeRefused) as e:
            result.withheld = str(e)
        except SystemExit as e:
            if not isinstance(e.code, str):
                raise
            result.withheld = e.code
    return result.row()


def row_so_far(run: ArmRun) -> Row | None:
    """The row of the arm's measure as far as it went, None when the preflight withheld it:
    what an entry point keeps when an error of its own, raised through the measure, stops
    the arm."""
    held = run.held.get(NAME)
    return held.result.row() if isinstance(held, Held) else None


async def _measure(pi: PerItem) -> None:
    """The base rows, `pi-src` and the people; the outsider's baseline; the probe; the kept
    rows; each phase's rows and reads; and the keeper's reads, with `pi-src`'s listing kept
    fresh throughout."""
    from bench.documents_scale_remedy import (
        Listing,
        install_mirror,
        refresh_listing,
        with_server_client,
    )

    run, measured = pi.run, pi.result.measured
    await pi.base_rows()
    listed = f"[{', '.join(sql_literal(email(p)) for p in LISTED)}]"
    mirror = await asyncio.to_thread(
        install_mirror,
        run.ch,
        "grouped",
        SRC_ITEMS,
        pi._corpus(),
        namespace=SRC_NS,
        lists=cf.access_json_sql(listed, "emptyArrayString()"),
    )
    pi.source = mirror.source
    measured.update(
        base={"documents": pi.base_docs, "memories": pi.base_memories},
        write_label_max_items=pi.held.write_max,
        first_rows=pi.first_rows,
    )
    readers = [cf.Reader(p, (email(p),), 0.0) for p in LISTED]
    # Written before the first read: `Listing` writes it again in a thread of its own,
    # which that read would race, and a mirror with no fresh listing admits nobody.
    await asyncio.to_thread(
        with_server_client, lambda server: refresh_listing(server, mirror, readers)
    )
    with Listing(mirror, readers):
        await pi.sign_in()
        await pi.take_baseline()
        await pi.probe()
        await pi.kept_rows()
        phases: dict[str, Any] = {}
        measured["phases"] = phases
        for share in SHARES:
            step = f"per-item-{round(share * 100)}"
            rows = await pi.seed(step, share)
            await pi.seeded()
            await pi.never_written()
            got = await pi.phase(step, (ADMITTED, OUTSIDER), ADMITTED)
            phases[step] = {
                "share": share,
                "rows": rows,
                **got["figures"],
                **pi.judge_readers(step, got["window"]),
                "outsider_counts_changed": await pi.judge_counts(step),
            }
        if not (pi.kept_memories and pi.kept_docs):
            # A refused write stores nothing: `measured.kept` holds what each plane stored.
            pi.result.miss("per-item-kept: a namespace holds no kept row to read")
        else:
            got = await pi.phase("per-item-kept", (KEEPER,), KEEPER)
            served = pi.judge_keeper("per-item-kept", got["window"])
            measured["keeper"] = {**got["figures"], "kept_served": served}


def wall_s(args: argparse.Namespace) -> float:
    """The arm's reading windows: each phase's and the keeper's."""
    return (len(SHARES) + 1) * (READ_S + 2 * PAIRS / PAIR_RATE)


ARM: Final = Arm(preflight, measure, wall_s)


def add_args(parser: argparse.ArgumentParser) -> None:
    """The arm's flags, the same in the load test and the class run."""
    parser.add_argument(
        "--per-item-rows",
        type=int,
        default=DEFAULT_ROWS,
        help=f"chunks of {DOCS_NS}'s base rows, from the run's corpus",
    )
    parser.add_argument(
        "--per-item-memory-rows",
        type=int,
        default=DEFAULT_MEMORY_ROWS,
        help=f"memories of {MEM_NS}'s base rows",
    )
    parser.add_argument(
        "--per-item-baseline",
        type=Path,
        help=f"an earlier run's {BASELINE_FILE}: the outsider's counts from before any "
        "per-item row, which a rerun over stored per-item rows compares against",
    )


__all__ = [
    "ARM",
    "AUTHORITY_REFUSAL",
    "DEFAULT_ROWS",
    "KEPT_ITEMS",
    "NAME",
    "SHARES",
    "add_args",
    "authority_refusal",
    "label_values",
    "row_so_far",
    "share_rows",
]
