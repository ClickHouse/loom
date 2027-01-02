"""bench/documents_scale.py: the own-store check, the loader's columns, the bars and the
"not built" answer. No server, no store, no spend."""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from bench import documents_scale as ds
from bench.documents_scale_corpus import CorpusSpec
from bench.scale_load import flush_logs
from server.core.vectors.placeholders import EMPTY_VECTOR_SQL
from server.identity.api.models import NamespaceRegisterInput
from server.insights.app.admin_models import RatelimitSetInput, SettingsListInput
from server.knowledge.api.models_source_worker import (
    BATCH_ENTRIES_MAX,
    KnowledgeSourceWorkerAttention,
    KnowledgeSourceWorkerBatchEntry,
    KnowledgeSourceWorkerBatchResult,
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
    KnowledgeSourceWorkerPutBatchInput,
    KnowledgeSourceWorkerPutBatchOutput,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceWorkerAssignInput,
    KnowledgeSourceWorkerAssignOutput,
)
from server.knowledge.domain import vector_copy
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_class import CONTENT_CLASSES
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store.chunks import build_chunk_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptClient, ddl, run
from tests.unit.clock_fake import ManualClock


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Store:
    """A ClickHouse client whose every count is `counts[table]`, whose loom.chunks
    partitions hold `parts` active parts each and whose rows of the namespaces a query
    names are in `load_parts` of them, recording its writes."""

    def __init__(
        self, counts: dict[str, int], parts: tuple[int, ...] = (1,), load_parts: int = 1
    ) -> None:
        self.counts = counts
        self.parts = parts
        self.load_parts = load_parts
        self.part_scopes: list[list[str]] = []
        self.commands: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        if "FROM system.parts" in sql:
            return _Result([(f"2026{i:02}", 1000, n) for i, n in enumerate(self.parts, 1)])
        if "uniqExact(_part)" in sql:
            self.part_scopes.append((parameters or {})["nss"])
            return _Result([(self.load_parts,)])
        table = sql.split("FROM loom.")[1].split()[0]
        return _Result([(self.counts.get(table, 0),)])

    def command(self, sql: str, **_kw: Any) -> None:
        self.commands.append(sql)


def _loaded(shape: ds.Shape, parts: tuple[int, ...] = (1,), load_parts: int = 1) -> _Store:
    """A store that holds the whole load of `shape`, merged into `load_parts` parts."""
    counts = {
        "chunks": shape.chunk_rows,
        "chunk_supersessions": shape.b_supersessions + shape.c_supersessions,
    }
    return _Store(counts, parts, load_parts)


def _run() -> ds.Run:
    return ds.Run("http://x", {}, None, ds.SIZES["fifth"], 1.0, random.Random(0), {})


def _serve(monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any]) -> None:
    """Every request the harness sends through `httpx.Client` gets `answer`."""
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
    monkeypatch.setattr(
        ds.httpx, "Client", lambda **kw: client(transport=transport, base_url=kw["base_url"])
    )


def _measured(rate: float = 1.0, p95: float = 100.0, **statement: Any) -> dict[str, Any]:
    reads = {"statements": 1, "max_read_rows": 0, "max_read_bytes": 0, "p95_ms": 1.0}
    return {"rate": rate, "p95_ms": p95, "failed": {}, "statement": {**reads, **statement}}


@pytest.mark.parametrize(
    "table", ["memory", "documents", "chunks", "chunk_ivf", "chunk_supersessions"]
)
def test_the_loader_refuses_a_clickhouse_that_holds_other_rows(table: str) -> None:
    # A defect that dropped one table's check would let the run merge and alter a store
    # that serves another organization.
    store = _Store({table: 7})
    with pytest.raises(SystemExit, match="7 .*other orgs"):
        ds.own_document_stores(store)
    ds.own_document_stores(_Store({}))  # only the harness's own rows: accepted


def test_a_partial_load_is_refused_and_a_whole_one_is_not_loaded_again() -> None:
    shape = ds.SIZES["fifth"]
    whole = _loaded(shape)
    assert ds.ensure_loaded(whole, shape) is None
    assert whole.commands == []
    with pytest.raises(SystemExit, match="start from an empty store"):
        ds.ensure_loaded(_Store({"chunks": 5}), shape)
    # A load stopped after its last chunk insert holds every chunk row, but not c's
    # supersession rows or the one merged part the legs measure on.
    stopped = _loaded(shape)
    stopped.counts["chunk_supersessions"] = shape.b_supersessions
    for partial in (stopped, _loaded(shape, load_parts=10)):
        with pytest.raises(SystemExit, match="start from an empty store"):
            ds.ensure_loaded(partial, shape)
        assert partial.commands == []
    # The `backfill` leg, and a source worker that uploads to a source in a namespace
    # the load does not use, write parts that hold no row of it: a later call still runs.
    written = _loaded(shape, parts=(1, 10))
    assert ds.ensure_loaded(written, shape) is None
    assert written.commands == []
    assert written.part_scopes == [["a", "b", "b0"]]


def test_generated_rows_have_the_columns_the_row_builder_writes() -> None:
    # Fails when `build_chunk_rows` gains a column the loader lacks: a loaded chunk would
    # then read that column's default where a served one holds a value.
    built = build_chunk_rows(
        org="o",
        namespace="n",
        source_uri="u",
        title="t",
        chunks=[Chunk(idx=0, text="x", char_start=0, section_path=(), section_idx=0)],
        contexts=["t"],
        embeddings=[[0.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=1,
        now=datetime.now(UTC),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "asserted"},
    )
    assert set(ds.CHUNK_COLUMNS) == set(built[0])
    # and its copy row, but for the columns that place it in the fresh tier
    built[0]["embedding"] = [0.0]
    (copied,) = vector_copy.copy_rows(built)
    assert set(ds.COPY_COLUMNS) == set(copied) - {"set_id", "cid", "band"}


@pytest.mark.parametrize(("namespace", "kept"), [("a", False), ("acl-" + "0" * 24, True)])
def test_a_loaded_chunk_takes_its_copy_row_first_and_no_vector_outside_a_mirror(
    namespace: str, kept: bool
) -> None:
    # A search's scans read every namespace's vectors but a derived shadow's from the copy,
    # a mirror's too, whose chunks keep theirs for its per-item read: a load without copy
    # rows would be searched as empty, and one whose chunks kept their vectors would be held
    # to the bytes of two full copies.
    store = _Store({})
    ds.insert_rows(store, namespace, "SELECT 1")
    copy, chunks, documents = store.commands
    drawn = ds.CHUNK_COLUMNS["embedding"]
    assert copy.startswith("INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, ")
    assert drawn in copy
    assert chunks.startswith("INSERT INTO loom.chunks (")
    assert (drawn in chunks, EMPTY_VECTOR_SQL in chunks) == (kept, not kept)
    assert documents.startswith("INSERT INTO loom.documents (")


class _Stored:
    """A ClickHouse client that answers the `stored-bytes` leg's reads: the `embedding`
    bytes of each table's parts, and the counts of the copy rows, the index rows and the
    chunks that keep their vector."""

    def __init__(self, stored: dict[str, int], copies: int, indexed: int, kept: int) -> None:
        self.stored, self.copies, self.indexed, self.kept = stored, copies, indexed, kept

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        if "system.parts_columns" in sql:
            return _Result(list(self.stored.items()))
        if "max(embedding_dim)" in sql:
            return _Result([(8,)])
        if "FROM loom.chunk_ivf" in sql:
            return _Result([(self.copies,)])
        if "FROM loom.chunk_vectors" in sql:
            # One count of every document graph table, a namespace's index in any of them.
            assert all(f"FROM {t})" in sql for t in DOCUMENT_INDEX.tables), sql
            return _Result([(self.indexed,)])
        assert "notEmpty(embedding)" in sql and "acl-" in sql
        return _Result([(self.kept,)])


def test_the_stored_bytes_are_held_to_one_full_copy_its_codes_and_the_index() -> None:
    run = _run()
    # 100 copy rows of 8 values: 1,600 bytes at full precision, 100 bytes of codes; 50
    # index rows, 800 bytes, over two graph tables; 10 mirror chunks that keep theirs,
    # 160 bytes.
    within = {"chunks": 160 + 16, "chunk_ivf": 1_700, "chunk_vectors": 500, "chunk_vectors_3": 300}
    row = ds.stored_bytes(replace(run, ch=_Stored(within, 100, 50, 10)), lambda r: None)
    graphs = [t.removeprefix("loom.") for t in DOCUMENT_INDEX.tables]
    assert row["misses"] == []
    assert row["stored_bytes"] == {**dict.fromkeys(["chunks", "chunk_ivf", *graphs], 0), **within}
    assert (row["copy_rows"], row["index_rows"], row["kept_rows"], row["dim"]) == (100, 50, 10, 8)
    # a chunk table that still holds the copy's vectors, and a copy twice as large
    both = {**within, "chunks": 1_760}
    row = ds.stored_bytes(replace(run, ch=_Stored(both, 100, 50, 10)), lambda r: None)
    assert [m.split(" ")[:3] for m in row["misses"]] == [
        ["the", "chunks'", "vector"],
        ["the", "vector", "bytes"],
    ]
    twice = {**within, "chunk_ivf": 3_400}
    row = ds.stored_bytes(replace(run, ch=_Stored(twice, 100, 50, 10)), lambda r: None)
    assert len(row["misses"]) == 1
    # a store with no copy row: a build that does not store the copy
    assert "not_built" in ds.stored_bytes(replace(run, ch=_Stored({}, 0, 0, 0)), lambda r: None)


def test_the_planted_literals_and_the_vocabulary_are_what_the_sql_spells() -> None:
    # The literal leg searches for what `literals` returns and every leg for words of
    # `word`: a twin that drifted from the SQL would search for text no chunk holds.
    assert len({ds.word(i) for i in range(ds.VOCABULARY)}) == ds.VOCABULARY
    assert ds.word(0) == "bababa" and "'ba','be'" in ds._WORD_SQL
    uuid, setting, code, line = ds.literals(20_000)
    assert uuid == "d9798cdf-31c0-2d86-b8b8-1cc119d94836"  # the md5 of "20000", as a UUID
    assert (setting, code) == ("max-retry-window-20000", "ERR_SCALE_20000")
    assert line == '"worker 20000 stopped after 18 retries"'
    assert set(ds.query_text(random.Random(3)).split()) <= {
        ds.word(i) for i in range(ds.VOCABULARY)
    }


def test_the_shape_is_the_declared_counts() -> None:
    full = ds.SIZES["full"]
    assert (full.a_chunks, full.largest_chunks, full.b_chunks) == (1_500_000, 500_000, 300_000)
    assert (full.b_supersessions, full.c_supersessions) == (120_000, 1_000_000)
    # a's live chunks, b's live and 600,000 retired, and b0's
    assert full.chunk_rows == 1_500_000 + 900_000 + 300_000
    rows = ds._rows_sql(0, 10, 4, 3)
    assert "if(d < 4, 0, 1 + (d - 4) % 11)" in rows and "range(15)" in rows
    # Each narrow source takes the documents after the one before it.
    narrow = ds._rows_sql(0, 10, 100, 1, narrow=(10, 1))
    assert "if(d < 100, 0, if(d < 110, 1, if(d < 111, 2, 3 + (d - 111) % 9)))" in narrow


def test_a_missed_bar_exits_non_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    # The exit code is what a caller gates on: a miss that only printed would pass.
    shape = ds.SIZES["full"]
    semantic = ds.CASES["semantic"][0]
    assert ds.judge(semantic, shape, _measured(p95=2500.0)) == []
    assert ds.judge(semantic, shape, _measured(p95=2501.0)) == ["p95 2501.0 ms is over 2,500 ms"]
    over = _measured(max_read_bytes=1024 * 1_500_000 + 1, max_read_rows=1_650_001)
    assert len(ds.judge(semantic, shape, over)) == 2  # the bytes and the rows a live chunk
    assert ds.judge(semantic, shape, _measured(statements=0)) == [
        "no statement with `ORDER BY distance ASC` ran"
    ]

    results = iter(
        [{"rates": [], "misses": ["at 1 a second: p95 over"]}, {"rates": [], "misses": []}]
    )
    monkeypatch.setattr(ds, "ch_client", lambda env: _loaded(shape))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)  # the corpus is loaded
    monkeypatch.setattr(ds, "free_server", lambda base_url, corpus=None: {"build": "b"})
    monkeypatch.setattr(ds, "bench_tokens", lambda base_url: ds.Tokens())
    monkeypatch.setattr(ds, "serves_loaded_store", lambda base_url, headers=None: None)
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate, headers=None: None)
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    monkeypatch.setattr(ds, "run_case", lambda run, case, workers, keep: next(results))
    argv = ["--size", "full", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    out = ["--out", str(tmp_path / "r.json")]
    assert ds.main([*argv, *out, "--leg", "semantic"]) == 1
    assert ds.main([*argv, *out, "--leg", "lexical"]) == 0
    # the second run kept the first one's row in the file
    assert set(json.loads((tmp_path / "r.json").read_text())["legs"]) == {"semantic", "lexical"}


def test_one_system_log_is_flushed_alone() -> None:
    # After ten searches a second a flush of every system log can outlast ClickHouse's
    # limit, which fails the leg after its searches ran: a leg flushes the query log only.
    store = _Store({})
    flush_logs(store, log="query_log")
    flush_logs(store)
    assert store.commands == ["SYSTEM FLUSH LOGS query_log", "SYSTEM FLUSH LOGS"]


def test_a_server_on_a_paid_embedder_or_another_width_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run is free: a server that would embed each query with a provider must not start it.
    health: dict[str, object] = {
        "embedding_model": "text-embedding-3-large",
        "embedding_dim_configured": 3072,
        "build_commit": "b",
        "version": "1.2.0",
    }
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="LOOM_EMBEDDING_MODEL=fake-ngram-3072"):
        ds.free_server("http://x")
    # The fake embedder takes its width from LOOM_EMBEDDING_DIM: a stock `.env` sets 384,
    # and its vectors would not be the width of the rows the run loads.
    health.update(embedding_model="fake-ngram-3072", embedding_dim_configured=384)
    with pytest.raises(SystemExit, match="at 384 dimensions.*LOOM_EMBEDDING_DIM=3072"):
        ds.free_server("http://x")
    health["embedding_dim_configured"] = 3072
    assert ds.free_server("http://x") == {
        "build": "b",
        "version": "1.2.0",
        "embedding_model": "fake-ngram-3072",
    }


def test_a_server_that_does_not_read_the_loaded_store_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # The run sets rate limits and, in `backfill`, writes documents through the server: one
    # on another ClickHouse would take them into a store the run never verified.
    sent: list[dict[str, Any]] = []
    answer: dict[str, Any] = {"results": []}

    def post(url: str, json: dict[str, Any], timeout: float, headers: Any = None) -> httpx.Response:
        sent.append({"url": url, **json})
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(ds.httpx, "post", post)
    with pytest.raises(SystemExit, match="does not read the store this run loaded"):
        ds.serves_loaded_store("http://x")
    assert sent[0]["url"] == "http://x/v1/knowledge.search"
    assert (sent[0]["org"], sent[0]["namespace"], sent[0]["top_k"]) == ("scale-docs", "a", 1)
    assert (sent[0]["search_mode"], sent[0]["rerank"]) == ("semantic", "none")

    # the run stops there: no rate limit is set through that server
    shape = ds.SIZES["fifth"]
    limits: list[float] = []
    monkeypatch.setattr(ds, "ch_client", lambda env: _loaded(shape))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)  # the corpus is loaded
    monkeypatch.setattr(ds, "free_server", lambda base_url, corpus=None: {"build": "b"})
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate, headers=None: limits.append(rate))
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(SystemExit, match="does not read the store this run loaded"):
        ds.main([*argv, "--out", str(tmp_path / "r.json")])
    assert limits == []

    answer["results"] = [{"source_uri": "src00/doc0"}]
    ds.serves_loaded_store("http://x")


def test_a_refused_tie_in_search_reports_its_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 401 from a server with auth on says nothing about the store the server reads: the
    # message names the status and the body, which hold the cause.
    refused = httpx.Response(401, json={"error": {"code": "UNAUTHENTICATED"}})
    monkeypatch.setattr(ds.httpx, "post", lambda url, json, timeout, headers=None: refused)
    with pytest.raises(SystemExit) as stopped:
        ds.serves_loaded_store("http://x")
    message = str(stopped.value)
    assert "answered 401" in message and "UNAUTHENTICATED" in message
    assert "does not read the store" not in message


def test_a_search_names_no_reranker() -> None:
    # An omitted `rerank` is the deployment default, which may be a provider's model: the
    # run is free and its bars are on the reads of an unreranked search.
    run = _run()
    for cases in ds.CASES.values():
        for case in cases:
            assert case.body(run)["rerank"] == "none", case.name


def test_a_literal_needle_is_half_absent_and_an_absent_one_is_fresh() -> None:
    run = _run()
    shape = run.shape
    over_a, in_largest, _match_all = ds.CASES["literal"]

    def planted_below(chunks: int) -> set[str]:
        return {lit for n in range(0, chunks, ds.PLANT_EVERY) for lit in ds.literals(n)}

    every = planted_below(shape.a_chunks)
    for case, chunks in ((over_a, shape.a_chunks), (in_largest, shape.largest_chunks)):
        drawn = [case.body(run)["contains"] for _ in range(2000)]
        planted = {d for d in drawn if d in every}
        absent = [d for d in drawn if d not in every]
        # a planted needle is in a chunk the case's filter keeps
        assert planted <= planted_below(chunks), case.name
        assert 900 < len(absent) < 1100, case.name
        # an absent needle is sent once, and no planted literal holds it
        assert len(set(absent)) == len(absent), case.name
        assert not any(a in lit for a in absent for lit in every), case.name


def test_ten_a_second_allows_three_times_the_bar_and_no_failure() -> None:
    shape = ds.SIZES["full"]
    hybrid = ds.CASES["hybrid"][0]
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_000.0)) == []
    assert ds.judge(hybrid, shape, _measured(rate=10.0, p95=12_001.0)) == [
        "p95 12001.0 ms is over 12,000 ms"
    ]
    failed = {**_measured(rate=10.0), "failed": {"429:RATE_LIMITED": 2}}
    assert ds.judge(hybrid, shape, failed) == ["requests failed: {'429:RATE_LIMITED': 2}"]
    # at one a second too: a leg whose every request failed has a p95 of zero
    assert ds.judge(hybrid, shape, {**failed, "rate": 1.0, "p95_ms": 0.0}) == [
        "requests failed: {'429:RATE_LIMITED': 2}"
    ]


def test_a_leg_whose_field_is_ignored_reports_not_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    # A build without the field would otherwise be measured as an unfiltered search and
    # pass or miss a bar that is not its own.
    recent = ds.CASES["recent"][0]
    assert ds.not_built(recent, {"ignored_args": ["order"], "results": []}, set()) == (
        "the build ignores order"
    )
    assert ds.not_built(recent, {"results": []}, set()) == ""
    hit_read = ds.CASES["hit-read"][0]
    assert ds.not_built(hit_read, {"results": [{"source_uri": "u"}]}, set()) == (
        "a hit carries no source_modified_at"
    )
    purge = ds.CASES["purge"][0]
    assert "not registered" in ds.not_built(purge, {"results": []}, {"knowledge_ingest"})
    assert ds.not_built(purge, {"results": []}, {ds.PURGE_WORKER}) == ""
    # the workers are the server's own, not those of the checkout the harness runs from
    status = {"workers": {"knowledge_ingest": {"enabled": True}}, "store": {}}
    asked: list[str] = []

    def get(url: str, timeout: float, headers: Any = None) -> httpx.Response:
        asked.append(url)
        return httpx.Response(200, json=status, request=httpx.Request("GET", url))

    monkeypatch.setattr(ds.httpx, "get", get)
    assert ds.registered_workers("http://x") == {"knowledge_ingest"}
    assert asked == ["http://x/v1/admin/workers.status"]

    # the whole leg, against a server that answers the probe with the field ignored
    _serve(monkeypatch, {"results": [], "ignored_args": ["order"]})
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["recent"], str(tmp_path / "r.json"), result) == 0
    assert "recent: not built (the build ignores order)" in capsys.readouterr().out
    assert result["legs"]["recent"] == {"not_built": "the build ignores order"}


def test_a_run_cut_short_keeps_the_rates_it_measured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A leg is ten minutes: a failure in its second rate must not lose the first.
    def measure(run: ds.Run, case: ds.Case, rate: float) -> dict[str, Any]:
        if rate > 1:
            raise RuntimeError("the store stopped answering")
        return _measured(rate=rate)

    _serve(monkeypatch, {"results": []})
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    monkeypatch.setattr(ds, "measure_case", measure)
    out = tmp_path / "r.json"
    with pytest.raises(RuntimeError):
        ds.run_legs(_run(), ["hybrid"], str(out), {"legs": {}})
    kept = json.loads(out.read_text())["legs"]["hybrid"]
    assert [m["rate"] for m in kept["rates"]] == [1.0] and kept["misses"] == []


def test_the_fifth_size_scales_the_bars() -> None:
    full, fifth = ds.SIZES["full"], ds.SIZES["fifth"]
    # a time bar is one fifth plus 150 ms
    assert [fifth.time_bar(ms) for ms in (2500, 1000, 4000, 1500, 500)] == [650, 350, 950, 450, 250]
    assert full.time_bar(2500) == 2500
    # every count is one fifth, so a bar on rows or bytes is too
    for count in ("a_chunks", "largest_chunks", "b_chunks", "b_supersessions", "c_supersessions"):
        assert getattr(fifth, count) * 5 == getattr(full, count)
    semantic = ds.CASES["semantic"][0]
    at_full_bar = _measured(max_read_bytes=1024 * full.a_chunks, max_read_rows=full.a_chunks)
    assert ds.judge(semantic, full, at_full_bar) == []
    assert ds.judge(semantic, fifth, at_full_bar) == [
        "read_bytes 1,536,000,000 is over 307,200,000",
        "read_rows 1,500,000 is over 330,000",
    ]
    assert ds.judge(semantic, fifth, _measured(p95=651.0)) == ["p95 651.0 ms is over 650 ms"]


def test_a_baseline_replaces_the_fixed_bars() -> None:
    # The purge's second row is judged against b loaded without retired versions.
    applied = ds.CASES["purge"][1]
    base = _measured(p95=100.0, max_read_rows=1000)
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=120.0, max_read_rows=1050), base) == []
    assert ds.judge(applied, ds.SIZES["full"], _measured(p95=121.0, max_read_rows=1051), base) == [
        "read_rows 1,051 is over 1.05 times the baseline's (1,050)",
        "p95 121.0 ms is over 120 ms",
    ]


def test_every_leg_of_the_command_line_is_built() -> None:
    assert set(ds.LEGS) == set(ds.CASES) | set(ds.SPECIAL)
    assert "permissioned" in ds.SPECIAL
    names = [case.name for cases in ds.CASES.values() for case in cases]
    assert len(names) == len(set(names))


def test_a_corpus_run_needs_the_corpus_model_on_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    # The server embeds the held-out query texts: a fake embedder, or another model, would
    # rank vectors it did not make and measure a recall that says nothing.
    corpus = CorpusSpec("tiny", "text-embedding-3-large", 1536, 10, {"f.parquet": "0"})
    health: dict[str, Any] = {"embedding_model": "fake-ngram-3072", "fake_embedding": True}
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="a fake embedder.*corpus tiny holds"):
        ds.free_server("http://x", corpus)
    health.update(embedding_model="text-embedding-3-large", fake_embedding=False)
    health["embedding_dim_configured"] = 3072
    with pytest.raises(SystemExit, match="at 3072 dimensions; corpus tiny holds .* at 1536"):
        ds.free_server("http://x", corpus)
    health["embedding_dim_configured"] = 1536
    assert ds.free_server("http://x", corpus)["embedding_dim"] == 1536


def test_a_run_without_auth_reports_the_permissioned_leg_not_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    # Mirror reads admit a reader by its token: with auth off nothing would be filtered.
    answers = iter([httpx.Response(200, json={"results": []}), httpx.Response(401)])
    monkeypatch.setattr(ds.httpx, "post", lambda url, json, timeout: next(answers))
    assert ds.bench_tokens("http://x") == ds.Tokens()
    assert ds.auth_on("http://x")
    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["permissioned"], str(tmp_path / "r.json"), result) == 0
    assert "permissioned: not built (mirror reads need auth on)" in capsys.readouterr().out
    assert result["legs"]["permissioned"] == {"not_built": "mirror reads need auth on"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_corpus_chunk_holds_its_corpus_row() -> None:
    corpus = [
        "CREATE TABLE loom.corpus (r UInt64, text String, embedding Array(Float32)) "
        "ENGINE = MergeTree ORDER BY r",
        "INSERT INTO loom.corpus SELECT number, concat('row ', toString(number)), "
        "[number, 1] FROM numbers(20)",
    ]
    sql = f"SELECT n, text, vec FROM ({ds._rows_sql(1, 2, 1, 1, 'loom.corpus')}) ORDER BY n"
    rows = run(corpus, sql)
    assert [(r["n"], r["text"], r["vec"]) for r in rows] == [
        (n, f"row {n}", [n, 1]) for n in range(5, 15)
    ]


def test_the_analyst_leg_needs_both_computes_and_a_separate_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    from bench import documents_scale_analyst as analyst

    monkeypatch.setattr(ds, "registered_workers", lambda base_url, headers=None: set())
    result: dict[str, Any] = {"legs": {}}
    assert ds.run_legs(_run(), ["analyst-isolation"], str(tmp_path / "r.json"), result) == 0
    assert "needs --serving-ch-url and --analyst-ch-url" in capsys.readouterr().out
    # A server that runs insights.query on its serving compute measures no separation.
    listed = {"settings": [{"name": "ch_analyst_host", "value": ""}]}

    def post(url: str, **_kw: Any) -> httpx.Response:
        return httpx.Response(200, json=listed, request=httpx.Request("POST", url))

    monkeypatch.setattr(analyst.httpx, "post", post)
    both = replace(_run(), serving_ch=(_Store({}),), analyst_ch=(_Store({}),))
    assert "ch_analyst_host is empty" in analyst.not_built(both)


def test_the_analyst_leg_holds_the_knowledge_leg_to_its_bars() -> None:
    from bench import documents_scale_analyst as analyst

    def at(p95: float, p99: float, failed: dict[str, int] | None = None) -> dict[str, Any]:
        return {"p95_ms": p95, "p99_ms": p99, "failed": failed or {}}

    assert analyst.misses(1.0, at(1500, 3000)) == []
    assert analyst.misses(10.0, at(1501, 3001, {"503:overloaded": 1})) == [
        "at 10 a second: p95 1501 ms is over 1,500 ms",
        "at 10 a second: p99 3001 ms is over 3,000 ms",
        "at 10 a second: searches failed: {'503:overloaded': 1}",
    ]


class _Log:
    """What one URL reads of its replicas' system.query_log: `rows`, each led by its
    replica's host, for every read, and the flushes it was sent. `cluster`: whether its
    server has the cluster `default`."""

    def __init__(self, *rows: tuple[Any, ...], cluster: bool = True) -> None:
        self.rows = list(rows)
        self.cluster = cluster
        self.commands: list[str] = []
        self.reads: list[dict[str, Any]] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        self.reads.append({**(parameters or {}), "sql": sql})
        return _Result(self.rows)

    def command(self, sql: str, **_kw: Any) -> None:
        if "ON CLUSTER" in sql and not self.cluster:
            from clickhouse_connect.driver.exceptions import DatabaseError

            raise DatabaseError("Code: 701. DB::Exception: Requested cluster 'default' not found")
        self.commands.append(sql)


def test_the_analyst_compute_is_read_on_every_replica() -> None:
    from bench import documents_scale_analyst as analyst

    # (host, exception_code, the time of statements that ran, statements): a statement a cap
    # cut held the compute until then, and one refused past the user's cap held nothing.
    compute = (
        ("a1", 0, 30_000, 12),
        ("a1", 159, 10_000, 1),
        ("a2", 0, 30_000, 9),
        ("a2", 202, 0, 4),
    )
    # Each URL reaches both replicas: a second one counts neither again.
    clients = (_Log(*compute), _Log(*compute))
    # 70 s of statements over a 10 s window: seven running at once on average.
    assert analyst.analyst_load(clients, 100.0, 110.0) == (7.0, {"159": 1, "202": 4})
    assert clients[0].commands == ["SYSTEM FLUSH LOGS ON CLUSTER 'default' query_log"]
    read = clients[0].reads[0]
    assert read["u"] == "loom_analyst"
    assert "FROM clusterAllReplicas('default', system.query_log)" in read["sql"]
    assert "'ExceptionWhileProcessing'" in read["sql"]
    assert "sumIf(query_duration_ms, type != 'ExceptionBeforeStart')" in read["sql"]
    # The nodes of a server with no cluster `default`: each URL reads its own log.
    serving = (_Log(("s1", 0), cluster=False), _Log(("s2", 2), cluster=False))
    assert analyst.serving_statements(serving, 100.0) == 2
    assert serving[1].commands == ["SYSTEM FLUSH LOGS query_log"]
    # Each statement once, not its start row and its end row.
    assert "uniqExact(query_id) FROM system.query_log" in serving[1].reads[0]["sql"]


@pytest.mark.parametrize(
    ("busy", "leaked", "verdict"),
    [
        (7.2, 0, {"misses": []}),
        (7.2, 3, {"misses": ["3 analyst statements ran on the serving compute"]}),
        (7.1, 0, {"not_built": "analyst load did not saturate (7.1 of 8)"}),
        # Statements on the serving compute leave the analyst one idle: a miss all the same.
        (0.0, 3, {"misses": ["3 analyst statements ran on the serving compute"]}),
    ],
)
def test_the_analyst_leg_needs_a_saturating_load_and_no_serving_statement(
    monkeypatch: pytest.MonkeyPatch, busy: float, leaked: int, verdict: dict[str, Any]
) -> None:
    from bench import documents_scale_analyst as analyst

    held = {"ch_analysis_max_concurrent_per_org": "2", "ch_analysis_max_concurrent": "8"}
    loops: list[tuple[str, str]] = []
    monkeypatch.setattr(analyst, "not_built", lambda run: "")
    monkeypatch.setattr(analyst, "seed", lambda run: [("scale-z0", "ns0"), ("scale-z1", "ns0")])
    monkeypatch.setattr(analyst, "_setting", lambda run, name: held[name])
    monkeypatch.setattr(analyst, "_loop", lambda run, org, ns, stop, answers: loops.append(org))
    measured = {"p95_ms": 10, "p99_ms": 20, "failed": {}}
    monkeypatch.setattr(ds, "measure_case", lambda run, case, rate: measured)
    load = (busy, {"159": 2})
    monkeypatch.setattr(analyst, "analyst_load", lambda clients, since, until: load)
    monkeypatch.setattr(analyst, "serving_statements", lambda clients, since: leaked)
    kept: list[dict[str, Any]] = []
    row = analyst.analyst_isolation(_run(), kept.append)
    assert sorted(loops) == ["scale-z0", "scale-z0", "scale-z1", "scale-z1"]
    assert len(row["baseline"]) == len(row["rates"]) == len(ds.RATES)
    assert row["analyst"]["threads"] == 4
    assert row["analyst"]["failed"] == {"159": 2}
    assert {k: row[k] for k in verdict} == verdict
    assert ("not_built" in row) == ("not_built" in verdict)


def _backfill(**kw: Any) -> tuple[list[dict[str, Any]], list[str], Any]:
    """`backfill_writer` at 60 documents a second for 0.25 s in batches of 3 (five calls),
    on a fake server that refuses the batch from `doc3` with a 429 and drops the one
    from `doc6`: the bodies it was sent, the outcomes `answered` got, and the loop."""
    sent: list[dict[str, Any]] = []
    outcomes: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer sync"
        sent.append(body)
        first = body["entries"][0]["source_uri"]
        if first == f"{ds.LARGEST}doc3":
            return httpx.Response(429, json={"detail": {"code": "RATE_LIMITED", "tier": "org"}})
        if first == f"{ds.LARGEST}doc6":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={})

    async def go() -> Any:
        async with httpx.AsyncClient(
            base_url="http://bench",
            headers={"Authorization": "Bearer sync"},
            transport=httpx.MockTransport(answer),
        ) as http:
            return await ds.backfill_writer(
                http,
                random.Random(0),
                60.0,
                0.25,
                batch=3,
                answered=lambda outcome, _ms: outcomes.append(outcome),
                **kw,
            )

    return sent, outcomes, asyncio.run(go())


def test_a_backfill_writes_its_batches_and_reports_each_outcome() -> None:
    sent, outcomes, loop = _backfill()
    assert (loop.scheduled, loop.started) == (5, 5)
    assert {(b["org"], b["namespace"], b["replace"]) for b in sent} == {
        (ds.ORG, ds.NS_BACKFILL, True)
    }
    assert {len(b["entries"]) for b in sent} == {3}
    uris = sorted(e["source_uri"] for b in sent for e in b["entries"])
    assert uris == sorted(f"{ds.LARGEST}doc{n}" for n in range(15))  # every call new ones
    assert sorted(outcomes) == ["429:org", "ConnectError", "ok", "ok", "ok"]


def test_a_backfill_writes_into_the_namespace_it_is_given() -> None:
    sent, _outcomes, _loop = _backfill(namespace="class-backfill-1")
    assert {b["namespace"] for b in sent} == {"class-backfill-1"}


def test_a_wrapped_backfill_replaces_its_addresses_and_a_stopped_one_sends_nothing() -> None:
    sent, _outcomes, _loop = _backfill(addresses=4)
    uris = [e["source_uri"] for b in sent for e in b["entries"]]
    assert len(uris) == 15 and set(uris) == {f"{ds.LARGEST}doc{n}" for n in range(4)}
    stop = asyncio.Event()
    stop.set()
    sent, outcomes, loop = _backfill(stop=stop)
    assert (sent, outcomes) == ([], [])
    assert (loop.started, loop.skipped) == (0, 5)


def test_a_backfill_body_follows_from_the_generator_whatever_order_it_is_drawn_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def by_call(sent: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        return {b["entries"][0]["source_uri"]: b for b in sent}

    first, _outcomes, _loop = _backfill()
    drawn = ds.backfill_batch

    def late(rng: random.Random, i: int, *args: Any) -> dict[str, Any]:
        if i == 0:
            time.sleep(0.12)  # the first call draws after the two due 0.05 s and 0.1 s in
        return drawn(rng, i, *args)

    monkeypatch.setattr(ds, "backfill_batch", late)
    again, _outcomes, _loop = _backfill()
    assert by_call(again) == by_call(first)


# --- the worker-backfill leg -------------------------------------------------------------

_CLASS_WINDOWS = {f"{ds.WINDOW_PREFIX}{c}": 400 for c in CONTENT_CLASSES}


def _decoded[M: BaseModel](model: type[M], body: dict[str, Any]) -> M:
    """`body` as the op's `model` reads it. A field the model does not declare is refused
    as well: the server would only name it in `ignored_args`."""
    undeclared = set(body) - set(model.model_fields)
    if undeclared:
        raise ValueError(f"undeclared fields {sorted(undeclared)}")
    return model.model_validate(body)


def _ok(answer: BaseModel) -> httpx.Response:
    return httpx.Response(200, json=answer.model_dump(mode="json"))


class _Server:
    """A server for the worker-backfill leg on `clock`. Each call is decoded with its op's
    input model, and a worker call answered with its output model: a body the model
    refuses, or one that names a field the model does not declare, answers 422
    VALIDATION_FAILED, and an op it does not serve, or one in `unserved`, 404. The n-th
    claim (from 1) takes the turn's lease for `turn_s`, then `claim_s(n)` on the clock to
    answer, and with `attention` set answers `none` naming it instead. A put_batch or a
    commit that ends past the lease answers 409 CLAIM_LOST and writes nothing. A put
    stores a new document while the source holds fewer than its assignment's
    `max_documents` (`cap` in its place when set), and answers `over_cap` past it,
    `unchanged` for a document it holds, and for one in `failing` `failed` with that code
    and `retry_after_s`, every later entry `not_attempted`. `refuse` answers the next
    put_batch calls before any is decoded; the n-th answered call (from 1) takes
    `batch_s(n)` on the clock."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.batch_s: Callable[[int], float] = lambda _n: 0.0
        self.turn_s = 600
        self.claim_s: Callable[[int], float] = lambda _n: 0.0
        self.leased_at = 0.0
        self.attention: list[KnowledgeSourceWorkerAttention] | None = None
        self.features = ["budget_reservations", "put_batch"]
        self.settings: dict[str, Any] = {
            **_CLASS_WINDOWS,
            ds.STRIDE_SHARE: 0.82,
            **dict.fromkeys(ds.RATE_SHARES, 1.0),
        }
        self.strip: tuple[str, ...] = ()  # fields dropped from the leg's bodies and entries
        self.refuse: list[httpx.Response] = []
        self.unserved: set[str] = set()
        self.failing: dict[str, tuple[str, int]] = {}  # document: error code, retry_after_s
        self.cap: int | None = None
        self.room = 0
        self.held: set[str] = set()
        self.answered = 0
        self.claims = 0
        self.sent: list[tuple[str, dict[str, Any], httpx.Headers]] = []

    def calls(self, op: str) -> list[dict[str, Any]]:
        return [body for path, body, _headers in self.sent if path == op]

    def lapsed(self) -> httpx.Response | None:
        """409 CLAIM_LOST once the turn's lease has lapsed on the clock."""
        if self.clock.monotonic() - self.leased_at <= self.turn_s:
            return None
        return httpx.Response(409, json={"detail": {"code": "CLAIM_LOST", "message": "lost"}})

    def answer(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        self.sent.append((op, json.loads(request.content), request.headers))
        body = json.loads(request.content)
        for entry in [body, *body.get("entries", [])]:
            for name in self.strip:
                entry.pop(name, None)
        try:
            return self._answer(op, body)
        except ValueError as e:  # pydantic's ValidationError too
            return httpx.Response(
                422, json={"detail": {"code": "VALIDATION_FAILED", "message": str(e)[:200]}}
            )

    def _answer(self, op: str, body: dict[str, Any]) -> httpx.Response:
        if op in self.unserved:
            return httpx.Response(404, json={"detail": "Not Found"})
        if op == "namespace.register":
            _decoded(NamespaceRegisterInput, body)
            return httpx.Response(200, json={"ok": True})
        if op == "admin/ratelimit.set":
            _decoded(RatelimitSetInput, body)
            return httpx.Response(200, json={"ok": True})
        if op == "knowledge.source.worker_assign":
            assigned = _decoded(KnowledgeSourceWorkerAssignInput, body)
            self.room = self.cap or assigned.max_documents
            return _ok(
                KnowledgeSourceWorkerAssignOutput(
                    name=assigned.name, source_id="src-1", created=True, changed=True
                )
            )
        if op == "knowledge.source.worker.claim":
            _decoded(KnowledgeSourceWorkerClaimInput, body)
            if self.attention is not None:
                idle = KnowledgeSourceWorkerClaimOutput(
                    status="none", retry_after_s=60, attention=self.attention
                )
                return _ok(idle)
            self.claims += 1
            self.leased_at = self.clock.monotonic()
            self.clock.advance(self.claim_s(self.claims))
            claim = KnowledgeSourceWorkerClaimOutput(
                status="claimed",
                claim=f"w1.1.secret-{self.claims}",
                turn_ends_in_s=self.turn_s,
                server_features=self.features,
            )
            return _ok(claim)
        if op == ds.PUT_BATCH:
            return self._put_batch(body)
        if op == "knowledge.source.worker.commit":
            _decoded(KnowledgeSourceWorkerCommitInput, body)
            return self.lapsed() or _ok(KnowledgeSourceWorkerCommitOutput(status="ok"))
        if op == "admin/settings.list":
            listed = _decoded(SettingsListInput, body)
            rows = [
                {"name": name, "value": value}
                for name, value in self.settings.items()
                if name.startswith(listed.prefix)
            ]
            return httpx.Response(200, json={"settings": rows})
        return httpx.Response(404, json={"detail": "Not Found"})

    def _put_batch(self, body: dict[str, Any]) -> httpx.Response:
        if self.refuse:
            return self.refuse.pop(0)
        for entry in body["entries"]:
            _decoded(KnowledgeSourceWorkerBatchEntry, entry)
        batch = _decoded(KnowledgeSourceWorkerPutBatchInput, body)
        self.answered += 1
        self.clock.advance(self.batch_s(self.answered))
        # The turn is proved again after the embedding pass, before any entry is answered.
        lost = self.lapsed()
        if lost is not None:
            return lost
        results: list[KnowledgeSourceWorkerBatchResult] = []
        for entry in batch.entries:
            doc = entry.document_id
            if results and results[-1].status in ("failed", "not_attempted"):
                results.append(KnowledgeSourceWorkerBatchResult(status="not_attempted"))
            elif doc in self.failing:
                code, retry_after_s = self.failing[doc]
                failed = KnowledgeSourceWorkerBatchResult(
                    status="failed", error_code=code, retry_after_s=retry_after_s
                )
                results.append(failed)
            elif doc in self.held:
                results.append(KnowledgeSourceWorkerBatchResult(status="unchanged"))
            elif len(self.held) >= self.room:
                results.append(KnowledgeSourceWorkerBatchResult(status="over_cap"))
            else:
                self.held.add(doc)
                results.append(KnowledgeSourceWorkerBatchResult(status="stored"))
        return _ok(KnowledgeSourceWorkerPutBatchOutput(results=results))


class _Copies:
    """The harness's ClickHouse after a leg on `server`: each document the server holds is
    a live copy with three embedded windows, and a turn's put_batch statements are two
    that read 1,000 rows. A read named in `refused` (`flush`, `query_log`, `copies`)
    raises."""

    def __init__(self, server: _Server) -> None:
        self.server = server
        self.commands: list[str] = []
        self.refused: set[str] = set()

    def _refuse(self, read: str) -> None:
        if read in self.refused:
            raise PermissionError(read)

    def command(self, sql: str, **_kw: Any) -> None:
        self._refuse("flush")
        self.commands.append(sql)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Result:
        held = len(self.server.held)
        if "system.query_log" in sql:
            self._refuse("query_log")
            turns = len((parameters or {})["starts"])
            return _Result([(k, 2, 1000) for k in range(1, turns + 1)])
        self._refuse("copies")
        if "countIf(" in sql:
            return _Result([(held, held)])
        return _Result([(3 * held,)])


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The leg's clock, its waits and `bench._http`'s; documents of six words. The clock
    starts near the process clock so the signing keyring stays fresh. Whole seconds keep
    the last batch and the turn deadline equal when they meet."""
    clock = ManualClock(t=round(time.monotonic(), 0))
    monkeypatch.setattr(ds.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(ds.time, "sleep", clock.sleep)
    monkeypatch.setattr(ds, "WORKER_WORDS", 6)
    return clock


@pytest.fixture
def server(clock: ManualClock, monkeypatch: pytest.MonkeyPatch) -> _Server:
    """The server every `httpx.Client` of the leg reaches."""
    fake = _Server(clock)
    client = httpx.Client
    transport = httpx.MockTransport(fake.answer)
    monkeypatch.setattr(ds.httpx, "Client", lambda **kw: client(transport=transport, **kw))
    return fake


_TOKENS = ds.Tokens(ops={"Authorization": "Bearer ops"}, admin={"Authorization": "Bearer admin"})


def _worker_run(
    server: _Server, docs: int = 1_200, bar_s: float = 3600.0, batch: int | None = None
) -> ds.Run:
    shape = replace(ds.SIZES["fifth"], worker_docs=docs, worker_bar_s=bar_s)
    return replace(_run(), shape=shape, ch=_Copies(server), tokens=_TOKENS, worker_batch=batch)


def _backfill_row(server: _Server, **shape: Any) -> dict[str, Any]:
    return ds.worker_backfill(_worker_run(server, **shape), lambda _row: None)


def _commits(server: _Server) -> list[dict[str, Any]]:
    return server.calls("knowledge.source.worker.commit")


def test_worker_backfill_stores_every_document_in_batches_of_500(server: _Server) -> None:
    # A turn of 110 s starts no batch in its last 90 s, the op's 60 s budget and the
    # commit's 30: two batches of 10 s, then a second turn.
    server.batch_s = lambda _n: 10.0
    server.turn_s = 110
    row = _backfill_row(server, docs=1_200)
    assert row["misses"] == []
    # By default a batch carries the most entries the op takes.
    assert (row["batch"], row["batches"]) == (BATCH_ENTRIES_MAX, {500: 2, 200: 1})
    assert [c["listing"] for c in _commits(server)] == ["partial", "complete"]
    assert (row["stored"], row["live_copies"], row["searchable"]) == (1_200, 1_200, 1_200)
    pace = {"stored": 1_200, "docs_per_hour": 1_200 * 3600 // 30}
    assert row["docs_per_hour"] == pace["docs_per_hour"]
    assert row["per_source"] == {"corpus": pace} and row["per_process"] == {"server": pace}
    assert [{**t, "seconds": 0} for t in row["turns"]] == [
        {"claim_seq": k, "seconds": 0, "batches": b, "statements": 2, "rows_read": 1000}
        for k, b in ((1, 2), (2, 1))
    ]
    assert row["rows_read_per_turn"] == {"max": 1000, "mean": 1000}
    assert "unread" not in row
    assert row["windows_per_document"] == 3.0
    assert row["window_settings"] == {**_CLASS_WINDOWS, ds.STRIDE_SHARE: 0.82}
    assert row["limits"] == {
        "namespace": {"capacity": 40, "rate": 0.5},
        "org": {"capacity": 200, "rate": 20},
    }
    assert row["rate_shares"] == dict.fromkeys(ds.RATE_SHARES, 1.0)


def test_the_leg_assigns_room_for_every_document(server: _Server) -> None:
    # Without max_documents the source keeps the op's default of 2,000, and each new
    # document past it answers over_cap.
    row = _backfill_row(server, docs=2_500)
    (assigned,) = server.calls("knowledge.source.worker_assign")
    assert assigned["max_documents"] == 2_500
    assert (row["stored"], row["misses"]) == (2_500, [])

    server.held.clear()
    server.strip = ("max_documents",)
    row = _backfill_row(server, docs=2_500)
    assert row["stored"] == 2_000
    assert row["misses"][0] == "entries answered other than stored or unchanged: {'over_cap': 500}"


def test_over_cap_is_a_miss(server: _Server) -> None:
    server.cap = 300
    row = _backfill_row(server, docs=1_200)
    # The turn ends at the batch that met the cap, and no batch is sent again.
    assert len(server.calls(ds.PUT_BATCH)) == 1
    assert row["stored"] == 300
    assert "entries answered other than stored or unchanged: {'over_cap': 200}" in row["misses"]
    assert [c["listing"] for c in _commits(server)] == ["partial"]


def test_worker_backfill_misses_past_its_bar(server: _Server) -> None:
    server.batch_s = lambda _n: 2.0
    row = _backfill_row(server, docs=1_200, bar_s=3.0)
    assert row["elapsed_s"] == 6.0
    assert row["misses"] == ["stored 1,200 in 6 s, over 3 s"]
    # A leg that reaches its hard stop, twice its bar, misses for that as well.
    server.held.clear()
    row = _backfill_row(server, docs=2_000, bar_s=3.0)
    assert row["stored"] == 1_500
    assert row["misses"] == [
        "the hard stop: stored 1,500 of 2,000",
        "stored 1,500 in 6 s, over 3 s",
        "1,500 live copies, 1,500 of them searchable, of 2,000",
    ]


def test_worker_backfill_is_not_built_without_put_batch(server: _Server) -> None:
    server.features = ["budget_reservations"]
    row = _backfill_row(server)
    assert row == {"not_built": "the server does not offer put_batch"}
    assert server.calls(ds.PUT_BATCH) == []


def test_worker_backfill_is_not_built_without_worker_assign(server: _Server) -> None:
    server.unserved = {"knowledge.source.worker_assign"}
    row = _backfill_row(server)
    assert row == {"not_built": "the server does not serve knowledge.source.worker_assign"}
    assert server.calls("knowledge.source.worker.claim") == []


def test_an_unreachable_store_keeps_the_row_and_misses_on_the_copies(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(env: dict[str, str]) -> Any:
        raise ConnectionRefusedError

    monkeypatch.setattr(ds, "ch_client", unreachable)
    server.turn_s = 110
    server.batch_s = lambda _n: 10.0
    kept: list[dict[str, Any]] = []
    row = ds.worker_backfill(replace(_worker_run(server), ch=None), kept.append)
    reason = "ConnectionRefusedError"
    assert row["unread"] == {"query_log": reason, "copies": reason}
    assert [(t["claim_seq"], t["batches"]) for t in row["turns"]] == [(1, 2), (2, 1)]
    assert all(isinstance(t["seconds"], float) for t in row["turns"])
    assert (row["stored"], row["batches"]) == (1_200, {500: 2, 200: 1})
    assert row["misses"] == [f"the copies were not counted: {reason}"]
    # The timings were saved before the store was read, as a row that has not passed.
    (before,) = kept
    assert before["turns"] == row["turns"] and before["elapsed_s"] == row["elapsed_s"]
    assert before["misses"] == ["the copies were not counted"]


@pytest.mark.parametrize("refused", [{"flush"}, {"query_log"}])
def test_a_refused_log_read_still_counts_the_copies(server: _Server, refused: set[str]) -> None:
    run = _worker_run(server, docs=500)
    run.ch.refused = refused
    row = ds.worker_backfill(run, lambda _row: None)
    assert row["unread"] == {"query_log": "PermissionError"}
    assert (row["live_copies"], row["searchable"], row["misses"]) == (500, 500, [])
    assert "rows_read_per_turn" not in row and "statements" not in row["turns"][0]


def test_a_refused_copy_count_misses_and_keeps_the_turn_reads(server: _Server) -> None:
    run = _worker_run(server, docs=500)
    run.ch.refused = {"copies"}
    row = ds.worker_backfill(run, lambda _row: None)
    assert row["unread"] == {"copies": "PermissionError"}
    assert row["turns"][0]["rows_read"] == 1000
    assert row["misses"] == ["the copies were not counted: PermissionError"]


@pytest.mark.parametrize(
    ("code", "retry_after_s"),
    [("SOURCE_ADDRESS_TAKEN", 0), ("PROVIDER_UNAVAILABLE", 30), ("EXTRACTOR_UNAVAILABLE", 30)],
)
def test_a_failed_entry_is_a_miss_and_stops_the_turn(
    server: _Server, clock: ManualClock, code: str, retry_after_s: int
) -> None:
    # An entry the server asks to send again later ends the run as well: the leg measures
    # a lane that stores every document, and is not waited for.
    server.failing = {"d0000003": (code, retry_after_s)}
    row = _backfill_row(server, docs=1_200)
    assert len(server.calls(ds.PUT_BATCH)) == 1
    assert clock.sleeps == []
    (commit,) = _commits(server)
    assert commit["listing"] == "partial"
    assert commit["counts"] == {"listed": 500, "uploaded": 3, "unchanged": 0}
    assert row["stored"] == 3
    assert (
        "entries answered other than stored or unchanged: "
        f"{{'failed:{code}': 1, 'not_attempted': 496}}"
    ) in row["misses"]


def test_the_leg_sends_put_batch_entries(server: _Server) -> None:
    _backfill_row(server, docs=600)
    entries = [e for body in server.calls(ds.PUT_BATCH) for e in body["entries"]]
    assert [e["document_id"] for e in entries] == [f"d{i:07d}" for i in range(600)]
    for entry in entries:
        assert (entry["payload_encoding"], entry["mime_type"]) == ("identity", "text/markdown")
        assert entry["text_sha256"] == hashlib.sha256(entry["payload"].encode()).hexdigest()
    # Newest first, over the last 30 days.
    modified = [datetime.fromisoformat(e["modified_at"]).timestamp() for e in entries]
    assert modified == sorted(modified, reverse=True)
    assert modified[0] - modified[-1] < ds.RECENT_S
    # A body the op refuses is a miss at once, not a loop to the hard stop.
    server.held.clear()
    server.sent.clear()
    server.strip = ("text_sha256",)
    row = _backfill_row(server, docs=600)
    assert len(server.calls(ds.PUT_BATCH)) == 1
    assert f"{ds.PUT_BATCH} answered 422 VALIDATION_FAILED" in row["misses"]


def test_counts_follow_results(server: _Server) -> None:
    server.held = {"d0000003", "d0000007"}
    row = _backfill_row(server, docs=500)
    assert row["stored"] == 500
    (commit,) = _commits(server)
    assert commit["counts"] == {"listed": 500, "uploaded": 498, "unchanged": 2}
    assert commit["listing"] == "complete" and commit["checkpoint"] == "500"


def test_batch_latency_percentiles(server: _Server) -> None:
    server.batch_s = lambda n: 70.0 if n in (40, 80) else 10.0
    # A 429 waited out before the first batch is left out of its time.
    server.refuse = [httpx.Response(429, headers={"Retry-After": "5"}, json={})]
    row = _backfill_row(server, docs=1_000, batch=10)
    assert row["batches"] == {10: 100}
    assert row["batch_seconds"] == {"p50": 10.0, "p99": 70.0, "max": 70.0}
    assert row["waits_429"] == 1
    assert row["misses"] == ["the put_batch p99 70.0 s is over the op's 60 s budget"]


def test_each_batch_carries_its_claim_and_sequence_as_replay_key(server: _Server) -> None:
    server.batch_s = lambda _n: 10.0
    server.turn_s = 110
    # A 503 is sent again under its key.
    server.refuse = [httpx.Response(503, json={})]
    _backfill_row(server, docs=1_200)
    keys = [h["idempotency-key"] for op, _b, h in server.sent if op == ds.PUT_BATCH]

    def digest(claim: str) -> str:
        return hashlib.sha256(claim.encode()).hexdigest()[:32]

    first, second = digest("w1.1.secret-1"), digest("w1.1.secret-2")
    assert keys == [f"{first}:1", f"{first}:1", f"{first}:2", f"{second}:1"]
    assert all("secret" not in key for key in keys)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_live_copies_statements_run_on_the_production_tables() -> None:
    # A copy counts when its document row is live and written by the sync, and is
    # searchable when a live chunk with an embedding holds it. A chunk listed in
    # loom.chunk_supersessions is retired though its row holds no retirement stamp.
    def document(uri: str, actor: str = SYNC_WORKER_ACTOR, superseded: str = "NULL") -> str:
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
            f"actor, superseded_at) VALUES ('scale-docs', 'w', '{uri}', 'x', [], 1, '{actor}', "
            f"{superseded})"
        )

    def chunk(uri: str, idx: int, dim: int, version: int = 1) -> str:
        return (
            "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags, "
            "embedding_model, embedding_dim, embedding, doc_version) VALUES ('scale-docs', "
            f"'w', '{uri}', {idx}, 'x', [], 'local', {dim}, arrayWithConstant(3072, 0.5), "
            f"{version})"
        )

    setup = [
        "SET enable_quantized_codec = 1",
        ddl("documents"),
        ddl("chunks"),
        ddl("chunk_supersessions"),
        document("u1"),
        chunk("u1", 0, 384),
        chunk("u1", 1, 384),
        document("u2"),
        chunk("u2", 0, 0),
        document("u3"),
        chunk("u3", 0, 384),
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) VALUES ('scale-docs', 'w', 'local', 'u3', 1, now())",
        document("u4", actor="someone"),
        document("u5", superseded="now()"),
    ]
    copies, windows = ds.copy_count_sql()
    bound = {"org": "scale-docs", "ns": "w", "actor": SYNC_WORKER_ACTOR}
    assert list(run(setup, copies, bound)[0].values()) == [3, 1]
    assert list(run(setup, windows, bound)[0].values()) == [3]


class _KeptLog(KeptClient):
    """A `KeptClient` that reads system.query_log from loom.query_log, a table a test
    writes."""

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> SimpleNamespace:
        return super().query(
            sql.replace("system.query_log", "loom.query_log"), parameters, settings
        )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_turn_reads_give_each_statement_to_its_turn(tmp_path: Any) -> None:
    # A table with the columns of system.query_log the statement reads, typed as there.
    ch = _KeptLog(tmp_path)
    ch.command(
        "CREATE TABLE loom.query_log (event_date Date, event_time DateTime, "
        "event_time_microseconds DateTime64(6), type Enum8('QueryStart' = 1, "
        "'QueryFinish' = 2, 'ExceptionBeforeStart' = 3, 'ExceptionWhileProcessing' = 4), "
        "log_comment String, read_rows UInt64) "
        "ENGINE = MergeTree ORDER BY (event_date, event_time)"
    )
    base = 1_766_000_000
    turns = [
        ds.WorkerTurn(started=base + 0.5, ended=base + 10.5),
        ds.WorkerTurn(started=base + 20.25, ended=base + 30.25),
        ds.WorkerTurn(started=base + 40, ended=base + 50),
    ]
    put = "knowledge.source.worker.put"
    logged = [
        (1.0, "QueryFinish", ds.PUT_BATCH, 100),
        (10.4, "QueryFinish", ds.PUT_BATCH, 200),
        (25.0, "QueryFinish", ds.PUT_BATCH, 300),
        # Left out: the second before the first turn, between turns, after the last, a
        # statement not finished and those of other ops.
        (0.4, "QueryFinish", ds.PUT_BATCH, 1),
        (10.6, "QueryFinish", ds.PUT_BATCH, 1),
        (60.0, "QueryFinish", ds.PUT_BATCH, 1),
        (26.0, "QueryStart", ds.PUT_BATCH, 1),
        (5.0, "QueryFinish", put, 1),
        (25.0, "QueryFinish", f"{ds.WORKER_OPS}.commit", 1),
    ]
    values = ", ".join(
        f"({int((base + at) * 10**6)}, '{kind}', '{op} req-{i}', {rows})"
        for i, (at, kind, op, rows) in enumerate(logged)
    )
    ch.command(
        "INSERT INTO loom.query_log SELECT toDate(t), toDateTime(t), t, kind, comment, rows "
        "FROM (SELECT fromUnixTimestamp64Micro(us, 'UTC') AS t, kind, comment, rows FROM "
        f"values('us Int64, kind String, comment String, rows UInt64', {values}))"
    )
    assert ds.turn_reads(ch, turns) == [
        {"statements": 2, "rows_read": 300},
        {"statements": 1, "rows_read": 300},
        {"statements": 0, "rows_read": 0},
    ]


def test_a_429_is_waited_out_and_counted(server: _Server, clock: ManualClock) -> None:
    server.refuse = [httpx.Response(429, headers={"Retry-After": "0"}, json={})]
    row = _backfill_row(server, docs=500)
    assert (row["waits_429"], row["stored"], row["misses"]) == (1, 500, [])
    assert clock.sleeps == [0.2]  # bench._http's shortest wait
    # The 429 past bench._http's eight waits ends the call unwaited, and is no wait.
    server.held.clear()
    clock.sleeps.clear()
    server.refuse = [httpx.Response(429, headers={"Retry-After": "5"}, json={}) for _ in range(9)]
    row = _backfill_row(server, docs=500)
    assert (row["waits_429"], len(clock.sleeps)) == (8, 8)
    assert f"{ds.PUT_BATCH} answered 429" in row["misses"]


def test_the_turn_commits_before_its_end(server: _Server, clock: ManualClock) -> None:
    # A turn of 100 s starts batches for 10 s, counted from when its claim was sent: a
    # claim answered after 4 s leaves three batches of 2 s, then a claim again.
    server.batch_s = lambda _n: 2.0
    server.turn_s = 100
    server.claim_s = lambda _n: 4.0
    _backfill_row(server, docs=60, batch=10)
    ops = [
        op.rsplit(".", 1)[-1] for op, _b, _h in server.sent if op.startswith(f"{ds.WORKER_OPS}.")
    ]
    turn = ["claim", *["put_batch"] * 3, "commit"]
    assert ops == [*turn, *turn]
    assert [c["listing"] for c in _commits(server)] == ["partial", "complete"]


def test_a_slow_last_batch_does_not_end_the_run(server: _Server) -> None:
    # Batches of 55 s, inside the op's 60 s budget: the tenth of a 600 s turn starts at
    # 495 s and the commit follows at 550 s. An eleventh would end past the lease.
    server.batch_s = lambda _n: 55.0
    row = _backfill_row(server, docs=150, batch=10)
    assert row["misses"] == []
    assert [t["batches"] for t in row["turns"]] == [10, 5]
    assert [c["listing"] for c in _commits(server)] == ["partial", "complete"]


def test_a_batch_that_outlives_its_turn_is_refused(server: _Server) -> None:
    # The lease lapses under a batch slower than the turn: the call writes nothing.
    server.batch_s = lambda _n: 700.0
    row = _backfill_row(server, docs=500)
    assert len(server.calls(ds.PUT_BATCH)) == 1
    assert (row["stored"], len(server.held)) == (0, 0)
    assert row["misses"][0] == f"{ds.PUT_BATCH} answered 409 CLAIM_LOST"


def test_a_turn_too_short_for_a_batch_is_refused(server: _Server) -> None:
    # A turn of 80 s cannot hold a batch of the op's 60 s budget and a commit 30 s before
    # its end: the leg gives the turn back and stops, rather than claim to its hard stop.
    server.turn_s = 80
    row = _backfill_row(server, docs=500)
    assert server.claims == 1 and server.calls(ds.PUT_BATCH) == []
    assert [c["listing"] for c in _commits(server)] == ["partial"]
    assert row["misses"][0] == (
        "a turn of 80 s is no longer than a put_batch's 60 s budget and the commit's 30 s margin"
    )


def test_a_claim_answered_too_late_for_a_batch_commits_and_claims_again(server: _Server) -> None:
    # A turn of 100 s starts batches for 10 s from the claim's send: a claim answered after
    # 15 s leaves none, so its turn commits empty and the next claim's turn stores.
    server.batch_s = lambda _n: 2.0
    server.turn_s = 100
    server.claim_s = lambda n: 15.0 if n == 1 else 0.0
    row = _backfill_row(server, docs=20, batch=10)
    assert row["misses"] == []
    assert [t["batches"] for t in row["turns"]] == [0, 2]
    assert [c["listing"] for c in _commits(server)] == ["partial", "complete"]


def test_the_hard_stop_names_why_no_turn_started(server: _Server) -> None:
    server.attention = [
        KnowledgeSourceWorkerAttention(
            namespace="w", name="corpus", status="blocked", reason="UPSTREAM_AUTH"
        ),
        KnowledgeSourceWorkerAttention(namespace="w", name="wiki", status="needs_reconnect"),
    ]
    row = _backfill_row(server, docs=500, bar_s=3.0)
    assert server.calls(ds.PUT_BATCH) == []
    assert row["misses"][0] == (
        "the hard stop: stored 0 of 500; the claim answered none: corpus blocked "
        "UPSTREAM_AUTH, wiki needs_reconnect"
    )


@pytest.mark.parametrize(
    ("settings", "miss"),
    [
        (
            {k: v for k, v in _CLASS_WINDOWS.items() if not k.endswith("cjk")},
            "no window setting for the cjk class",
        ),
        (
            {**_CLASS_WINDOWS, ds.CHARACTER_WINDOW: 1500},
            "the server serves knowledge_chunk_size: non-class windows",
        ),
    ],
)
def test_window_settings_without_every_class_miss(
    server: _Server, settings: dict[str, Any], miss: str
) -> None:
    server.settings = settings
    assert _backfill_row(server, docs=500)["misses"] == [miss]


def test_worker_backfill_runs_alone(tmp_path: Any) -> None:
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(SystemExit, match="worker-backfill runs alone"):
        ds.main([*argv, "--leg", "worker-backfill", "--leg", "semantic"])


def test_a_server_on_another_embedder_is_refused_by_the_worker_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The leg is free only on the local embedder: a fake one would also measure nothing.
    health = {"embedding_model": "fake-ngram-3072", "build_commit": "b"}
    monkeypatch.setattr(ds.httpx, "get", lambda url, timeout: httpx.Response(200, json=health))
    with pytest.raises(SystemExit, match="LOOM_EMBEDDING_MODEL=local"):
        ds.worker_server("http://x", _TOKENS)
    health["embedding_model"] = "local:bge-small"
    served = {"build": "b", "embedding_model": "local:bge-small"}
    assert ds.worker_server("http://x", _TOKENS) == served
    # The worker is a token's subject: a server with sign-in off has no tokens to mint.
    with pytest.raises(SystemExit, match="sign-in off"):
        ds.worker_server("http://x", ds.Tokens())


@pytest.mark.parametrize("batch", [0, BATCH_ENTRIES_MAX + 1])
def test_a_batch_the_op_cannot_take_is_refused_before_the_run(tmp_path: Any, batch: int) -> None:
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(SystemExit, match=f"--worker-batch takes 1 to {BATCH_ENTRIES_MAX}"):
        ds.main([*argv, "--leg", "worker-backfill", "--worker-batch", str(batch)])


@pytest.mark.parametrize("legs", [[], ["--leg", "semantic"]])
def test_a_worker_batch_without_the_worker_leg_is_refused(tmp_path: Any, legs: list[str]) -> None:
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    with pytest.raises(
        SystemExit, match="--worker-batch sizes the batches of --leg worker-backfill"
    ):
        ds.main([*argv, *legs, "--worker-batch", "10"])


def test_the_default_run_leaves_the_standalone_leg_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    shape = ds.SIZES["fifth"]
    ran: list[list[str]] = []
    monkeypatch.setattr(ds, "ch_client", lambda env: _loaded(shape))
    monkeypatch.setattr(ds, "own_document_stores", lambda ch: None)
    monkeypatch.setattr(ds, "free_server", lambda base_url, corpus=None: {"build": "b"})
    monkeypatch.setattr(ds, "bench_tokens", lambda base_url: ds.Tokens())
    monkeypatch.setattr(ds, "serves_loaded_store", lambda base_url, headers=None: None)
    monkeypatch.setattr(ds, "allow_rate", lambda base_url, rate, headers=None: None)
    monkeypatch.setattr(ds, "run_legs", lambda run, legs, out, result: ran.append(legs) or 0)
    argv = ["--size", "fifth", "--base-url", "http://x", "--env", str(tmp_path / "none")]
    assert ds.main([*argv, "--out", str(tmp_path / "r.json")]) == 0
    assert ran == [[leg for leg in ds.LEGS if leg != ds.WORKER_LEG]]


def test_the_leg_clears_the_orgs_rate_override_in_a_new_namespace(server: _Server) -> None:
    # A namespace's override is keyed by its name, and the leg's name is new.
    _backfill_row(server, docs=500)
    (registered,) = server.calls("namespace.register")
    assert registered["namespace"].startswith("worker-backfill-")
    assert server.calls("admin/ratelimit.set") == [
        {"org": "scale-docs", "op_class": "source.worker.write", "clear": True},
    ]
    admin = [h["authorization"] for op, _b, h in server.sent if op.startswith("admin/")]
    assert set(admin) == {"Bearer admin"}
