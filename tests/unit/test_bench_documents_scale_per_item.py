"""The per-item arm of the documents load test (`bench/documents_scale_per_item.py`): the share
arithmetic, the order of its steps, its personas, its source, the label columns it copies,
the answer shapes it reads, its bars and its checks of what each reader is served. No
server, no store, no spend: requests go to a fake deployment over a mock transport, and
statements to a stand-in that answers from the same state."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bench import documents_scale as ds
from bench import documents_scale_arms as arms
from bench import documents_scale_corpus as cf
from bench import documents_scale_per_item as dpi
from bench import documents_scale_remedy as rm
from server.core import label_scope
from server.core.naming import shadow_of
from server.settings import Settings

HOST = "bench"
BASE = f"http://{HOST}"
CORPUS = cf.CorpusSpec("bench-random", "m", 8, 10**7)
SOURCE = "src-1"
LABEL = {
    "input_namespaces": ["pi-src"],
    "label_set_id": 7,
    "reach_removed": [],
    "derived_from_run": "r",
}
MISSING = {"detail": {"code": "NOT_FOUND", "message": "not found"}}


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


@dataclass
class _World:
    """A deployment: its stored memories and documents by namespace, the requests it was
    sent, and how it answers a per-item write."""

    tokens: dict[str, str] = field(default_factory=dict)  # bearer token -> persona
    memories: dict[str, dict[str, str]] = field(default_factory=lambda: defaultdict(dict))
    docs: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    sent: list[tuple[str, str, dict[str, Any], dict[str, str]]] = field(default_factory=list)
    hosts: set[str] = field(default_factory=set)
    events: list[str] = field(default_factory=list)
    settings: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            dpi.WRITE_MAX: {"name": dpi.WRITE_MAX, "value": 64, "source": "default"},
            dpi.KEPT_MAX: {"name": dpi.KEPT_MAX, "value": 2048, "source": "override"},
            dpi.REFRESH: {"name": dpi.REFRESH, "value": 0, "source": "default"},
        }
    )
    top_level: bool = False  # the per-item fields on the answer, not on its rows
    keeper_reason: str = dpi.TOO_WIDE
    kept_in: bool = True
    over_limit: bool = False
    leak: bool = False
    unfound: bool = False  # a by-id `knowledge.get` answers 200 `found: false`, as for no row
    short: str = ""  # a writer whose bulk writes store every entry of a call but its last
    uncounted: bool = False  # the outsider's folder listing answers no count
    shed: int = 0  # the status every other by-id read of the outsider's in a window answers
    shed_seen: Counter[str] = field(default_factory=Counter)  # by op
    runs: int = 0
    item_readers: set[str] = field(default_factory=set)  # who read items of `pi-src`

    def who(self, request: httpx.Request) -> str:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return self.tokens.get(token, "admin")

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        op = request.url.path.removeprefix("/v1/")
        who = self.who(request)
        self.hosts.add(request.url.host)
        self.sent.append((who, op, body, dict(request.headers)))
        if body.get("namespace") == dpi.SRC_NS:
            self.events.append("read-src")
        step = request.headers.get("x-request-id", "")
        if self.shed and who == dpi.OUTSIDER and op in dpi.BY_ID and "read-" in step:
            self.shed_seen[op] += 1
            if self.shed_seen[op] % 2:
                return httpx.Response(self.shed, json={"detail": {"code": "OVERLOADED"}})
        handler = getattr(self, "on_" + op.replace(".", "_").replace("/", "_"), None)
        return handler(who, body) if handler else httpx.Response(200, json={})

    def on_admin_settings_list(self, who: str, body: dict[str, Any]) -> httpx.Response:
        found = [s for n, s in self.settings.items() if n.startswith(body["prefix"])]
        return httpx.Response(200, json={"settings": found})

    def on_run_begin(self, who: str, body: dict[str, Any]) -> httpx.Response:
        self.runs += 1
        return httpx.Response(200, json={"run_id": f"run-{self.runs}"})

    def _row(self, who: str, outcome: str | None, **row: Any) -> dict[str, Any]:
        if outcome == "labelled":
            return {**row, "withheld_from_readers": 1}
        if who == dpi.KEEPER:
            kept_in = {"namespace": dpi.MEM_NS, "user_id": "keeper-handle"}
            held = {"reason": self.keeper_reason, "message": "kept for you"}
            return {**row, "withheld": {**held, "kept_in": kept_in if self.kept_in else None}}
        return row

    def _refused(self, who: str) -> httpx.Response | None:
        """A keeper's write over the kept limit, refused with nothing stored."""
        if who == dpi.KEEPER and self.over_limit:
            detail = {"code": "VALIDATION_FAILED", "reason": dpi.OVER_LIMIT}
            return httpx.Response(422, json={"detail": detail})
        return None

    def _stored_in(self, who: str, namespace: str) -> str:
        """Where a write lands: a writer that read items writes rows that carry them,
        labelled or kept, which are stored in the target's derived shadow."""
        return shadow_of(namespace) if who in self.item_readers else namespace

    def _written(self, who: str, outcome: str | None, rows: list[dict[str, Any]]) -> httpx.Response:
        written = [self._row(who, outcome, **r) for r in rows]
        if self.top_level and outcome:
            return httpx.Response(
                200, json={"written": rows, "withheld_from_readers": 1, "withheld": None}
            )
        return httpx.Response(200, json={"written": written})

    def _entries(self, who: str, body: dict[str, Any]) -> list[dict[str, Any]]:
        """The entries a write stores: a short writer's call answers 200 and stores all but
        its last."""
        entries: list[dict[str, Any]] = body["entries"]
        return entries[:-1] if who == self.short else entries

    def on_memory_bulk_set(self, who: str, body: dict[str, Any]) -> httpx.Response:
        if refused := self._refused(who):
            return refused
        outcome = body.get(dpi.OUTCOME)
        ns = self._stored_in(who, body["namespace"])
        rows = []
        for e in self._entries(who, body):
            mid = str(uuid.uuid4())
            self.memories[ns][e["memory_key"]] = mid
            rows.append({"memory_key": e["memory_key"], "memory_id": mid, "version": 1})
        return self._written(who, outcome, rows)

    def on_knowledge_bulk_add(self, who: str, body: dict[str, Any]) -> httpx.Response:
        if refused := self._refused(who):
            return refused
        outcome = body.get(dpi.OUTCOME)
        ns = self._stored_in(who, body["namespace"])
        rows = []
        for e in self._entries(who, body):
            self.docs[ns].add(e["source_uri"])
            rows.append({"source_uri": e["source_uri"], "doc_id": "d", "chunks_created": 1})
        return self._written(who, outcome, rows)

    def on_knowledge_get(self, who: str, body: dict[str, Any]) -> httpx.Response:
        if body.get("items"):
            self.item_readers.add(who)
            items = [{"source_uri": i["source_uri"], "found": True} for i in body["items"]]
            return httpx.Response(200, json={"items": items})
        if who == dpi.OUTSIDER:
            return httpx.Response(404, json=MISSING)
        found = not self.unfound
        return httpx.Response(200, json={"found": found, "source_uri": body["source_uri"]})

    def on_memory_get_by_id(self, who: str, body: dict[str, Any]) -> httpx.Response:
        if who == dpi.OUTSIDER:
            return httpx.Response(404, json=MISSING)
        answer = {"found": True, "memory_id": body["memory_id"], "value": "v"}
        return httpx.Response(200, json=answer)

    def _hits(self, who: str, body: dict[str, Any], key: str) -> list[dict[str, Any]]:
        shown = dpi.CANARY in body.get("query", "") and who != dpi.OUTSIDER or self.leak
        hit = {key: "per-item/writer1/0", "content": "pi-canary-writer1-0 words"}
        return [hit] if shown else [{key: "base/1", "content": "words"}]

    def on_search_query(self, who: str, body: dict[str, Any]) -> httpx.Response:
        applied = {"field": "include_per_item", "requested": True, "served": True, "left_out": 0}
        out = {"results": self._hits(who, body, "source_uri"), "applied": [applied]}
        return httpx.Response(200, json=out)

    def on_memory_search(self, who: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"results": self._hits(who, body, "memory_key")})

    def on_memory_list(self, who: str, body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"total": 90, "memories": [{"memory_key": "base/1"}]})

    def on_knowledge_list(self, who: str, body: dict[str, Any]) -> httpx.Response:
        if body.get("delimiter"):
            folder = {"namespace": dpi.DOCS_NS, "prefix": "base/", "documents": 900}
            return httpx.Response(
                200, json={"rows": [], "prefixes": [] if self.uncounted else [folder]}
            )
        return httpx.Response(200, json={"rows": [{"source_uri": "base/doc1"}]})

    def ops(self, op: str, who: str | None = None) -> list[dict[str, Any]]:
        return [b for w, o, b, _h in self.sent if o == op and (who is None or w == who)]

    def index(self, op: str, who: str, step: str = "") -> int:
        for i, (w, o, _b, h) in enumerate(self.sent):
            if o == op and w == who and step in h.get("x-request-id", ""):
                return i
        raise AssertionError(f"no {op} as {who}")


class _CH:
    """The arm's ClickHouse statements, answered from the world's state."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.asked: list[str] = []

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        self.asked.append(sql)
        p = parameters or {}
        w = self.world
        if "uniqExact(memory_key)" in sql:
            return _Result([(sum(k.startswith(p["p"]) for k in w.memories[p["ns"]]),)])
        if "uniqExact(source_uri)" in sql:
            return _Result([(sum(u.startswith(p["p"]) for u in w.docs[p["ns"]]),)])
        if "DISTINCT memory_key" in sql:
            return _Result([(k,) for k in w.memories[p["ns"]] if k.startswith(p["p"])])
        if "DISTINCT source_uri" in sql:
            return _Result([(u,) for u in w.docs[p["ns"]] if u.startswith(p["p"])])
        if "toString(memory_id)" in sql:
            ids = [i for k, i in w.memories[p["ns"]].items() if k.startswith(p["p"])]
            return _Result([(i,) for i in ids])
        if "toString(source_uri)" in sql:
            return _Result([(u,) for u in sorted(w.docs[p["ns"]]) if u.startswith(p["p"])])
        if "any(user_id)" in sql:
            held = any(k.startswith(p["p"]) for k in w.memories[p["ns"]])
            return _Result([("keeper-handle" if held else "",)])
        if "ORDER BY ingested_at" in sql:
            names = sql.removeprefix("SELECT ").split(" FROM ")[0].split(", ")
            return _Result([tuple(LABEL[n] for n in names)])
        if "system.parts" in sql:
            return _Result([("chunks", 1000.0), ("chunk_ivf", 1000.0), ("memory", 500.0)])
        if "system.disks" in sql:
            return _Result([(10**15,)])
        if "count()" in sql:
            return _Result([(CORPUS.rows,)])
        raise AssertionError(f"no route for {sql}")


@dataclass
class _Run:
    """An `ArmRun` over the world's transport."""

    world: _World
    transport: httpx.AsyncBaseTransport
    ch: Any
    idp: Any = None
    held: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    org: str = ds.ORG
    base_url: str = BASE
    admin: dict[str, str] = field(default_factory=lambda: {"Authorization": "Bearer admin"})
    corpus: cf.CorpusSpec | None = CORPUS
    windows: list[str] = field(default_factory=list)

    def entry_rate(self, entry: str) -> float:
        return 0.0

    async def mix_window(self, name: str, seconds: float, extra: Any) -> Any:
        self.windows.append(name)
        self.world.events.append(f"window-{name}")
        return arms.MixWindow(name, {"verdict": {"verdict": "pass"}}), await extra()


def _args(tmp_path: Path, **kw: Any) -> SimpleNamespace:
    out = {
        "per_item_rows": 900 * ds.CHUNKS_PER_DOC,
        "per_item_memory_rows": 90,
        "per_item_baseline": None,
        "out": str(tmp_path / "report.json"),
    }
    return SimpleNamespace(**{**out, **kw})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    """The world, and every step of the arm that leaves the process routed to it: short
    windows, the people, the source, its listing and the copies."""
    w = _World()
    monkeypatch.setattr(dpi, "READ_S", 0.25)
    monkeypatch.setattr(dpi, "READ_RATE", 48.0)
    monkeypatch.setattr(dpi, "PAIRS", 4)
    monkeypatch.setattr(dpi, "PAIR_RATE", 200.0)

    async def people(run: Any, emails: Any, namespaces: Any, **_kw: Any) -> arms.People:
        w.events.append(f"grant {sorted(emails)} {sorted(namespaces.items())}")
        out = arms.People(run)
        for e in emails:
            persona = e.removeprefix("pi-").removesuffix("@example.com")
            w.tokens[f"tok-{persona}"] = persona
            out.sessions[e] = arms.Session(f"tok-{persona}", time.time() + 10**6, persona)
            out.subjects[e] = persona
        return out

    def install(ch: Any, kind: str, rows: int, spec: Any, **kw: Any) -> rm.Mirror:
        w.events.append(f"install {kind} {rows} {kw['namespace']}")
        return rm.Mirror(kind, kw["namespace"], "acl-x", SOURCE)  # type: ignore[arg-type]

    @contextlib.contextmanager
    def listing(mirror: rm.Mirror, readers: Any) -> Iterator[None]:
        w.events.append("listing-enter")
        yield
        w.events.append("listing-exit")

    def load(ch: Any, namespace: str, docs: int, **kw: Any) -> None:
        first, prefix = kw.get("first", 0), kw.get("uri_prefix", "")
        w.events.append(f"load {namespace} {prefix} {docs}")
        w.docs[namespace] |= {f"{prefix}doc{d}" for d in range(first, first + docs)}

    monkeypatch.setattr(dpi, "bench_people", people)
    monkeypatch.setattr(rm, "install_mirror", install)
    monkeypatch.setattr(rm, "with_server_client", lambda write: w.events.append("listing-written"))
    monkeypatch.setattr(rm, "Listing", listing)
    monkeypatch.setattr(rm, "served_store", lambda base_url, env: "")
    monkeypatch.setattr(ds, "load_documents", load)
    return w


def _run(world: _World) -> _Run:
    return _Run(world, httpx.MockTransport(world.handle), _CH(world))


async def _arm(world: _World, args: Any) -> dict[str, Any]:
    run = _run(world)
    why = await dpi.preflight(run, args)
    assert why is None, why
    return await dpi.measure(run, args)


# --- the shares ---------------------------------------------------------------------------


def test_no_marked_row_repeats_a_base_rows_text_or_another_marked_rows() -> None:
    marked = [dpi.marked(who, n) for who in (*dpi.WRITERS, dpi.KEEPER) for n in range(50)]
    assert marked[0].startswith(f"{dpi.canary('writer1', 0)} ")
    texts = {m.partition(" ")[2] for m in marked}
    assert len(texts) == len(marked)
    assert not texts & {dpi.words(n) for n in range(1_000)}


def test_numbers_load_as_runs_of_consecutive_numbers() -> None:
    assert dpi.spans([]) == []
    assert dpi.spans(range(5, 9)) == [(5, 4)]
    assert dpi.spans([0, 1, 2, 7, 9, 10]) == [(0, 3), (7, 1), (9, 2)]


def test_ten_and_fifty_percent_of_a_base_are_a_ninth_of_it_and_all_of_it() -> None:
    assert dpi.share_rows(900, 0.1) == 100
    assert dpi.share_rows(900, 0.5) == 900
    assert dpi.thirds(100) == (34, 33, 33) and sum(dpi.thirds(901)) == 901
    items = dpi.writer_items(64)
    assert [len(items[w]) for w in dpi.WRITERS] == [1, 8, 64]
    every = [i for w in dpi.WRITERS for i in items[w]]
    assert len(every) == len(set(every)), "one writer per entry count, no item shared"


async def test_the_arm_writes_each_share_as_thirds_and_tops_up_from_what_is_stored(
    world: _World, tmp_path: Path
) -> None:
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "pass", row["reason"]
    phases = row["measured"]["phases"]
    first, second = phases["per-item-10"]["rows"], phases["per-item-50"]["rows"]
    # 90 base memories and 900 base documents: 10 and 100 per-item rows, then 90 and 900.
    assert [first[w]["memories"] for w in dpi.WRITERS] == [4, 3, 3]
    assert [first[w]["documents"] for w in dpi.WRITERS] == [34, 33, 33]
    assert [second[w]["memories"] for w in dpi.WRITERS] == [30, 30, 30]
    assert [second[w]["documents"] for w in dpi.WRITERS] == [300, 300, 300]
    # The rest of each writer's documents past its own hundred are copies of them.
    copies = [e for e in world.events if e.startswith(f"load {shadow_of(dpi.DOCS_NS)}")]
    assert copies == [f"load {shadow_of(dpi.DOCS_NS)} per-item/{w}/copy/ 200" for w in dpi.WRITERS]
    # The keeper's kept rows are counted where they are stored, in each shadow.
    kept = {"items": dpi.KEPT_ITEMS, "memories": 500, "documents": 500, "user": True}
    assert row["measured"]["kept"] == kept
    assert not world.memories[dpi.MEM_NS].keys() - {f"base/{n}" for n in range(90)}
    # A rerun writes nothing it finds stored, past the probe's one memory.
    world.sent.clear()
    world.events.clear()
    row = await _arm(world, _args(tmp_path))
    labelled = [b for b in world.ops("memory.bulk_set") if b.get(dpi.OUTCOME)]
    assert [len(b["entries"]) for b in labelled] == [1]
    assert not world.ops("memory.bulk_set", dpi.KEEPER)
    assert not world.ops("knowledge.bulk_add")
    assert not [e for e in world.events if e.startswith("load")]
    assert row["measured"]["kept"] == kept


async def test_a_writer_that_stores_less_than_its_share_leaves_the_phase_unresolved(
    world: _World, tmp_path: Path
) -> None:
    world.short = "writer8"
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "unresolved"
    assert row["unresolved"] == [
        "per-item-10: writer8 stored 2 of 3 memories",
        "per-item-50: writer8 stored 29 of 30 memories",
    ]
    # Its documents are made up by copies of the 32 and then 99 the server stored.
    shadow = shadow_of(dpi.DOCS_NS)
    copies = [e for e in world.events if e.startswith(f"load {shadow} per-item/writer8/")]
    assert copies == [f"load {shadow} per-item/writer8/copy/ {n}" for n in (1, 200)]
    assert row["measured"]["phases"]["per-item-50"]["rows"]["writer8"]["documents"] == 300


def _keys(world: _World, who: str) -> list[str]:
    return [e["memory_key"] for b in world.ops("memory.bulk_set", who) for e in b["entries"]]


async def test_a_rerun_writes_exactly_the_rows_an_earlier_run_left_out(
    world: _World, tmp_path: Path
) -> None:
    args = _args(tmp_path, per_item_memory_rows=5 * dpi.BATCH)
    assert (await _arm(world, args))["verdict"] == "pass"
    # A run that stopped part way: the second of five base batches, writer8's memories and
    # documents in the middle of its share, some of its copies and writer1's memory 5.
    base = [f"base/{n}" for n in range(dpi.BATCH, 2 * dpi.BATCH)]
    writer8 = [f"per-item/writer8/{n}" for n in range(40, 60)]
    own = [f"per-item/writer8/doc{n}" for n in range(10, 20)]
    copies = {f"per-item/writer8/copy/doc{n}" for n in range(50, 70)}
    base_docs = {f"base/doc{n}" for n in range(300, 400)}
    for key in base:
        del world.memories[dpi.MEM_NS][key]
    for key in [*writer8, "per-item/writer1/5"]:
        del world.memories[shadow_of(dpi.MEM_NS)][key]
    world.docs[shadow_of(dpi.DOCS_NS)] -= {*own, *copies}
    world.docs[dpi.DOCS_NS] -= base_docs
    world.sent.clear()
    world.events.clear()
    given = tmp_path / dpi.BASELINE_FILE
    row = await _arm(
        world, _args(tmp_path, per_item_memory_rows=5 * dpi.BATCH, per_item_baseline=given)
    )
    assert row["verdict"] == "pass", row["reason"]
    assert _keys(world, "admin") == base
    # The probe takes the lowest number nobody stored, not the count of those stored.
    assert _keys(world, "writer1") == ["per-item/writer1/5"]
    assert _keys(world, "writer8") == writer8
    assert [e["source_uri"] for b in world.ops("knowledge.bulk_add") for e in b["entries"]] == own
    shadow = shadow_of(dpi.DOCS_NS)
    loads = [e for e in world.events if e.startswith("load")]
    assert loads == [f"load {dpi.DOCS_NS} base/ 100", f"load {shadow} per-item/writer8/copy/ 20"]
    assert copies <= world.docs[shadow] and base_docs <= world.docs[dpi.DOCS_NS]
    assert row["measured"]["base"] == {"documents": 900, "memories": 5 * dpi.BATCH}


async def test_an_error_that_stops_the_measure_leaves_the_row_so_far(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, args = _run(world), _args(tmp_path)
    window = run.mix_window

    async def capped(name: str, seconds: float, extra: Any) -> Any:
        if name == "per-item-50":
            raise RuntimeError("the spend cap")
        return await window(name, seconds, extra)

    monkeypatch.setattr(run, "mix_window", capped)
    assert dpi.row_so_far(run) is None
    assert await dpi.preflight(run, args) is None
    with pytest.raises(RuntimeError, match="the spend cap"):
        await dpi.measure(run, args)
    row = dpi.row_so_far(run)
    assert row is not None and list(row["measured"]["phases"]) == ["per-item-10"]
    assert row["measured"]["first_rows"]["writer1"]["withheld_from_readers"] == 1
    assert world.ops("admin/settings.set")[-1]["expected"] == dpi.KEPT_ITEMS


# --- the order ----------------------------------------------------------------------------


async def test_a_missing_limit_withholds_the_arm_before_anything_is_written(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    del world.settings[dpi.KEPT_MAX]
    run = _run(world)

    async def signs_in(_run: Any) -> None:
        return None

    monkeypatch.setattr(arms, "people_preflight", signs_in)
    row = await arms.run_arm(dpi.ARM, run, _args(tmp_path))
    assert row["verdict"] == "withheld"
    assert row["reason"] == f"settings.list does not serve {dpi.KEPT_MAX}"
    assert {op for _w, op, _b, _h in world.sent} == {"admin/settings.list"}
    assert not world.events


async def test_a_server_on_another_clickhouse_is_named_before_a_missing_corpus(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The load test stages no corpus when its own check of the server's ClickHouse refuses.
    run = _run(world)
    run.corpus = None
    refused = "the server's ClickHouse is not the run's"
    monkeypatch.setattr(rm, "served_store", lambda base_url, env: refused)
    assert await dpi.preflight(run, _args(tmp_path)) == refused
    monkeypatch.setattr(rm, "served_store", lambda base_url, env: "")
    staged = "the per-item leg needs the run's staged corpus"
    assert await dpi.preflight(run, _args(tmp_path)) == staged


async def test_a_refresh_the_server_does_not_name_is_its_default(
    world: _World, tmp_path: Path
) -> None:
    del world.settings[dpi.REFRESH]
    run = _run(world)
    assert await dpi.preflight(run, _args(tmp_path)) is None
    assert run.held[dpi.NAME].refresh_s == Settings.model_fields[dpi.REFRESH].default


async def test_a_run_that_answers_no_id_withholds_the_arm_before_any_read_in_it(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(world, "on_run_begin", lambda who, body: httpx.Response(200, json={}))
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "withheld"
    assert row["reason"] == "run.begin as writer1 answered no run_id"
    assert not world.item_readers and not world.ops("memory.bulk_set", "writer1")


async def test_the_disk_check_withholds_without_room_for_the_second_phase(
    world: _World, tmp_path: Path
) -> None:
    run = _run(world)
    # 4,500 chunks at 2,000 bytes and 90 memories at 500: 9.09 MB, twice at the second phase.
    assert dpi.projected_gb(run.ch, _args(tmp_path)) == pytest.approx(2 * 9_045_000 / 1e9)
    run.ch.query = lambda sql, **kw: (  # type: ignore[method-assign]
        _Result([(1,)]) if "system.disks" in sql else _CH(world).query(sql, **kw)
    )
    assert "below 1.2 x" in str(await dpi.preflight(run, _args(tmp_path)))
    assert not [op for _w, op, _b, _h in world.sent if op != "admin/settings.list"]


async def test_the_baseline_comes_before_the_probe_and_the_probe_before_any_kept_row(
    world: _World, tmp_path: Path
) -> None:
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "pass", row["reason"]
    baseline = world.index("memory.list", dpi.OUTSIDER, "baseline")
    probe = world.index("memory.bulk_set", "writer1", "probe")
    kept = world.index("memory.bulk_set", dpi.KEEPER, "kept")
    assert baseline < probe < kept
    assert json.loads((tmp_path / dpi.BASELINE_FILE).read_text())["counts"]
    # writer1 reads item 0 alone, in the probe's run and in each phase's, so its rows carry
    # one entry.
    item = f"{rm.DOC_URI}0#{SOURCE}"
    reads = [b for b in world.ops("knowledge.get", "writer1") if b.get("items")]
    assert reads and all([i["source_uri"] for i in b["items"]] == [item] for b in reads)
    keeper = {
        i["source_uri"]
        for b in world.ops("knowledge.get", dpi.KEEPER)
        for i in b.get("items") or []
    }
    assert len(keeper) == dpi.KEPT_ITEMS
    written = world.events.index("listing-written")
    assert written < world.events.index("listing-enter") < world.events.index("read-src")
    last_read = len(world.events) - 1 - world.events[::-1].index("read-src")
    assert last_read < world.events.index("listing-exit")
    assert world.hosts == {HOST}, "no request leaves for an upstream"


async def test_a_rerun_over_stored_rows_without_a_baseline_leaves_the_counts_unresolved(
    world: _World, tmp_path: Path
) -> None:
    await _arm(world, _args(tmp_path))
    row = await _arm(world, _args(tmp_path, out=str(tmp_path / "again" / "r.json")))
    assert row["verdict"] == "unresolved"
    assert "no baseline from before the per-item rows" in row["unresolved"]
    assert row["measured"]["phases"]["per-item-10"]["outsider_counts_changed"] is None
    given = _args(tmp_path, per_item_baseline=tmp_path / dpi.BASELINE_FILE)
    assert (await _arm(world, given))["verdict"] == "pass"


# --- personas and source ------------------------------------------------------------------


async def test_the_writers_and_keeper_write_and_the_readers_view(
    world: _World, tmp_path: Path
) -> None:
    await _arm(world, _args(tmp_path))
    grants = [e for e in world.events if e.startswith("grant")]
    listed = sorted(dpi.email(p) for p in dpi.LISTED)
    writes = sorted({dpi.DOCS_NS: "writer", dpi.MEM_NS: "writer", dpi.SRC_NS: "viewer"}.items())
    views = sorted(dict.fromkeys((dpi.DOCS_NS, dpi.MEM_NS, dpi.SRC_NS), "viewer").items())
    assert grants == [f"grant {listed} {writes}", f"grant {[dpi.email(dpi.OUTSIDER)]} {views}"]
    assert f"install grouped {dpi.SRC_ITEMS} {dpi.SRC_NS}" in world.events


def test_the_postgres_authority_refuses_the_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "authority", lambda: "postgres")
    assert dpi.authority_refusal() == dpi.AUTHORITY_REFUSAL
    monkeypatch.setattr(pg, "authority", lambda: "clickhouse")
    assert dpi.authority_refusal() == ""


class _Loads:
    """A ClickHouse stand-in for a mirror's load: `installed` answers what an earlier run
    left, and every command is kept."""

    def __init__(self, installed: tuple[str, str] | None, chunks: int) -> None:
        self.installed, self.chunks = installed, chunks
        self.commands: list[str] = []

    def query(self, sql: str, parameters: Any = None, **_kw: Any) -> _Result:
        if "knowledge_mirrors" in sql:
            return _Result([self.installed] if self.installed else [])
        return _Result([(self.chunks,)])

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _registers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    from server.knowledge.store import mirrors, sources

    seen: list[tuple[str, ...]] = []

    async def insert_source(source: Any, ch: Any) -> None:
        seen.append(("source", source.namespace, source.access, str(source.active)))

    async def add_mirror(org: str, namespace: str, mirror: str, ch: Any) -> None:
        seen.append(("mirror", namespace))

    monkeypatch.setattr(sources, "insert_source", insert_source)
    monkeypatch.setattr(mirrors, "add_mirror", add_mirror)
    monkeypatch.setattr(rm, "with_server_client", lambda write: asyncio.run(write("server")))
    return seen


def test_the_mirror_loads_in_the_named_namespace_under_the_named_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _registers(monkeypatch)
    ch = _Loads(None, 0)
    listed = f"[{', '.join(dpi.sql_literal(dpi.email(p)) for p in dpi.LISTED)}]"
    lists = cf.access_json_sql(listed, "emptyArrayString()")
    mirror = rm.install_mirror(
        ch, "grouped", dpi.SRC_ITEMS, CORPUS, namespace=dpi.SRC_NS, lists=lists
    )
    assert mirror.namespace == dpi.SRC_NS
    assert seen == [("source", dpi.SRC_NS, "mirrored", "True"), ("mirror", dpi.SRC_NS)]
    documents = [c for c in ch.commands if c.startswith("INSERT INTO loom.documents")]
    assert len(documents) == 1 and lists in documents[0]
    assert all(dpi.email(p) in documents[0] for p in dpi.LISTED)
    assert dpi.email(dpi.OUTSIDER) not in documents[0]
    assert f"r < {dpi.SRC_ITEMS}" in documents[0]
    # Without the keywords it loads what the remedy harness's mirror holds.
    seen.clear()
    ch = _Loads(None, 0)
    rm.install_mirror(ch, "grouped", 10, CORPUS)
    lay, _ = cf.layout("grouped")
    assert seen[0][1] == cf.mirror_namespace("grouped")
    assert cf.access_json_sql(lay.emails, lay.groups) in "".join(ch.commands)
    # A rerun over a loaded mirror registers and writes nothing.
    seen.clear()
    ch = _Loads(("acl-x", SOURCE), dpi.SRC_ITEMS)
    again = rm.install_mirror(
        ch, "grouped", dpi.SRC_ITEMS, CORPUS, namespace=dpi.SRC_NS, lists=lists
    )
    assert (again.mirror, again.source) == ("acl-x", SOURCE)
    assert not seen and not ch.commands


def test_the_server_client_serves_one_caller_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import ch as server_ch

    inside: list[int] = []
    most: list[int] = []

    class _Client:
        async def connect(self) -> None:
            inside.append(1)
            most.append(len(inside))
            await asyncio.sleep(0.01)

        async def disconnect(self) -> None:
            inside.pop()

    async def write(_server: Any) -> None:
        await asyncio.sleep(0.01)

    monkeypatch.setattr(server_ch, "get_client", lambda: _Client())
    threads = [threading.Thread(target=rm.with_server_client, args=(write,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(most) == 1


# --- copied label columns -----------------------------------------------------------------


def test_the_copy_carries_exactly_the_label_columns_of_the_sample() -> None:
    values = dpi.label_values(LABEL, LABEL)
    assert set(values["documents"]) == set(label_scope.HEAD_COLUMNS)
    assert set(values["chunks"]) == set(label_scope.DEPENDENT_COLUMNS)
    assert values["chunks"]["label_set_id"] == "7"
    assert values["documents"]["input_namespaces"] == "CAST(['pi-src'] AS Array(String))"
    assert values["documents"]["derived_from_run"] == "'r'"


def test_the_arm_names_no_label_column() -> None:
    names = {*label_scope.HEAD_COLUMNS, *label_scope.DEPENDENT_COLUMNS}
    tree = ast.parse(Path(dpi.__file__).read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found |= {n for n in names if n in node.value}
        elif isinstance(node, ast.Name | ast.arg | ast.Attribute):
            text = (
                getattr(node, "id", None) or getattr(node, "arg", None) or getattr(node, "attr", "")
            )
            found |= names & {text}
    assert not found


class _Commands:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def test_a_shadow_copy_takes_its_label_columns_and_its_copy_rows_the_label_set() -> None:
    ch = _Commands()
    extra = dpi.label_values(LABEL, LABEL)
    ds.load_documents(
        ch,
        shadow_of(dpi.DOCS_NS),
        3,
        uri_prefix="per-item/w/copy/",
        chunk_columns=extra["chunks"],
        document_columns=extra["documents"],
    )
    copy, chunks, documents = ch.commands
    assert copy.startswith("INSERT INTO loom.chunk_ivf") and "set_id" in copy
    assert ", 7, 0)" in copy, "a shadow's copy row is in its label set"
    assert "'per-item/w/copy/doc'" in chunks and ", 7," in chunks
    assert "CAST(['pi-src'] AS Array(String))" in documents and "'r'" in documents


def test_documents_loaded_from_first_stay_in_the_largest_source_and_take_no_versions() -> None:
    ch = _Commands()
    ds.load_documents(ch, "ns", 5, first=10)
    assert all("if(d < 15, 0," in c for c in ch.commands), "documents 10 to 14 are src00/'s"
    for kw in ({"first": 10}, {"uri_prefix": "per-item/"}):
        with pytest.raises(ValueError, match="retired versions"):
            ds.load_documents(_Commands(), "ns", 5, versions=2, **kw)


# --- answer shapes ------------------------------------------------------------------------


async def test_a_reply_with_the_outcome_on_its_rows_passes_and_one_without_withholds(
    world: _World, tmp_path: Path
) -> None:
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "pass", row["reason"]
    assert row["measured"]["first_rows"]["writer1"]["withheld_from_readers"] == 1
    for name in ("memory.bulk_set", "knowledge.bulk_add"):
        for body in world.ops(name):
            assert all(dpi.OUTCOME not in e for e in body["entries"])
    assert all(b[dpi.OUTCOME] == "labelled" for b in world.ops("memory.bulk_set", "writer8"))


async def test_a_reply_with_the_outcome_at_its_top_withholds_the_arm_as_not_built(
    world: _World, tmp_path: Path
) -> None:
    world.top_level = True
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "withheld"
    assert row["reason"] == (
        "per-item write attribution not built: the probe's result row carries neither "
        "withheld nor withheld_from_readers"
    )
    assert not world.ops("memory.bulk_set", dpi.KEEPER)


def test_a_build_without_the_outcome_field_withholds_the_probe() -> None:
    refused = {"detail": {"errors": [{"loc": ["body", dpi.OUTCOME], "msg": "extra"}]}}
    assert "refuses per_item_outcome" in str(dpi.probe_refusal(httpx.Response(422, json=refused)))
    ignored = {"written": [{"withheld_from_readers": 1}], "ignored_args": [dpi.OUTCOME]}
    assert "ignores per_item_outcome" in str(dpi.probe_refusal(httpx.Response(200, json=ignored)))
    unknown = {"detail": {"code": "UNKNOWN_OP"}}
    assert "the build has no memory.bulk_set" in str(
        dpi.probe_refusal(httpx.Response(404, json=unknown))
    )


@pytest.mark.parametrize(
    ("reason", "kept_in", "miss"),
    [
        ("derived_from_mirror", True, "keeper row not kept as too wide: 1000"),
        (dpi.TOO_WIDE, False, "keeper row not kept as too wide: 1000"),
        (dpi.TOO_WIDE, True, ""),
    ],
)
async def test_every_keeper_row_must_be_kept_as_too_wide(
    world: _World, tmp_path: Path, reason: str, kept_in: bool, miss: str
) -> None:
    world.keeper_reason, world.kept_in = reason, kept_in
    row = await _arm(world, _args(tmp_path))
    assert [m for m in row["misses"] if m.startswith("keeper")] == ([miss] if miss else [])


async def test_a_keeper_refused_over_the_limit_is_a_miss_naming_the_harness(
    world: _World, tmp_path: Path
) -> None:
    world.over_limit = True
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "fail"
    assert f"keeper read more than {dpi.KEPT_ITEMS} items" in row["misses"]
    # Nothing was stored, so the keeper has nothing to read: its window does not run.
    assert "per-item-kept: a namespace holds no kept row to read" in row["misses"]
    assert "window-per-item-kept" not in world.events and "keeper" not in row["measured"]
    assert row["measured"]["kept"]["memories"] == row["measured"]["kept"]["documents"] == 0


# --- seeding calls ------------------------------------------------------------------------


def _calls(world: _World, tmp_path: Path, http: httpx.AsyncClient) -> dpi.PerItem:
    held = dpi.Held(64, {}, 0.0)
    return dpi.PerItem(_run(world), _args(tmp_path), held, http)


async def test_a_transport_error_is_sent_again_and_withholds_on_the_last_attempt(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dpi, "RETRY_S", 0.0)
    tries: list[httpx.Request] = []
    failing = [2]

    def handle(request: httpx.Request) -> httpx.Response:
        tries.append(request)
        if len(tries) <= failing[0]:
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"run_id": "run-1"})

    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle)) as http:
        pi = _calls(world, tmp_path, http)
        assert (await pi.post_ok(None, "run.begin", {}, "run")).status_code == 200
        assert len(tries) == 3
        tries.clear()
        failing[0] = dpi.ATTEMPTS
        with pytest.raises(dpi.Withhold, match="run.begin as admin failed: ReadTimeout"):
            await pi.post_ok(None, "run.begin", {}, "run")
    assert len(tries) == dpi.ATTEMPTS


@pytest.mark.parametrize("status", [429, 503])
async def test_a_429_or_503_is_sent_again_and_withholds_on_the_last_attempt(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(dpi, "RETRY_S", 0.0)
    answers: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answers.pop(0), json={"run_id": "run-1"})

    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle)) as http:
        pi = _calls(world, tmp_path, http)
        answers[:] = [status, status, 200]
        assert (await pi.post_ok(None, "run.begin", {}, "run")).status_code == 200
        answers[:] = [status] * dpi.ATTEMPTS
        with pytest.raises(dpi.Withhold, match=f"run.begin as admin answered {status}"):
            await pi.post_ok(None, "run.begin", {}, "run")
    assert answers == []


@pytest.mark.parametrize("status", [404, 500, 502, 504])
async def test_any_other_refusal_is_sent_once(world: _World, tmp_path: Path, status: int) -> None:
    # A 5xx but a 503 may follow a write the server stored: sending it again would restate
    # the rows, so it withholds the arm unless `allow` takes it, as any other refusal does.
    answers: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answers.pop(0), json={"written": []})

    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle)) as http:
        pi = _calls(world, tmp_path, http)
        answers[:] = [status, 200]
        with pytest.raises(dpi.Withhold, match=f"memory.bulk_set as admin answered {status}"):
            await pi.post_ok(None, "memory.bulk_set", {}, "seed")
        assert answers == [200]
        answers[:] = [status, 200]
        refused = await pi.post_ok(None, "memory.bulk_set", {}, "seed", allow=dpi.answered)
        assert refused.status_code == status
    assert answers == [200]


async def test_a_refused_batch_cancels_the_batches_still_to_send(
    world: _World, tmp_path: Path
) -> None:
    sent: list[httpx.Request] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(403, json={"detail": "no"})
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"written": []})

    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle)) as http:
        pi = _calls(world, tmp_path, http)
        with pytest.raises(dpi.Withhold, match="memory.bulk_set as admin answered 403"):
            await pi.memories(None, dpi.MEM_NS, dpi.BASE, range(20 * dpi.BATCH), "base")
        await asyncio.sleep(0.2)
    # The calls in flight when one was refused, and one its freed slot let in; none after.
    assert len(sent) <= dpi.CONCURRENCY + 1 < 20


# --- bars ---------------------------------------------------------------------------------


def _figures(
    p95: float, p99: float = 2000.0, ok: int = 100, errors: int = 0
) -> dict[str, dict[str, Any]]:
    return {
        "search.query": {"calls": 100, "ok": ok, "errors": errors, "p95_ms": p95, "p99_ms": p99}
    }


def test_a_read_past_the_bars_fails_and_one_within_passes() -> None:
    assert dpi.read_misses(_figures(1501), "admitted") == [
        "admitted search.query p95 1501 ms > 1500 ms"
    ]
    assert dpi.read_misses(_figures(1499), "admitted") == []
    assert dpi.read_misses(_figures(1000, 3001), "admitted") == [
        "admitted search.query p99 3001 ms > 3000 ms"
    ]
    none = {"memory.list": {"calls": 3, "ok": 0, "errors": 3, "p95_ms": 0.0, "p99_ms": 0.0}}
    assert dpi.read_misses(none, "outsider") == [
        "outsider memory.list: none of 3 calls was answered"
    ]


def test_reads_that_mostly_fail_miss_though_those_answered_hold_the_bars() -> None:
    assert dpi.read_misses(_figures(900, ok=10, errors=90), "admitted") == [
        "admitted search.query: errors 90.0%"
    ]
    # A 429 is a bucket's refusal, not an error: the 90 calls refused by one are neither.
    assert dpi.read_misses(_figures(900, ok=10), "admitted") == []
    ok, failed = httpx.Response(200), httpx.Response(503)
    sent = [(i, arms.Sent(100, failed if i % 4 else ok), arms.Sent(100, ok)) for i in range(20)]
    assert dpi.paired_misses(arms.Paired.of(sent), "p admitted") == [
        "p admitted searches inside a run: errors 75.0%"
    ]
    assert dpi.paired_misses(_paired(0.0), "p admitted") == []


@pytest.mark.parametrize(("status", "errors"), [(503, True), (429, False)])
async def test_an_outsiders_by_id_read_shed_under_load_is_no_leak(
    world: _World, tmp_path: Path, status: int, errors: bool
) -> None:
    world.shed = status
    row = await _arm(world, _args(tmp_path))
    phase = row["measured"]["phases"]["per-item-10"]
    assert phase["outsider_by_id_differs"] == {}
    assert not any("unlike a missing id" in m for m in row["misses"])
    for kind in dpi.BY_ID:
        f = phase[dpi.OUTSIDER][kind]
        assert 0 < f["ok"] < f["calls"]
        assert f["errors"] == (f["calls"] - f["ok"] if errors else 0)
        missed = [m for m in row["misses"] if m.startswith(f"per-item-10 outsider {kind}:")]
        assert bool(missed) == errors


async def test_a_session_that_cannot_be_renewed_in_a_window_is_a_failed_read(
    world: _World, tmp_path: Path
) -> None:
    pi, window = _judged(world, tmp_path)
    # Expired, with no identity provider served to sign the outsider in again.
    pi.people = arms.People(pi.run)
    pi.people.sessions[dpi.email(dpi.OUTSIDER)] = arms.Session("tok", 0.0, dpi.OUTSIDER)
    await pi.reads(window, [dpi.OUTSIDER])
    figures = window.figures(dpi.OUTSIDER)
    # The fixture's window sends 12 reads, two of each kind.
    assert {k: (f["calls"], f["ok"], f["errors"]) for k, f in figures.items()} == dict.fromkeys(
        dpi.KINDS, (2, 0, 2)
    )
    assert "p memory.search: none of 2 calls was answered" in dpi.read_misses(figures, "p")


def _paired(delta: float) -> arms.Paired:
    ok = httpx.Response(200)
    return arms.Paired.of([(i, arms.Sent(100 + delta, ok), arms.Sent(100, ok)) for i in range(20)])


def test_a_run_read_past_the_bound_fails_and_one_within_passes() -> None:
    assert arms.run_read_miss(_paired(21.0)) == "a read inside a run adds 21.0 ms at p95, over 20.0"
    assert arms.run_read_miss(_paired(19.0)) == ""
    assert arms.run_read_miss(arms.Paired.of([])) == "the paired reads answered nothing"
    by_op = {"memory.search": _paired(19.0), "search.query": _paired(21.0)}
    figures = dpi.paired_figures(_paired(20.0), by_op)
    assert figures["delta_ms"] == 20.0
    assert figures["search.query"] == {"judged": 20, "delta_ms": 21.0}


async def test_each_search_is_paired_in_a_loop_of_its_own(world: _World, tmp_path: Path) -> None:
    row = await _arm(world, _args(tmp_path))
    paired = row["measured"]["phases"]["per-item-10"]["paired"]
    # `PAIRS` is 4 in the fixture: two pairs of each search, each answered.
    assert {op: paired[op]["judged"] for op in dpi.SEARCHES} == dict.fromkeys(dpi.SEARCHES, 2)
    assert paired["pairs"] == 4
    ops = [o for _w, o, _b, h in world.sent if "paired-" in h.get("x-request-id", "")]
    assert ops[:8] == ["memory.search"] * 4 + ["search.query"] * 4


# --- what each reader is served -----------------------------------------------------------


def _judged(world: _World, tmp_path: Path) -> tuple[dpi.PerItem, dpi.Window]:
    run = _run(world)
    pi = dpi.PerItem(run, _args(tmp_path), dpi.Held(64, {}, 0.0), None)  # type: ignore[arg-type]
    pi.seeded_memories, pi.seeded_docs = ["m-1"], ["per-item/writer1/doc0"]
    pi.ids = frozenset({"m-1", "per-item/writer1/doc0"})
    asked = "missing"
    pi.never = {
        "memory.get_by_id": dpi.normalized(404, MISSING, asked),
        "knowledge.get": dpi.normalized(404, MISSING, asked),
    }
    return pi, dpi.Window()


def _served(
    window: dpi.Window,
    pi: dpi.PerItem,
    who: str,
    kind: str,
    answer: Any,
    status: int = 200,
    asked: str = "",
) -> None:
    body = {"memory_id": asked} if kind == "memory.get_by_id" else {"source_uri": asked}
    pi.judge(window, who, kind, body, httpx.Response(status, json=answer))


def test_the_outsider_served_a_canary_or_a_seeded_id_fails(world: _World, tmp_path: Path) -> None:
    pi, window = _judged(world, tmp_path)
    _served(
        window, pi, dpi.ADMITTED, "search.query", {"results": [{"content": "pi-canary-writer1-0"}]}
    )
    _served(
        window,
        pi,
        dpi.ADMITTED,
        "memory.search",
        {"results": [{"memory_key": "per-item/writer8/2"}]},
    )
    _served(window, pi, dpi.OUTSIDER, "memory.list", {"memories": [{"memory_key": "base/1"}]})
    _served(window, pi, dpi.OUTSIDER, "memory.get_by_id", MISSING, 404, "m-1")
    assert pi.judge_readers("p", window)["outsider_served"] == dict.fromkeys(
        ("memory.search", "search.query", "memory.list", "knowledge.list"), 0
    )
    assert not pi.result.misses
    _served(
        window,
        pi,
        dpi.OUTSIDER,
        "search.query",
        {"results": [{"content": "x pi-canary-writer1-3"}]},
    )
    _served(window, pi, dpi.OUTSIDER, "knowledge.list", {"rows": [{"memory_id": "m-1"}]})
    pi.judge_readers("p", window)
    assert pi.result.misses == [
        "p: per-item rows served to the outsider: {'memory.search': 0, 'search.query': 1, "
        "'memory.list': 0, 'knowledge.list': 1}"
    ]


def test_an_outsiders_by_id_answer_unlike_a_missing_ids_fails(
    world: _World, tmp_path: Path
) -> None:
    pi, window = _judged(world, tmp_path)
    for kind in ("search.query", "memory.search"):
        _served(window, pi, dpi.ADMITTED, kind, {"results": [{"content": "pi-canary-x"}]})
    _served(
        window,
        pi,
        dpi.OUTSIDER,
        "knowledge.get",
        {**MISSING, "request_id": "r-1"},
        404,
        "per-item/w/doc0",
    )
    pi.judge_readers("p", window)
    assert not pi.result.misses, "a field that differs between calls is no difference"
    _served(
        window, pi, dpi.OUTSIDER, "memory.get_by_id", {"memory_id": "m-1", "value": "v"}, 200, "m-1"
    )
    pi.judge_readers("q", window)
    assert pi.result.misses == [
        "q: a by-id read of a per-item row answered the outsider unlike a missing id: "
        "{'memory.get_by_id': 1}"
    ]


def test_the_admitted_reader_served_no_canary_fails(world: _World, tmp_path: Path) -> None:
    pi, window = _judged(world, tmp_path)
    _served(window, pi, dpi.ADMITTED, "search.query", {"results": [{"content": "words"}]})
    _served(window, pi, dpi.ADMITTED, "memory.search", {"results": [{"value": "pi-canary-a-1"}]})
    pi.judge_readers("p", window)
    assert pi.result.misses == ["p: per-item rows not served to an admitted reader (pi-docs)"]


def test_a_count_unlike_the_baseline_fails() -> None:
    answer = {
        "total": 90,
        "prefixes": [{"namespace": "pi-docs", "prefix": "base/", "documents": 900}],
        "applied": [{"field": "include_per_item", "left_out": 0, "requested": True}],
        "results": [{"score": 3}],
        "coverage": {"legs": [{"leg": "knowledge", "hits": 5, "ms": 41}]},
    }
    figures = dpi.count_figures(answer)
    assert figures == {
        "total": 90,
        "prefixes[0].documents": 900,
        "applied[0].left_out": 0,
        "coverage.legs[0].hits": 5,
    }, "a leg's time is no count"
    baseline = {"search": {"status": 200, **figures}}
    assert dpi.count_changes(baseline, baseline) == []
    moved = {"search": {**baseline["search"], "prefixes[1].documents": 3}}
    assert dpi.count_changes(baseline, moved) == ["search:prefixes[1].documents"]
    # A read refused, or answered with no count, compares nothing.
    assert not dpi.counted({"status": 422}) and not dpi.counted({"status": 200})
    assert not dpi.counted({"status": 500, "total": 1}) and not dpi.counted(None)
    assert dpi.count_changes({"search": {"status": 422}}, {"search": {"status": 200}}) == []


async def test_a_count_read_that_counts_nothing_leaves_the_count_check_unresolved(
    world: _World, tmp_path: Path
) -> None:
    world.uncounted = True
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "unresolved"
    assert "the outsider's baseline holds no count of documents" in row["unresolved"]
    assert "per-item-10: the outsider's reads hold no count of documents" in row["unresolved"]
    assert not row["misses"]


async def test_the_arm_fails_when_the_outsider_is_served_per_item_rows(
    world: _World, tmp_path: Path
) -> None:
    world.leak = True
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "fail"
    assert any("per-item rows served to the outsider" in m for m in row["misses"])


async def test_a_by_id_answer_that_finds_no_row_serves_none_and_fails_the_keepers_plane(
    world: _World, tmp_path: Path
) -> None:
    world.unfound = True
    row = await _arm(world, _args(tmp_path))
    assert row["verdict"] == "fail"
    # The fake's list pages hold no kept row, so `pi-docs` serves the keeper none at all.
    assert row["misses"] == ["per-item-kept: kept rows not served to their person (pi-docs)"]
    served = row["measured"]["keeper"]["kept_served"]
    assert served[dpi.DOCS_NS] == 0 < served[dpi.MEM_NS]
    admitted = row["measured"]["phases"]["per-item-10"][dpi.ADMITTED]
    assert admitted["knowledge.get"]["per_item_served"] == 0
    assert admitted["memory.get_by_id"]["per_item_served"] > 0
    pi, window = _judged(world, tmp_path)
    _served(
        window, pi, dpi.ADMITTED, "memory.get_by_id", {"found": False, "memory_id": ""}, 200, "m-1"
    )
    assert not window.served[(dpi.ADMITTED, "memory.get_by_id")]


# --- the setting --------------------------------------------------------------------------


async def test_the_kept_limit_is_put_back_with_expected_even_when_the_arm_raises(
    world: _World, tmp_path: Path
) -> None:
    run = _run(world)
    entry = world.settings[dpi.KEPT_MAX]
    async with httpx.AsyncClient(base_url=BASE, transport=run.transport) as http:
        pi = dpi.PerItem(run, _args(tmp_path), dpi.Held(64, dict(entry), 0.0), http)
        with pytest.raises(RuntimeError, match="the arm failed"):
            async with dpi.kept_limit(pi):
                raise RuntimeError("the arm failed")
    sets = world.ops("admin/settings.set")
    assert sets == [
        {"name": dpi.KEPT_MAX, "value": dpi.KEPT_ITEMS, "expected": 2048},
        {"name": dpi.KEPT_MAX, "expected": dpi.KEPT_ITEMS, "value": 2048},
    ]
    world.sent.clear()
    entry = {"name": dpi.KEPT_MAX, "value": 1024, "source": "default"}
    async with httpx.AsyncClient(base_url=BASE, transport=run.transport) as http:
        pi = dpi.PerItem(run, _args(tmp_path), dpi.Held(64, entry, 0.0), http)
        async with dpi.kept_limit(pi):
            pass
    assert world.ops("admin/settings.set")[-1] == {
        "name": dpi.KEPT_MAX,
        "expected": dpi.KEPT_ITEMS,
        "clear": True,
    }


async def test_a_set_of_the_kept_limit_with_no_answer_is_put_back_and_a_refused_one_is_not(
    world: _World, tmp_path: Path
) -> None:
    sets: list[dict[str, Any]] = []
    answers: list[Any] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sets.append(json.loads(request.content))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={"detail": {"code": "CONFLICT", "message": "moved"}})

    entry = dict(world.settings[dpi.KEPT_MAX])
    # The set may have landed: it is put back, and the 409 that says it did not is no miss.
    answers[:] = [httpx.ReadTimeout("no answer"), 409]
    async with httpx.AsyncClient(base_url=BASE, transport=httpx.MockTransport(handle)) as http:
        pi = dpi.PerItem(_run(world), _args(tmp_path), dpi.Held(64, entry, 0.0), http)
        with pytest.raises(dpi.Withhold, match="failed: ReadTimeout"):
            async with dpi.kept_limit(pi):
                pytest.fail("the block ran without the limit")
        assert sets[-1] == {"name": dpi.KEPT_MAX, "expected": dpi.KEPT_ITEMS, "value": 2048}
        assert not pi.result.misses
        # A set refused did not land: nothing is put back.
        sets.clear()
        answers[:] = [409]
        with pytest.raises(dpi.Withhold, match="answered 409"):
            async with dpi.kept_limit(pi):
                pytest.fail("the block ran without the limit")
        assert len(sets) == 1 and not pi.result.misses


async def test_the_kept_limit_is_put_back_when_cancelled_while_it_is_served(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(world)
    entry = world.settings[dpi.KEPT_MAX]
    waiting = asyncio.Event()
    sleep = asyncio.sleep

    async def refresh_wait(seconds: float, *args: Any) -> Any:
        if seconds == 60.0:  # the refresh wait, which begins once the limit is raised
            waiting.set()
        return await sleep(seconds, *args)

    monkeypatch.setattr(asyncio, "sleep", refresh_wait)
    async with httpx.AsyncClient(base_url=BASE, transport=run.transport) as http:
        held = dpi.Held(64, dict(entry), 60.0)
        pi = dpi.PerItem(run, _args(tmp_path), held, http)

        async def raised() -> None:
            async with dpi.kept_limit(pi):
                raise AssertionError("cancelled in the refresh wait, before the block")

        task = asyncio.create_task(raised())
        await asyncio.wait_for(waiting.wait(), 10)
        assert len(world.ops("admin/settings.set")) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert world.ops("admin/settings.set")[-1] == {
        "name": dpi.KEPT_MAX,
        "expected": dpi.KEPT_ITEMS,
        "value": 2048,
    }


def test_the_arms_wall_time_is_its_three_windows() -> None:
    assert dpi.wall_s(SimpleNamespace()) == 3 * (dpi.READ_S + 2 * dpi.PAIRS / dpi.PAIR_RATE)
    assert arms.wall(dpi.wall_s(SimpleNamespace())) == "1.1 h"
