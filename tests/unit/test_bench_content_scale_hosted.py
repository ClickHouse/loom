"""bench/content_scale_hosted.py: rung H1 refused without what its spend, its services'
drop, its corpus and its filtered draws need, the corpus loaded with the load waiting at
each checkpoint and the namespace-wide rows counted apart, each namespace's documents and
groups as the deal gives them, the real corpus's held-out queries and batches, the
filtered draws over one ranking and one probe order a layout, each statement's round as
the query log names its tables, the hedges, the latency figures the gate lines read with
the timed passes unhedged, the GET rate at the I/O pool's width, the burst, and the
services stopped then deleted last named first, a refused delete tried again, on the way
out whether the run ended or failed, or kept and dropped later. Fakes stand in for the
services: no server and no spend."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import asdict
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from bench import content_scale as cli
from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_slices as slices
from server.core import ch, pg
from server.embedding import content as content_embedding
from server.knowledge.app import content_search
from server.knowledge.domain.vector_lists import SliceStats
from server.knowledge.store import vector_codes
from server.settings import settings
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector
from tests.unit.test_bench_content_scale_gates import passing_model

SPEC = corpus.Spec(seed=4, dims=8, topics=8, words=6)
READY = ["--cloud-org", "org-1", "--service", "svc-w", "--service", "svc-s", "--hourly-usd", "9"]


def _args(*extra: str) -> Any:
    return cli.parser().parse_args(["run", "--rung", "H1", "--out", "h1.json", *extra])


@pytest.fixture
def cloud_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, f"{name.lower()}-value")
    monkeypatch.setattr(pg, "enabled", lambda: True)


def _run(**args: Any) -> hosted.Run:
    queries = corpus.queries(SPEC, 3)

    async def batches() -> AsyncIterator[list[corpus.Document]]:
        for docs in corpus.batches(SPEC, 40, 8):
            yield docs

    defaults = {"latency_queries": 3, "burst_seconds": 0.1, "burst_concurrency": 3}
    namespace = SimpleNamespace(**{**defaults, **args})
    entries: Any = {ns: SimpleNamespace(ns_id=i, org_id=1) for i, ns in enumerate(load.NAMESPACES)}
    source = hosted.Source(fits.GENERATOR, queries, batches)
    model = gates.Model(narrowest_draws=2)
    return hosted.Run(namespace, 1, entries, hosted.layouts(40), source, model, io_pool=4)


# --- refusal ------------------------------------------------------------------------------
def _file(tmp_path: Any, name: str, content: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(content))
    return str(path)


@pytest.mark.usefixtures("cloud_key")
def test_a_run_is_refused_until_its_drop_its_price_its_corpus_and_its_model_are_named(
    tmp_path, monkeypatch
) -> None:
    model = _file(tmp_path, "model.json", {"narrowest_draws": 40})
    ready = [*READY, "--texts", "c.jsonl"]
    assert hosted.refusal(_args(*ready)) == (
        "the filtered leg draws rung L's count at f = 0.001 from the model file: --model"
    )
    no_draws = _file(tmp_path, "empty.json", {})
    assert "--model" in hosted.refusal(_args(*ready, "--model", no_draws))
    assert hosted.refusal(_args(*ready, "--model", model)) is None
    assert hosted.refusal(_args(*ready, "--leg", "growth", "--leg", "latency")) is None
    assert "does not resume" in hosted.refusal(_args(*ready, "--model", model, "--resume"))
    assert "--texts" in hosted.refusal(_args(*READY, "--model", model))

    generator = [*READY, "--corpus", "generator", "--model", model]
    assert "--rig" in hosted.refusal(_args(*generator))
    spec = asdict(corpus.Spec(seed=3))
    checked = [{"name": "rows for recall 0.95", "verdict": "pass", "detail": ""}]
    rig = _file(tmp_path, "rig.json", {"spec": spec, "generator_check": checked})
    assert hosted.refusal(_args(*generator, "--rig", rig)) is None
    unchecked = _file(tmp_path, "unchecked.json", {"spec": spec, "generator_check": []})
    assert hosted.refusal(_args(*generator, "--rig", unchecked)) == (
        "the rig ran without real vectors, so its generator is unchecked: a corpus drawn "
        "from it is not evidence"
    )

    assert "--hourly-usd" in hosted.refusal(_args(*READY[:-2], "--texts", "c.jsonl"))
    assert "--cloud-org and --service" in hosted.refusal(_args("--hourly-usd", "9"))
    monkeypatch.delenv(hosted.CLOUD_KEY[1])
    assert hosted.CLOUD_KEY[1] in hosted.refusal(_args(*ready))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "LOOM_PG_DSN" in hosted.refusal(_args(*ready))


def test_every_leg_runs_unless_some_are_named() -> None:
    assert hosted.legs(_args()) == hosted.LEGS == gates.LEGS["H1"]
    assert hosted.legs(_args("--leg", "latency")) == ("latency",)


# --- the corpus ---------------------------------------------------------------------------
async def test_the_load_waits_at_each_checkpoint_and_counts_namespace_wide_rows_apart(
    monkeypatch, capsys
) -> None:
    async def write_batch(entry, docs, layout):
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    run = _run()
    run.layouts = {ns: corpus.Layout(40, fixed_groups=4, wide_every=4) for ns in load.NAMESPACES}
    seen: list[tuple[int, int]] = []

    async def at_mark(n: int) -> None:
        fixed = run.group_rows[hosted.FIXED]
        seen.append((n, sum(fixed.values()) + run.wide_rows[hosted.FIXED]))

    loaded = await hosted.load_corpus(run, (12, 4, 10**9), at_mark)

    docs = list(corpus.documents(SPEC, 0, 40))
    assert loaded["documents"] == 40
    assert loaded["chunks"] == sum(len(d.texts) for d in docs)
    assert "counts" not in loaded
    assert [n for n, _ in seen] == [4, 12]
    assert all(rows >= n for n, rows in seen)
    assert "checkpoints not reached: [1000000000]" in capsys.readouterr().err
    assert sum(run.wide_rows.values()) > 0
    for ns in load.NAMESPACES:
        mine = [d for d in docs if load.namespace_of(d.index) == ns]
        want: Counter[int] = Counter()
        wide = 0
        for d in mine:
            g = run.layouts[ns].group_of(d.index)
            if g is None:
                wide += len(d.texts)
            else:
                want[g] += len(d.texts)
        assert run.group_rows[ns] == want
        assert run.wide_rows[ns] == wide


@pytest.mark.parametrize("documents", [800, 797])
def test_each_namespace_holds_the_documents_the_deal_gives_it(documents) -> None:
    dealt = hosted.dealt(documents)

    assert dealt == Counter(load.namespace_of(d) for d in range(documents))
    found = hosted.layouts(documents)
    n = dealt[hosted.PROPORTIONAL]
    assert found[hosted.PROPORTIONAL] == corpus.Layout(n, fixed_groups=-(-n // hosted.PER_GROUP))
    assert {found[ns] for ns in load.NAMESPACES[:-1]} == {corpus.Layout(documents)}


def test_the_first_namespace_holds_three_documents_in_ten() -> None:
    dealt = hosted.dealt(800)

    assert dealt[hosted.FIXED] == 240
    assert hosted.layouts(800)[hosted.PROPORTIONAL].groups == 8


async def test_the_real_corpus_holds_out_documents_of_distinct_first_words(
    tmp_path, monkeypatch
) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    monkeypatch.setattr(content_embedding, "content_embedder", lambda model: embedder)
    texts = [
        "alpha beta gamma delta epsilon zeta eta",
        "",
        "alpha beta gamma delta epsilon zeta theta",  # the same first words: skipped
        "iota kappa lambda mu nu xi omicron",
        "first loaded document",
        "   ",
        "second loaded document",
        "third loaded document",
    ]
    path = tmp_path / "corpus.jsonl"
    path.write_text("".join(json.dumps({"text": t}) + "\n" for t in texts))

    source = await hosted.real_source(path, "m", total=3, count=2, batch=2, concurrency=2)

    assert source.name == fits.SELF_HOSTED
    assert [(q.index, q.text) for q in source.queries] == [
        (0, "alpha beta gamma delta epsilon zeta"),
        (3, "iota kappa lambda mu nu xi"),
    ]
    assert np.allclose(np.linalg.norm(source.queries[0].vector), 1.0)
    batches = [b async for b in source.batches()]
    assert [[d.index for d in b] for b in batches] == [[4, 6], [7]]
    first = batches[0][0]
    assert first.texts == ("first loaded document",)
    assert first.vectors.shape == (1, 8)
    want = corpus.unit(np.asarray([unit_vector("first loaded document", 8)], dtype=np.float32))
    assert np.allclose(first.vectors, want)

    with pytest.raises(SystemExit, match="ran out with 1 documents"):
        source = await hosted.real_source(path, "m", total=4, count=2, batch=3, concurrency=1)
        [b async for b in source.batches()]
    with pytest.raises(SystemExit, match="holds 5 documents to hold out, 6 needed"):
        await hosted.real_source(path, "m", total=1, count=6, batch=1, concurrency=1)


# --- the filtered draws -------------------------------------------------------------------
async def test_filtered_draws_take_each_shares_count_and_read_the_servers_share(
    monkeypatch,
) -> None:
    run = _run(seed=0)
    held = 50  # namespace-wide rows every reader reads, under the narrowest share
    for ns in (hosted.FIXED, hosted.PROPORTIONAL):
        run.group_rows[ns] = Counter({g: 10 for g in range(10_000)})
        run.wide_rows[ns] = held
    total = 10 * 10_000 + held
    lists = SimpleNamespace(total=total)
    depths: list[int] = []
    probe_orders: list[Any] = []
    reached = np.asarray([[[0.5, 1.0], [10.0, 30.0]]], dtype=np.float32)
    short = np.asarray([[[0.5, 0.6], [10.0, 30.0]]], dtype=np.float32)
    answers = iter([reached, None, short] * 100)

    async def lists_of(run_: Any, ns: str) -> Any:
        return run.entries[ns], lists

    async def clients(run_: Any) -> Any:
        return "search", "writer"

    async def top_rows(client, entry, lists_, queries, depth):
        depths.append(depth)
        return ["ranked"]

    def orders(lists_: Any, queries: np.ndarray) -> Any:
        probe_orders.append(object())
        return probe_orders[-1]

    def records(lists_, orders_, ranked, groups):
        assert orders_ is probe_orders[-1] and ranked == ["ranked"]
        return next(answers)

    async def slice_stats(client, org_id, models, scope):
        [ns_id] = models
        return {ns_id: SliceStats(ns_id, "m", 4, 10_000, 3_000)}

    async def readable_groups(client, org_id, ns_id, scope):
        return frozenset({1})

    monkeypatch.setattr(hosted, "_lists", lists_of)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(slices, "top_rows", top_rows)
    monkeypatch.setattr(slices, "orders", orders)
    monkeypatch.setattr(slices, "records", records)
    monkeypatch.setattr(vector_codes, "slice_stats", slice_stats)
    monkeypatch.setattr(slices, "readable_groups", readable_groups)
    for entry in run.entries.values():
        entry.models = ("m",)

    found = await hosted.filtered(run, np.random.default_rng(0))

    # One ranking and one probe order a layout, for every draw of every share.
    assert depths == [slices.depth_for(gates.NARROWEST)] * 2
    assert len(probe_orders) == 2
    assert [(r["layout"], r["share"]) for r in found] == [
        (layout, share) for layout in gates.GROUP_LAYOUTS for share in gates.FILTERED_SHARES
    ]
    for r in found:
        want = 2 if r["share"] == gates.NARROWEST else gates.FILTERED_DRAWS[r["share"]]
        assert len(r["draws"]) == want
        for d in r["draws"]:
            assert d["share_read"] == 0.3
            read = d["groups"] * 10 + held
            assert abs(read - r["share"] * total) <= corpus.SHARE_TOLERANCE * r["share"] * total
    draws = [d for r in found for d in r["draws"]]
    assert [(d["rows"], d["past_ranking"]) for d in draws[:3]] == [
        (30.0, False),
        (None, True),
        (None, False),
    ]


# --- latency ------------------------------------------------------------------------------
def _statement(host: str, round_: str | None, start_us: int, ms: float = 10.0, gets: int = 1):
    return hosted.Statement(host, round_, ms, gets, start_us)


def test_each_statements_round_is_the_first_of_its_tables_by_the_rounds_order() -> None:
    assert hosted.round_of(["ladder.vectors"]) == "vectors"
    assert hosted.round_of(["ladder.postings", "ladder.vector_codes"]) == "candidates"
    assert hosted.round_of(["ladder.segments", "ladder.heads"]) == "heads"
    assert hosted.round_of(["ladder.chunk_terms"]) == "completion"
    assert hosted.round_of(["system.one"]) is None
    assert hosted.round_of([]) is None


def test_a_hedge_is_a_statement_of_a_round_sent_while_another_still_ran() -> None:
    searches = [
        # Overlapping candidate statements on two replicas, then one on the first's.
        [
            _statement("a", "candidates", 0),
            _statement("b", "candidates", 5_000),
            _statement("a", "candidates", 8_000),
        ],
        # Statements of different rounds overlapping, and one after its round's ended.
        [
            _statement("a", "heads", 0),
            _statement("a", "vectors", 1_000),
            _statement("a", "heads", 20_000),
        ],
    ]

    assert hosted.hedges(searches) == {"sent": 2, "same_replica": 1}


async def test_a_passs_statements_are_read_from_every_replica_by_its_tag(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    run: dict[str, Any] = {}

    class Client:
        async def execute(self, sql: str) -> None:
            run["flush"] = sql

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            run["sql"], run["params"] = sql, params
            row = {"host": "r1", "ms": 12, "gets": 3, "start_us": 100}
            return [
                {**row, "search": 0, "tables": ["d.vectors"]},
                {**row, "search": 0, "tables": ["d.postings"]},
                {**row, "search": 2, "tables": ["d.heads"], "host": "r2"},
            ]

    found = await hosted.statements(Client(), "p1")

    assert run["flush"] == "SYSTEM FLUSH LOGS ON CLUSTER 'ladder'"
    assert "clusterAllReplicas('ladder', system.query_log)" in run["sql"]
    assert run["params"] == {
        "prefix": "content-ladder:p1:",
        "pattern": "content-ladder:p1:([0-9]+)",
    }
    assert hosted.tag_of("p1", 7) == "content-ladder:p1:7"
    assert found == {
        0: [
            _statement("r1", "vectors", 100, 12.0, 3),
            _statement("r1", "candidates", 100, 12.0, 3),
        ],
        2: [_statement("r2", "heads", 100, 12.0, 3)],
    }


async def test_the_io_pool_width_is_read_from_the_search_services_settings() -> None:
    class Client:
        async def query_all(self, sql: str) -> list[dict[str, Any]]:
            assert "system.server_settings" in sql and "max_io_thread_pool_size" in sql
            return [{"width": 100}]

    assert await hosted.io_pool_width(Client()) == 100


async def test_the_latency_leg_times_unhedged_passes_and_reads_hedges_where_they_run(
    monkeypatch,
) -> None:
    run = _run()
    hedging = content_search._percentile
    passes: list[tuple[str, tuple[str, ...], load.Cache, int, bool]] = []

    async def timed(run_, cls, texts, cache):
        hedged = content_search._percentile is hedging
        passes.append((cls, tuple(texts), cache, settings.content_candidate_threads, hedged))
        start = 0
        out = []
        for _ in texts:
            found = [_statement("r1", name, start) for name in ("vectors", "heads", "candidates")]
            # A hedge of the candidate statement on another replica.
            out.append(hosted.Timed(50.0, [*found, _statement("r2", "candidates", start + 1)]))
            start += 100_000
        return out

    seen: dict[str, bool] = {}

    async def cold_gets(run_, texts):
        seen["cold_gets"] = content_search._percentile is hedging
        return 3000.0

    async def burst(run_, texts):
        seen["burst"] = content_search._percentile is hedging
        hedge = [_statement("a", "candidates", 0), _statement("a", "candidates", 1)]
        return {"p99_ms": {c: 100.0 for c in gates.CLASSES}, "to_serve_s": 30.0}, [
            hosted.Timed(0.0, hedge)
        ]

    monkeypatch.setattr(hosted, "timed", timed)
    monkeypatch.setattr(hosted, "cold_gets", cold_gets)
    monkeypatch.setattr(hosted, "burst", burst)
    before = settings.content_candidate_threads

    found = await hosted.latency(run)

    threads = [t for _, _, _, t, _ in passes[1:7]]
    assert threads == list(gates.HOSTED_THREADS)
    assert settings.content_candidate_threads == before
    assert content_search._percentile is hedging
    cold_start = passes[-len(gates.CLASSES) :]
    assert [p[2] for p in cold_start] == [load.Cache.COLD] * len(gates.CLASSES)
    assert all(p[4] for p in cold_start)  # a replica just started hedges as the server does
    assert not any(p[4] for p in passes[: -len(gates.CLASSES)])
    assert seen == {"cold_gets": False, "burst": True}
    texts = tuple(q.text for q in run.source.queries)
    lexical = [p for p in passes if p[1] != texts]
    assert {len(t.split()) for p in lexical for t in p[1]} == {1, 3}
    assert {p[2] for p in passes} == set(load.Cache)
    assert [r["round"] for r in found["rounds"]] == list(gates.HOSTED_ROUNDS)
    # The hedges of the burst and the cold starts alone: none of the timed passes'.
    assert found["hedges"] == {"sent": 1 + len(gates.CLASSES) * len(texts), "same_replica": 1}
    assert (found["gets_a_second"], found["io_pool_width"]) == (3000.0, 4)
    model = gates.Model.from_json(passing_model())
    line = gates.hosted_latency({"latency": found}, model)
    assert not [c for c in line.checks if c.detail == "not measured"]
    assert "GETs a second a replica at 4 I/O threads" in {c.name for c in line.checks}


async def test_the_get_rate_comes_from_cold_rounds_at_the_io_pools_width(monkeypatch) -> None:
    run = _run(burst_seconds=1.0)
    clock = [0.0]
    in_flight = [0, 0]
    drops: list[load.Cache] = []
    searched: list[tuple[str, str]] = []

    async def drop_caches(run_: Any, cache: load.Cache) -> None:
        drops.append(cache)
        clock[0] += 0.5  # the drops' time is left out of the rate's

    async def search(run_, cls, text, tag):
        in_flight[0] += 1
        in_flight[1] = max(in_flight)
        await asyncio.sleep(0)
        in_flight[0] -= 1
        searched.append((text, tag))
        clock[0] += 0.01
        return 100.0

    async def statements(client, pass_id):
        assert {tag.rsplit(":", 1)[0] for _, tag in searched} == {f"content-ladder:{pass_id}"}
        return {
            0: [_statement("a", "candidates", 0, gets=10)],
            1: [_statement("b", "candidates", 0, gets=8), _statement("b", "heads", 0, gets=4)],
        }

    async def clients(run_: Any) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(hosted, "drop_caches", drop_caches)
    monkeypatch.setattr(hosted, "searched", search)
    monkeypatch.setattr(hosted, "statements", statements)
    monkeypatch.setattr(hosted, "_clients", clients)

    rate = await hosted.cold_gets(run, ["a", "b", "c"])

    # Two rounds of 4 searches at once before the deadline, 0.04 s of searching each.
    assert drops == [load.Cache.COLD_DATA] * 2
    assert in_flight[1] == 4
    assert [text for text, _ in searched] == ["a", "b", "c", "a", "b", "c", "a", "b"]
    assert rate == pytest.approx(12 / 0.08)


async def test_a_burst_counts_its_replicas_and_returns_its_searches(monkeypatch) -> None:
    run = _run()
    clock = [0.0]
    counts = iter([2, 2, 3])
    searched: list[tuple[str, str]] = []

    async def search(run_, cls, text, tag):
        searched.append((cls, tag))
        clock[0] += 0.02
        await asyncio.sleep(0)
        return 100.0 + 10 * len(searched)

    async def replicas(client) -> int:
        clock[0] += 0.001
        return next(counts, 3)

    async def statements(client, pass_id):
        return {
            0: [_statement("a", "candidates", 0, gets=10)],
            1: [_statement("b", "candidates", 0, gets=8), _statement("b", "heads", 0, gets=4)],
        }

    async def nothing(*_: Any) -> None:
        return None

    async def clients(run_: Any) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(hosted, "REPLICAS_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "searched", search)
    monkeypatch.setattr(hosted, "replicas", replicas)
    monkeypatch.setattr(hosted, "statements", statements)
    monkeypatch.setattr(hosted, "drop_caches", nothing)
    monkeypatch.setattr(hosted, "_clients", clients)

    section, found = await hosted.burst(run, ["a b", "c d"])

    started = 0.001  # the clock once the replicas were first counted
    assert section["to_serve_s"] == pytest.approx(0.062 - started, abs=0.03)
    assert set(section["p99_ms"]) == set(gates.CLASSES)
    assert {cls for cls, _ in searched} == set(gates.CLASSES)
    assert len({tag.rsplit(":", 1)[0] for _, tag in searched}) == 1
    assert [len(t.statements) for t in found] == [1, 2]


# --- the services -------------------------------------------------------------------------
def _cloud(
    states: dict[str, list[str]],
    failing: set[str],
    seen: list[tuple[str, str]],
    primary: str | None = None,
    undeletable: frozenset[str] = frozenset(),
):
    """The Cloud API: `failing` services answer 500, `undeletable` ones answer 500 to a
    delete, and `primary` refuses its delete while another service of the warehouse
    stands."""
    standing = set(states)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/organizations/org-1/services/")
        service = path.split("/")[0]
        seen.append((request.method, path))
        assert request.headers["authorization"].startswith("Basic ")
        if service in failing:
            return httpx.Response(500, json={"error": "down"})
        if request.method == "PATCH":
            assert json.loads(request.content) == {"command": "stop"}
            return httpx.Response(200, json={"result": {}})
        if request.method == "GET":
            left = states[service]
            state = left.pop(0) if len(left) > 1 else left[0]
            return httpx.Response(200, json={"result": {"state": state}})
        if service in undeletable:
            return httpx.Response(500, json={"error": "down"})
        if service == primary and standing - {service}:
            return httpx.Response(409, json={"error": "delete the other services first"})
        standing.discard(service)
        return httpx.Response(200, json={"result": {}})

    return httpx.MockTransport(handler)


@pytest.mark.usefixtures("cloud_key")
async def test_each_service_is_stopped_then_deleted_last_named_first(monkeypatch, capsys) -> None:
    monkeypatch.setattr(hosted, "STOP_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-w": ["stopping", "stopping", "stopped"], "svc-s": ["stopped"]}
    transport = _cloud(states, {"svc-x"}, seen, primary="svc-w")

    left = await hosted.drop_services("org-1", ["svc-w", "svc-x", "svc-s"], transport)

    assert left == ["svc-x"]
    assert seen == [
        ("PATCH", "svc-w/state"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
        ("PATCH", "svc-x/state"),
        ("PATCH", "svc-s/state"),
        ("GET", "svc-s"),
        ("DELETE", "svc-s"),
        ("DELETE", "svc-w"),
    ]
    assert "service svc-x: HTTPStatusError" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_key")
async def test_a_primary_named_last_is_deleted_once_the_others_are_gone(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "STOP_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-r": ["stopped"], "svc-q": ["stopped"], "svc-p": ["stopped"]}
    transport = _cloud(states, set(), seen, primary="svc-p")

    left = await hosted.drop_services("org-1", ["svc-r", "svc-q", "svc-p"], transport)

    assert left == []
    deletes = [path for method, path in seen if method == "DELETE"]
    assert deletes == ["svc-p", "svc-q", "svc-r", "svc-p"]


@pytest.mark.usefixtures("cloud_key")
async def test_deletes_refused_with_no_progress_are_left(monkeypatch, capsys) -> None:
    monkeypatch.setattr(hosted, "STOP_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-p": ["stopped"], "svc-q": ["stopped"]}
    # svc-q stops, then fails its delete: svc-p waits on it.
    transport = _cloud(states, set(), seen, primary="svc-p", undeletable=frozenset({"svc-q"}))

    left = await hosted.drop_services("org-1", ["svc-p", "svc-q"], transport)

    assert sorted(left) == ["svc-p", "svc-q"]
    assert [path for method, path in seen if method == "DELETE"] == ["svc-q", "svc-p"]
    err = capsys.readouterr().err
    assert "service svc-p: HTTPStatusError" in err and "service svc-q: HTTPStatusError" in err


@pytest.mark.usefixtures("cloud_key")
async def test_a_service_that_never_stops_is_left_and_not_deleted(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "STOP_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "STOP_WAIT_S", -1.0)
    seen: list[tuple[str, str]] = []

    left = await hosted.drop_services(
        "org-1", ["svc-w"], _cloud({"svc-w": ["stopping"]}, set(), seen)
    )

    assert left == ["svc-w"]
    assert ("DELETE", "svc-w") not in seen


@pytest.fixture
def stubbed_stack(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Rung H1's stack stubbed out: the drops it asks for, each leaving the search
    service."""
    dropped: list[tuple[str, list[str]]] = []

    async def nothing(*_: Any) -> None:
        return None

    async def register(stack: load.Stack) -> int:
        return 3

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[None]:
        yield

    async def drop(org: str, services: list[str]) -> list[str]:
        dropped.append((org, list(services)))
        return ["svc-s"]

    monkeypatch.setattr(pg, "open_pool", nothing)
    monkeypatch.setattr(pg, "close_pool", nothing)
    cell = SimpleNamespace(connect=nothing, disconnect=nothing)
    monkeypatch.setattr(ch, "get_client", lambda: cell)
    monkeypatch.setattr(ch, "disconnect_content_shard_clients", nothing)
    monkeypatch.setattr(load, "register", register)
    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(hosted, "drop_services", drop)
    return dropped


def _spent(hours: float = 0.0) -> dict[str, Any]:
    what = "rung H1, real corpus, growth, filtered, latency"
    return {"what": what, "hours": hours, "dollars": round(hours * 9, 2)}


async def test_a_run_that_fails_saves_what_it_measured_and_drops_its_services(
    stubbed_stack, monkeypatch, capsys
) -> None:
    saved: list[dict[str, Any]] = []

    async def failing(args, shard, results, save, keep) -> None:
        results["loaded"] = {"documents": 10}
        save(dict(results))
        raise RuntimeError("the filtered leg failed")

    monkeypatch.setattr(hosted, "_on_stack", failing)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1")

    with pytest.raises(RuntimeError, match="the filtered leg failed"):
        await hosted.rung_h1(args, lambda r: saved.append(json.loads(json.dumps(r))), list)

    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]
    assert saved == [
        {"rung": "H1", "loaded": {"documents": 10}},
        {"rung": "H1", "loaded": {"documents": 10}, "spend": [_spent()]},
    ]
    err = capsys.readouterr().err
    assert "spend: 0.00 dollars over 0.00 h" in err
    assert "services NOT dropped, drop them by hand: svc-s" in err


async def test_a_run_that_ends_saves_its_results_and_spend_and_keeps_its_points(
    stubbed_stack, monkeypatch
) -> None:
    saved: list[dict[str, Any]] = []
    kept: list[Any] = []
    point = (fits.Point(fits.SELF_HOSTED, 1e5, np.zeros((1, 2, 1), dtype=np.float32)), {})

    async def ended(args, shard, results, save, keep) -> None:
        assert shard == 3
        keep([point])
        results["latency"] = {"head_check_ms": 4.0}

    monkeypatch.setattr(hosted, "_on_stack", ended)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1")

    results = await hosted.rung_h1(args, saved.append, kept.append)

    assert results == {"rung": "H1", "latency": {"head_check_ms": 4.0}, "spend": [_spent()]}
    assert saved == [results]
    assert kept == [[point]]
    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]


async def test_kept_services_are_dropped_later_with_the_hours_they_were_kept(
    stubbed_stack, monkeypatch, capsys
) -> None:
    async def ended(args, shard, results, save, keep) -> None:
        return None

    monkeypatch.setattr(hosted, "_on_stack", ended)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1", "--keep-services")

    results = await hosted.rung_h1(args, lambda _: None, lambda _: None)

    assert stubbed_stack == []
    kept = results["kept"]
    assert (kept["cloud_org"], kept["services"], kept["hourly_usd"]) == (
        "org-1",
        ["svc-w", "svc-s"],
        9.0,
    )
    assert "drop them with `content_scale.py drop`" in capsys.readouterr().err

    # Two hours on, the drop leaves the search service: it stays kept from then.
    now = kept["at"] + 7200
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now))
    assert await hosted.drop_kept(results) == ["svc-s"]
    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]
    assert results["spend"][1] == {
        "what": "services kept for the rung's suites",
        "hours": 2.0,
        "dollars": 18.0,
    }
    assert results["kept"] == {**kept, "services": ["svc-s"], "at": now}

    async def all_dropped(org: str, services: list[str]) -> list[str]:
        stubbed_stack.append((org, list(services)))
        return []

    monkeypatch.setattr(hosted, "drop_services", all_dropped)
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now + 360))
    assert await hosted.drop_kept(results) == []
    assert stubbed_stack[-1] == ("org-1", ["svc-s"])
    assert results["spend"][2]["hours"] == 0.1
    assert "kept" not in results


@pytest.mark.usefixtures("cloud_key")
def test_a_drop_is_refused_without_kept_services_or_a_key(monkeypatch) -> None:
    assert hosted.drop_refusal({"rung": "H1"}) == "the run kept no services"
    assert hosted.drop_refusal({"kept": {}}) is None
    monkeypatch.delenv(hosted.CLOUD_KEY[0])
    assert hosted.CLOUD_KEY[0] in hosted.drop_refusal({"kept": {}})
