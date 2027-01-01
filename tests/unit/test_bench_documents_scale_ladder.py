"""bench/documents_scale_ladder.py, its fits and its local stack: the corpus generators
against their reference rows, the chunk count draw, the load's copy and chunk rows against
the server's chunk write, the power-law fit, the verdicts, the legs' refusals, the disk
guard and the stack's cleanup. No server, no store and no spend; the SQL cases run on
clickhouse-local and skip without it."""

from __future__ import annotations

import argparse
import functools
import json
import math
import os
import random
import signal
import statistics
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bench import documents_scale_fit as fits
from bench import documents_scale_ladder as ladder
from bench import documents_scale_ladder_local as local
from bench.documents_scale import Tokens
from server.core.vectors import codes_state, placeholders
from server.knowledge.app import chunk_writes
from server.knowledge.domain.document_heads import CONTENT_BYTES, HEAD_FIELDS
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store.documents import DOCUMENT_COLUMNS
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, KeptClient, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
NS = "docs-1000"


def _as_json(value: Any) -> Any:
    return json.loads(json.dumps(value))


def _insert(table: str, columns: dict[str, str], rows: str) -> str:
    return (
        f"INSERT INTO loom.{table} ({', '.join(columns)}) "
        f"SELECT {', '.join(columns.values())} FROM ({rows})"
    )


# --- the corpus ---------------------------------------------------------------------------


def test_the_reference_rows_are_a_function_of_the_row_number() -> None:
    # pinned: a change of the seed or the hash changes every stored corpus
    assert ladder.doc_id(1) == "c1064711-4c6c-9fa4-c461-93fc8f7ad84c"
    assert [ladder.chunk_count(d) for d in range(10)] == [22, 3, 1, 5, 7, 3, 17, 2, 66, 8]
    assert ladder.document(7, NS)["blob_path"] == ""
    assert ladder.document(10, NS)["blob_size"] == 4096 + 79190
    # every column a ClickHouse read of a document returns
    assert list(ladder.document(0, NS)) == list(DOCUMENT_COLUMNS)


def test_a_head_is_the_reference_row_without_its_text() -> None:
    for d in (1, ladder.BLOB_EVERY):
        got = ladder.head(d, NS)
        assert set(got) == {*HEAD_FIELDS, CONTENT_BYTES}
        assert got[CONTENT_BYTES] == len(f"Document {d}")
        assert got["source_uri"] == f"ladder/doc{d}"
    assert ladder.head(ladder.BLOB_EVERY, NS)["blob_path"] == f"ladder/{ladder.BLOB_EVERY}.pdf"
    assert ladder.head(1, NS)["blob_path"] == ""


def test_chunk_counts_follow_a_log_normal_of_median_four_and_mean_eight() -> None:
    counts = [ladder.chunk_count(d) for d in range(100_000)]
    assert abs(statistics.median(counts) - 4) <= 1
    assert abs(statistics.mean(counts) - 8) <= 1
    assert max(counts) <= ladder.MAX_CHUNKS
    assert min(counts) >= 1


@needs_clickhouse
def test_the_sql_chunk_draw_is_the_reference_draw() -> None:
    got = run([], f"SELECT number AS d, {ladder.K_SQL} AS k FROM numbers(1000) ORDER BY d")
    assert [r["k"] for r in got] == [ladder.chunk_count(d) for d in range(1000)]


@needs_clickhouse
def test_the_documents_load_writes_the_reference_rows() -> None:
    setup = [
        "SET output_format_json_quote_64bit_integers = 0",
        ddl("documents"),
        _insert("documents", ladder.DOCUMENT_COLUMNS, "SELECT number AS d FROM numbers(12)"),
    ]
    got = run(
        setup,
        f"SELECT {', '.join(DOCUMENT_COLUMNS)} FROM loom.documents "
        "ORDER BY toUInt64(substring(source_uri, 11))",
        {"org": ladder.ORG, "ns": NS},
    )
    assert got == [_as_json(ladder.document(d, NS)) for d in range(12)]


@needs_clickhouse
def test_a_chunk_vector_is_its_clusters_centre_plus_noise_and_a_near_member_is_tight() -> None:
    # centre k is the unit vector of axis k mod the dimension: a chunk's cosine to its
    # centre is its largest element, at its centre's axis
    dim = ladder.EMBED_DIM
    centre = f"arrayMap(j -> toFloat32(j = number % {dim}), range({dim}))"
    setup = [
        f"CREATE DATABASE {ladder.SCRATCH_DB}",
        f"CREATE TABLE {ladder.SCRATCH_DB}.centres (k UInt32, v Array(Float32)) "
        "ENGINE = MergeTree ORDER BY k",
        f"INSERT INTO {ladder.SCRATCH_DB}.centres SELECT number, {centre} "
        f"FROM numbers({ladder.CLUSTERS})",
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        _insert("chunks", ladder.CHUNK_COLUMNS, ladder.chunk_rows_sql(0, 3)),
        _insert("chunks", ladder.CHUNK_COLUMNS, ladder.chunk_rows_sql(ladder.NEAR_DOCS, 1)),
    ]
    got = run(
        setup,
        "SELECT toUInt64(substring(source_uri, 11)) AS d, chunk_idx AS c, "
        "length(embedding) AS dim, arrayMap(x -> toFloat64(x), embedding) AS v, "
        "sqrt(arraySum(arrayMap(x -> x * x, v))) AS norm, arrayMax(v) AS cos, "
        "indexOf(v, arrayMax(v)) - 1 AS axis, length(content) AS chars FROM loom.chunks",
        {"org": ladder.ORG, "ns": NS},
    )
    near = [r for r in got if r["c"] == 0 and r["d"] < ladder.NEAR_DOCS]
    assert sorted(r["d"] for r in near) == [0, 1, 2]
    assert len(got) == sum(ladder.chunk_count(d) for d in (0, 1, 2, ladder.NEAR_DOCS))
    for r in got:
        assert r["dim"] == dim
        assert abs(r["norm"] - 1) < 0.01
        assert r["chars"] > 1000
        if r in near:
            # a query's true neighbour: in the query's cluster, far above any member
            assert r["axis"] == r["d"] % ladder.QUERIES
            assert r["cos"] > 0.99
        else:
            assert 0.74 < r["cos"] < 0.82


# --- the load -----------------------------------------------------------------------------

# The vector column of `loom.chunks` as a fresh install declares it, and as an install
# that coded it stores it.
_PLAIN_VECTOR = "`embedding` Array(BFloat16) CODEC(NONE)"
_CODED_VECTOR = "`embedding` Array(BFloat16) CODEC(Quantized('rabitq', 3072, 0))"
# Chunk 1 of a document is a stub: no width and no vector, as a chunk stored before its
# vector is. Every other chunk carries its vector.
_STUB = {
    "embedding_dim": f"if(c = 1, 0, {ladder.EMBED_DIM})",
    "embedding": "if(c = 1, CAST([] AS Array(BFloat16)), vec)",
}
# Each stored row read back whole, its 64-bit integers as numbers.
_WHOLE = "SET output_format_json_quote_64bit_integers = 0"


def _chunks_ddl(coded: bool) -> str:
    table = ddl("chunks")
    assert _PLAIN_VECTOR in table
    return table.replace(_PLAIN_VECTOR, _CODED_VECTOR) if coded else table


class _Sent(KeptClient):
    """The harness's client over clickhouse-local, keeping the table of each INSERT."""

    def __init__(self, path: Any) -> None:
        super().__init__(path)
        self.inserted: list[str] = []

    def command(self, stmt: str, parameters: Any = None, settings: Any = None) -> None:
        if stmt.startswith("INSERT INTO "):
            self.inserted.append(stmt.split()[2])
        super().command(stmt, parameters, settings)


class _Server(KeptCH):
    """The server's client over clickhouse-local: an insert sends its rows in one
    statement, each empty vector padded first as `ch.insert` pads it
    (`placeholders.pad_rows`, by the widths `codes_state.probe` read off this store)."""

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        placeholders.pad_rows(table, rows)
        cols = ", ".join(rows[0])
        lines = "\n".join(json.dumps(r, default=str) for r in rows)
        insert = f"INSERT INTO {table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${lines}$$)"
        run([insert], "SELECT 1", path=self.path, settings={"max_query_size": 2 * len(insert)})


def _stored(path: Any, table: str) -> list[dict[str, Any]]:
    """Every stored column of each row of `loom.<table>` (its defaults too), by key."""
    return run([_WHOLE], f"SELECT * FROM loom.{table} ORDER BY source_uri, chunk_idx", path=path)


async def _server_writes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, coded: bool, rows: list[dict[str, Any]]
) -> Any:
    """What the server's chunk write (`chunk_writes.insert_chunks`) stores for `rows`, in a
    store of its own of the same layout: a namespace with no index state, of a deployment
    whose every server stores no vector its copy row holds (`vectors_dropped`). The
    stamps of a namespace and org with no retention row are 0 (`retention_stamp`), the
    tables' default."""
    path = tmp_path / "server"
    path.mkdir()
    server = _Server(
        path,
        "SET enable_quantized_codec = 1",
        _chunks_ddl(coded),
        ddl("chunk_ivf"),
        ddl("chunk_vector_state"),
    )

    async def every_server_stores_none() -> bool:
        return True

    monkeypatch.setattr("server.core.ch.get_client", lambda: server)
    monkeypatch.setattr(chunk_writes, "vectors_dropped", every_server_stores_none)
    await codes_state.probe(server)
    assert await chunk_writes.insert_chunks(rows) == len(rows)  # type: ignore[arg-type]
    return path


@needs_clickhouse
@pytest.mark.copy_rows
@pytest.mark.parametrize("coded", [False, True], ids=["plain", "coded"])
async def test_a_load_writes_each_chunks_copy_row_first_as_the_servers_write_does(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, coded: bool
) -> None:
    # A load that wrote no copy row left every method leg searching an empty copy, and
    # one whose chunks kept their vectors would store them twice where a deployment
    # stores them once.
    monkeypatch.setattr(ladder, "CHUNK_COLUMNS", {**ladder.CHUNK_COLUMNS, **_STUB})
    dim = ladder.EMBED_DIM
    path = tmp_path / "harness"
    path.mkdir()
    run(
        [
            f"CREATE DATABASE {ladder.SCRATCH_DB}",
            f"CREATE TABLE {ladder.SCRATCH_DB}.centres (k UInt32, v Array(Float32)) "
            "ENGINE = MergeTree ORDER BY k",
            f"INSERT INTO {ladder.SCRATCH_DB}.centres SELECT number, "
            f"arrayMap(j -> toFloat32(j = number % {dim}), range({dim})) "
            f"FROM numbers({ladder.CLUSTERS})",
            "SET enable_quantized_codec = 1",
            ddl("documents"),
            _chunks_ddl(coded),
            ddl("chunk_ivf"),
        ],
        "SELECT 1",
        path=path,
    )
    sent = _Sent(path)
    stores = ladder.Stores(sent, "", "http://x", "clickhouse")

    loaded = ladder.load(stores, ladder.Point(1, 1), None, final=False)

    # document 0's chunks, its copy rows written before them
    chunks = ladder.chunk_count(0)
    assert sent.inserted == ["loom.documents", "loom.chunk_ivf", "loom.chunks"]
    assert (loaded["chunk_rows"], loaded["copy_rows"]) == (chunks, chunks - 1)
    # the vector each chunk's write carried, as the load generates it
    carried = {
        r["c"]: r["v"]
        for r in run(
            [],
            f"SELECT c, CAST({_STUB['embedding']} AS Array(Float32)) AS v "
            f"FROM ({ladder.chunk_rows_sql(0, 1)})",
            path=path,
        )
    }
    harness_chunks, harness_copies = _stored(path, "chunks"), _stored(path, "chunk_ivf")
    written = [{**r, "embedding": carried[r["chunk_idx"]]} for r in harness_chunks]
    server = await _server_writes(tmp_path, monkeypatch, coded, written)

    # every column, the partition key and the stamps too
    assert harness_copies == _stored(server, "chunk_ivf")
    assert harness_chunks == _stored(server, "chunks")
    # one copy row a chunk that carries a vector, holding it; none for the stub
    assert [r["chunk_idx"] for r in harness_copies] == [c for c in range(chunks) if c != 1]
    assert all(r["embedding"] == carried[r["chunk_idx"]] for r in harness_copies)
    assert all(len(r["embedding"]) == dim for r in harness_copies)
    # no chunk keeps the vector: an empty array, or a coded column's zeros
    assert {len(r["embedding"]) for r in harness_chunks} == {dim if coded else 0}
    assert {x for r in harness_chunks for x in r["embedding"]} <= {0}
    assert [r["embedding_dim"] for r in harness_chunks] == [
        0 if c == 1 else dim for c in range(chunks)
    ]


# --- the fit ------------------------------------------------------------------------------


@pytest.mark.parametrize("b", [0.0, 0.2, 1.0, 1.3])
def test_the_fit_recovers_the_exponent_and_its_interval_covers_it(b: float) -> None:
    ns = [1e5, 3e5, 1e6, 3e6, 1e7]
    covered = 0
    for seed in range(200):
        rng = random.Random(f"{b}:{seed}")
        pts = [(n, 5 * n**b * math.exp(rng.gauss(0, 0.03))) for n in ns]
        got = fits.fit("x", "chunk_rows", pts)
        assert got.status == "fit" and got.b is not None and got.ci95 is not None
        assert abs(got.b - b) < 0.05
        covered += got.ci95[0] <= b <= got.ci95[1]
    # a 95% interval: about 190 of 200 draws
    assert 180 <= covered <= 199


def test_a_figure_is_not_fit_on_too_few_points_or_too_short_a_span() -> None:
    assert fits.fit("x", "documents", [(1e5, 1), (1e6, 2)]).status.startswith("not fit: 2")
    narrow = fits.fit("x", "documents", [(1e5, 1), (2e5, 2), (5e5, 3)])
    assert narrow.status == "not fit: the points span less than a decade"
    # a zero or missing value is not a point
    assert fits.fit("x", "documents", [(1e5, 0), (1e6, 1), (1e7, 2)]).status.startswith("not fit")


def test_the_fit_names_where_it_crosses_its_bar_and_flags_a_steep_cost() -> None:
    got = fits.fit("x", "documents", [(1e4, 1e4), (1e5, 1e5), (1e6, 1e6)], kind="cost", bar=1e8)
    assert got.crosses_bar_at == pytest.approx(1e8)
    assert got.at_target == pytest.approx(fits.TARGET_DOCUMENTS)
    assert got.flag == ""
    steep = fits.fit("x", "documents", [(1e4, 1e4), (1e5, 1e6), (1e6, 1e8)], kind="cost")
    assert steep.flag.startswith("b 2.00 is above")
    flat = fits.fit("x", "chunk_rows", [(1e4, 9), (1e5, 9), (1e6, 9)], bar=250)
    assert flat.crosses_bar_at is None


def test_a_nearly_flat_figure_or_a_steep_one_fits_without_overflowing() -> None:
    heads = fits.fit("x", "documents", [(1e5, 700), (3e5, 700.3), (1e6, 700.6)], bar=2300)
    assert heads.status == "fit" and heads.crosses_bar_at is None
    p99 = fits.fit("x", "chunk_rows", [(1e5, 90), (3e5, 91), (1e6, 90.2)], bar=250)
    assert p99.status == "fit" and p99.crosses_bar_at is None
    steep = fits.fit("x", "documents", [(1e1, 1.0), (1e2, 1e40), (1e3, 1e80)])
    assert steep.at_target is None
    assert "past a float at the target" in ladder.describe(steep)


def test_a_later_point_outside_the_earlier_fit_is_a_finding() -> None:
    earlier = fits.fit("x", "documents", [(1e5, 1e5 * 1.01), (1e6, 1e6 * 0.99), (1e7, 1e7)])
    again = fits.from_json(_as_json(fits.as_json([earlier])))
    assert again == [earlier]
    later = fits.fit("x", "documents", [(1e8, 1e8), (1e9, 1e11)])
    got = fits.predictions(again, [later])
    assert [c.verdict for c in got] == ["pass", "fail"]
    assert "finding" in got[1].detail


# --- the verdicts -------------------------------------------------------------------------


def _row(leg: str, docs: int, authority: str = "postgres", **kw: Any) -> dict[str, Any]:
    point = ladder.Point(docs, docs).as_json()
    return {"leg": leg, "authority": authority, "point": point, **kw}


def _by_name(checks: list[fits.Check]) -> dict[str, fits.Check]:
    return {c.criterion: c for c in checks}


def test_a_leg_fails_on_an_error_or_a_missing_row_and_records_what_it_could_not_run() -> None:
    heads = {"head_bytes": 600}
    rows = [
        _row("postgres-bytes", 1000, at_rest=heads, after_ingest=heads),
        _row("method-exact", 1000, error="502: upstream"),
        _row("namespace-erasure", 1000, status="completed", residue={"loom.chunks": 0}),
        _row("namespace-erasure", 3000, status="completed", residue={"loom.chunks": 3}),
        _row("org-deletion", 3000, not_run="org.delete needs a cell's directory"),
    ]
    legs = ["postgres-bytes", "method-exact", "ingest", "org-deletion"]
    got = _by_name(fits.verdicts("L", rows, {"postgres": []}, legs=legs, hosted=False, points=3))
    assert got["postgres postgres-bytes answers"].verdict == "pass"
    assert got["postgres method-exact answers"].verdict == "fail"
    assert got["postgres method-exact answers"].detail == "docs-1000: 502: upstream"
    assert got["postgres ingest answers"].detail == "no row"
    assert got["postgres org-deletion answers"].verdict == "recorded"
    assert got["postgres namespace-erasure docs-1000 zero residue"].verdict == "pass"
    assert got["postgres namespace-erasure docs-3000 zero residue"].verdict == "fail"
    assert "postgres org-deletion docs-3000 zero residue" not in got
    assert got["postgres head bytes at_rest docs-1000"].verdict == "pass"
    assert got["postgres fits produced"].verdict == "fail"
    assert got["postgres latencies"].verdict == "recorded"


def test_a_hosted_rung_judges_the_methods_against_the_search_bars() -> None:
    fast = {"p99_ms": 90, "failed": {}}

    def rates(one: dict[str, Any], ten: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"rate": 1.0, **one}, {"rate": 10.0, **ten}]

    rows = [
        _row("method-hnsw", 1000, "clickhouse", rates=rates(fast, fast), recall_at_10=0.97),
        _row("method-ivf", 1000, "clickhouse", rates=rates({**fast, "p99_ms": 300}, fast)),
        _row("method-hnsw", 3000, "clickhouse", refused="422:org_share_exceeded"),
        _row("method-ivf", 3000, "clickhouse", error="500:INTERNAL"),
        _row(
            "method-exact",
            1000,
            "clickhouse",
            rates=rates({**fast, "failed": {fits.TIMEOUT: 2}}, fast),
        ),
        _row("method-codes-first", 1000, "clickhouse", rates=rates(fast, fast)),
        # a client's timeout or the embedder's is not the server's deadline
        _row(
            "method-exact",
            3000,
            "clickhouse",
            rates=rates({**fast, "failed": {"ReadTimeout": 1, "503:EMBED_TIMEOUT": 1}}, fast),
        ),
    ]
    got = _by_name(fits.verdicts("H1", rows, {}, legs=[], hosted=True, points=2))
    assert got["clickhouse hnsw docs-1000"].verdict == "pass"
    assert got["clickhouse ivf docs-1000"].detail == "p99 300 ms at 1/s; recall@10 None"
    assert got["clickhouse hnsw docs-3000"].verdict == "recorded"
    assert got["clickhouse ivf docs-3000"].verdict == "fail"
    assert got["clickhouse exact docs-1000"].verdict == "pass"
    assert got["clickhouse exact docs-3000"].verdict == "fail"
    assert got["clickhouse codes_first docs-1000"].verdict == "pass"
    assert got["clickhouse ingest at the largest base"].verdict == "fail"


def test_postgres_ingest_is_held_to_clickhouse_only_at_the_same_base() -> None:
    rows = [
        _row("ingest", 1000, "clickhouse", docs_per_s=100),
        _row("ingest", 3000, "clickhouse", docs_per_s=95),
        _row("ingest", 1000, docs_per_s=90),
        _row("ingest", 3000, docs_per_s=70),
    ]
    got = _by_name(fits.verdicts("H1", rows, {}, legs=[], hosted=True, points=2))
    assert got["clickhouse ingest at the largest base"].verdict == "pass"
    assert got["postgres ingest at the largest base"].verdict == "fail"
    assert got["postgres ingest docs-1000 against clickhouse-only"].verdict == "pass"
    assert got["postgres ingest docs-3000 against clickhouse-only"].verdict == "fail"


def test_the_ingest_bar_spans_the_decade_below_the_largest_base() -> None:
    # 11% slower each decade: within the bar for each, though 10^8 is 0.79 of 10^6
    rows = [_row("ingest", 10**k, docs_per_s=100 * 0.89 ** (k - 6)) for k in (6, 7, 8)]

    def bar() -> fits.Check:
        got = _by_name(fits.verdicts("H2", rows, {}, legs=[], hosted=True, points=3))
        return got["postgres ingest at the largest base"]

    assert bar() == fits.Check(
        "postgres ingest at the largest base", "pass", "0.89 of the 10,000,000-document base's rate"
    )
    rows[1]["docs_per_s"] = 120.0
    assert bar().verdict == "fail"
    del rows[1]
    assert bar().detail == "no ingest row within a decade below the largest base"


def test_the_ingest_bar_fails_when_the_largest_base_has_no_rate() -> None:
    rows = [
        _row("ingest", 10**6, docs_per_s=100.0),
        _row("ingest", 10**7, docs_per_s=95.0),
        _row("ingest", 10**8, error="1 of 100,000 documents landed", docs_per_s=None),
    ]

    def bar() -> fits.Check:
        got = _by_name(fits.verdicts("H2", rows, {}, legs=[], hosted=True, points=3))
        return got["postgres ingest at the largest base"]

    # 10^7 against 10^6 would pass: the bar judges the rung's largest base or fails
    assert bar() == fits.Check(
        "postgres ingest at the largest base",
        "fail",
        "docs-100000000 has no rate: 1 of 100,000 documents landed",
    )
    # every document landed but a call timed out after its commit: no error, and no rate
    rows[2] = _row("ingest", 10**8, failed={"ReadTimeout": 2}, docs_per_s=None)
    assert bar().detail == "docs-100000000 has no rate: failed calls {'ReadTimeout': 2}"
    rows[:] = [_row("org-deletion", 10**8, not_run="no directory")]
    assert bar().detail == "no ingest row"


EARLIER = {"H2": ("L", "H1"), "H3": ("L", "H1", "H2")}
SERVICES = {
    "smoke": {"replicas": 1, "cpus": 6.0},
    "L": {"replicas": 1, "cpus": 6.0},
    "H1": {"replicas": 3, "cpus": 16.0},
    "H2": {"replicas": 3, "cpus": 32.0},
    "H3": {"replicas": 3, "cpus": 64.0},
}


def _good_rows(rung: ladder.Rung) -> list[dict[str, Any]]:
    """Rows of every leg of `rung` answering well, each figure a power law of its axis:
    what a rung with nothing wrong records. The rungs whose fits predict later ones spread
    their points by 1%, and the later rungs' points lie on the law."""
    out: list[dict[str, Any]] = []
    done = {"status": "completed", "residue": {"documents": 0}}
    for authority in rung.authorities:
        for i, p in enumerate(rung.points):
            spread = 1.0 if rung.name in EARLIER else 1 + 0.01 * (i % 3 - 1)
            stored = {"head_bytes": 700 * spread, "clickhouse_bytes_per_chunk": 8500 * spread}
            legs: list[tuple[str, dict[str, Any]]] = [
                ("postgres-bytes", {"at_rest": stored, "after_ingest": stored})
            ]
            for method in fits.METHODS:
                at = {
                    "p50_ms": 40 * spread,
                    "p99_ms": 90 * spread,
                    "failed": {},
                    "cpu_ms": p.chunks / 1000 * spread,
                    "read_rows": p.chunks * spread,
                }
                figures: dict[str, Any] = {"rates": [{"rate": 1.0, **at}, {"rate": 10.0, **at}]}
                if method != "exact":
                    figures["recall_at_10"] = 0.99
                if method in fits.INDEXED:
                    graph = p.chunks * 700 * spread
                    figures.update(build_s=p.chunks / 1000 * spread, graph_bytes=graph)
                legs.append((fits.leg_of(method), figures))
            work_s = p.docs / 1000
            legs += [
                ("ingest", {"docs_per_s": 100 * spread, "wal_bytes_per_doc": 3000}),
                ("namespace-erasure", {"seconds": work_s * spread, **done}),
            ]
            if p == rung.points[-1] and authority == "postgres" and not rung.hosted:
                # a local Postgres deployment has no org directory
                legs.append(("org-deletion", {"not_run": ladder.NOT_RUN}))
            elif p == rung.points[-1]:
                legs.append(("org-deletion", {"seconds": work_s, **done}))
            for leg, figures in legs:
                row = {"leg": leg, "rung": rung.name, "authority": authority}
                service = SERVICES[rung.name]
                out.append({**row, "service": service, "point": p.as_json(), **figures})
    return out


@pytest.mark.parametrize("name", list(ladder.RUNGS))
def test_a_rung_whose_every_leg_answers_well_passes(name: str) -> None:
    rung = ladder.RUNGS[name]
    earlier = [r for e in EARLIER.get(name, ()) for r in _good_rows(ladder.RUNGS[e])]
    result: dict[str, Any] = {"rows": _good_rows(rung)}
    failed = ladder.conclude(result, rung, list(ladder.LEGS), earlier)
    assert failed == 0, [c for c in result["verdicts"] if c["verdict"] == "fail"]
    verdicts = {c["criterion"]: c for c in result["verdicts"]}
    # a fit needs three points: only L's and H2's own make one
    assert ("postgres fits produced" in verdicts) == (name in ("L", "H2"))
    if name in ("H2", "H3"):
        # one org deletion a rung, each on its own service size: recorded, never judged
        assert verdicts["postgres org-deletion seconds exponent"]["verdict"] == "recorded"
    if name == "H2":
        assert verdicts["postgres namespace-erasure seconds exponent"]["verdict"] == "pass"
    if name == "H3":
        # one point on H3's service size
        assert verdicts["postgres namespace-erasure seconds exponent"]["verdict"] == "recorded"
        assert verdicts["postgres ingest at the largest base"]["verdict"] == "recorded"
        assert any(c.endswith(" at 1,000,000,000") for c in verdicts)
    if name == "smoke":
        assert verdicts["clickhouse latencies"]["verdict"] == "recorded"
        assert "clickhouse hnsw docs-1000" not in verdicts  # goal 7 is a hosted bar


def test_a_hosted_rung_with_a_figure_past_its_exponent_bar_fails() -> None:
    rung = ladder.RUNGS["H2"]
    rows = _good_rows(rung)
    for r in rows:
        if r["leg"] == "postgres-bytes":
            # a head that grows with the corpus, still under its 2,300-byte bound
            r["at_rest"] = {**r["at_rest"], "head_bytes": 700 * (r["point"]["docs"] / 1e6) ** 0.2}
    result: dict[str, Any] = {"rows": rows}
    earlier = [r for e in EARLIER["H2"] for r in _good_rows(ladder.RUNGS[e])]
    assert ladder.conclude(result, rung, list(ladder.LEGS), earlier) > 0
    verdicts = {c["criterion"]: c for c in result["verdicts"]}
    assert verdicts["postgres postgres bytes a document exponent"]["verdict"] == "fail"


def _rows_with(
    rung: str, change: Callable[[dict[str, Any], ladder.Rung], None]
) -> list[dict[str, Any]]:
    out = _good_rows(ladder.RUNGS[rung])
    for r in out:
        change(r, ladder.RUNGS[rung])
    return out


def test_an_erasure_exponent_is_judged_on_one_service_size() -> None:
    # Linear on any service, and no bigger service shortens it: seconds scaled by each
    # service's vCPUs and pooled over H1 and H2 would fit near 1.12 and fail.
    def linear(r: dict[str, Any], rung: ladder.Rung) -> None:
        if r["leg"] == "namespace-erasure":
            r["seconds"] = r["point"]["docs"] / 1000

    earlier = [*_rows_with("L", linear), *_rows_with("H1", linear)]
    result: dict[str, Any] = {"rows": _rows_with("H2", linear)}
    assert ladder.conclude(result, ladder.RUNGS["H2"], list(ladder.LEGS), earlier) == 0
    bar = {c["criterion"]: c for c in result["verdicts"]}[
        "postgres namespace-erasure seconds exponent"
    ]
    assert bar["verdict"] == "pass" and "b 1.0 " in bar["detail"]
    pooled = {f["figure"]: f for f in result["pooled_fits"]["postgres"]}
    # H2's own points alone: L's shared host and H1's service are not in the line
    assert [n for n, _ in pooled["namespace-erasure seconds"]["points"]] == [1e6, 1e7, 1e8]

    def superlinear(r: dict[str, Any], rung: ladder.Rung) -> None:
        if r["leg"] == "namespace-erasure":
            r["seconds"] = 1e-6 * r["point"]["docs"] ** 1.3

    result = {"rows": _rows_with("H2", superlinear)}
    assert ladder.conclude(result, ladder.RUNGS["H2"], list(ladder.LEGS), earlier) > 0
    bar = {c["criterion"]: c for c in result["verdicts"]}[
        "postgres namespace-erasure seconds exponent"
    ]
    assert bar["verdict"] == "fail" and "b 1.3 " in bar["detail"]


def test_a_leg_whose_rows_kept_none_of_their_points_fails_its_exponent_bar() -> None:
    def unmeasured(r: dict[str, Any], rung: ladder.Rung) -> None:
        if r["leg"] in ("namespace-erasure", "org-deletion"):
            r.pop("seconds")

    earlier = [*_rows_with("L", lambda r, rung: None), *_rows_with("H1", lambda r, rung: None)]
    result: dict[str, Any] = {"rows": _rows_with("H2", unmeasured)}
    assert ladder.conclude(result, ladder.RUNGS["H2"], list(ladder.LEGS), earlier) > 0
    verdicts = {c["criterion"]: c for c in result["verdicts"]}
    for leg in ("namespace-erasure", "org-deletion"):
        bar = verdicts[f"postgres {leg} seconds exponent"]
        assert bar["verdict"] == "fail" and "kept none" in bar["detail"]


def test_a_time_is_neither_pooled_nor_predicted_across_service_sizes() -> None:
    def latency(r: dict[str, Any], rung: ladder.Rung) -> None:
        p99 = {"L": 450.0, "H1": 85.0, "H2": 1500.0 if r["point"]["docs"] < 1e8 else 4000.0}
        for at in r.get("rates") or []:
            at["p99_ms"] = p99[rung.name]

    earlier = [*_rows_with("L", latency), *_rows_with("H1", latency)]
    result: dict[str, Any] = {"rows": _rows_with("H2", latency)}
    ladder.conclude(result, ladder.RUNGS["H2"], list(ladder.LEGS), earlier)
    pooled = {f["figure"]: f for f in result["pooled_fits"]["postgres"]}
    # H2's own points alone, though L has one at 10^6 chunk rows too
    assert [n for n, _ in pooled["hnsw p99_ms"]["points"]] == [1e6, 1e7, 1e8]
    assert not any(c["criterion"].startswith("hnsw p99_ms at") for c in result["verdicts"])
    # a size pools every rung's points, L's among them, and is predicted by theirs
    sizes = {n for n, _ in pooled["clickhouse bytes a chunk row"]["points"]}
    assert {1e5, 3e5, 1e6, 8e5, 8e6, 1e7, 1e8} <= sizes
    assert any(
        c["criterion"] == "clickhouse bytes a chunk row at 100,000,000" for c in result["verdicts"]
    )


def _answer(status: int, reason: str = "", code: str = "") -> httpx.Response:
    return httpx.Response(status, json={"detail": {"code": code, "reason": reason}})


def test_only_the_refusals_the_design_names_are_recorded() -> None:
    assert ladder.recorded_refusal("ivf", _answer(409, "not_eligible"))
    assert ladder.recorded_refusal("ivf", _answer(422, "budget_exceeded"))
    assert ladder.recorded_refusal("hnsw", _answer(422, "org_share_exceeded"))
    assert not ladder.recorded_refusal("hnsw", _answer(409, "not_eligible"))
    assert not ladder.recorded_refusal("exact", _answer(422, "budget_exceeded"))
    assert not ladder.recorded_refusal("ivf", _answer(422, "invalid_scope"))
    for status in (401, 500):
        assert not ladder.recorded_refusal("ivf", _answer(status, "not_eligible"))


def _lad(tmp_path: Any, authority: str = "clickhouse", rung: str = "smoke") -> ladder.Ladder:
    version = SimpleNamespace(result_rows=[["26.1"]])
    ch = SimpleNamespace(query=lambda sql, **kw: version, command=lambda sql, **kw: None)
    stores = ladder.Stores(ch, "", "http://x", authority)
    out = str(tmp_path / "out.json")
    return ladder.Ladder(ladder.RUNGS[rung], stores, 1.0, out, {"rows": []}, ladder.Guard("/"))


def test_a_method_leg_fails_on_a_refusal_a_failed_build_or_no_answer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    lad, point = _lad(tmp_path), ladder.Point(1000, 1000)
    answers = {"knowledge.vector_search_set": httpx.Response(200, json={})}
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: answers[op])
    monkeypatch.setattr(ladder, "time", SimpleNamespace(monotonic=time.monotonic, sleep=print))
    status: dict[str, Any] = {"phase": "failed", "reason": "build_failed"}
    monkeypatch.setattr(ladder, "scope_status", lambda stores, ns: status)
    nothing = ladder.Answered(failed=Counter({"500:INTERNAL": 5}))
    monkeypatch.setattr(ladder, "send_searches", lambda *a: nothing)
    monkeypatch.setattr(ladder, "statement_costs", lambda ch, prefix: {"searches_logged": 0})

    assert ladder.method_leg(lad, point, "exact")["error"] == "no search answered at 1/s, 10/s"
    failed = ladder.method_leg(lad, point, "hnsw")
    assert "build_failed" in failed["error"] and "refused" not in failed
    status["phase"] = "held"
    assert "held" in ladder.method_leg(lad, point, "hnsw")["refused"]
    answers["knowledge.vector_search_set"] = _answer(500, code="INTERNAL")
    assert ladder.method_leg(lad, point, "ivf")["error"].startswith("500:INTERNAL")
    answers["knowledge.vector_search_set"] = _answer(409, "not_eligible", "PRECONDITION_FAILED")
    assert ladder.method_leg(lad, point, "ivf")["refused"].startswith("409:PRECONDITION_FAILED")


def test_an_ingest_row_has_a_rate_only_when_every_call_answered_and_every_document_landed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    lad = _lad(tmp_path)
    count = SimpleNamespace(result_rows=[[0]])
    lad.stores.ch = SimpleNamespace(query=lambda sql, **kw: count)
    run: dict[str, Any] = {"landed": 0, "first_batch": "answered"}

    def answer(request: httpx.Request) -> httpx.Response:
        if b'"ladder/new0"' in request.content:
            if run["first_batch"] == "refused":
                return _answer(503, code="SERVER_BUSY")
            if run["first_batch"] == "timed out":
                raise httpx.ReadTimeout("timed out", request=request)
        return _answer(200)

    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(answer))
    fake = SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError)
    monkeypatch.setattr(ladder, "httpx", fake)
    monkeypatch.setattr(ladder, "_landed", lambda *a: (run["landed"], 1.0))

    def leg() -> dict[str, Any]:
        row = ladder.ingest_leg(lad, ladder.Point(1000, 1000))
        return {k: row.get(k) for k in ("error", "failed", "docs_per_s")}

    # every call acked, none of it published
    assert leg() == {"error": "0 of 100 documents landed", "failed": {}, "docs_per_s": None}
    # every call acked, and the wait ended with one document published
    run["landed"] = 1
    assert leg() == {"error": "1 of 100 documents landed", "failed": {}, "docs_per_s": None}
    run["landed"] = 100
    got = leg()
    assert got["error"] is None and got["docs_per_s"] > 0
    # the refused batch's documents never land
    run["first_batch"], run["landed"] = "refused", 100 - ladder.INGEST_BATCH
    assert leg() == {
        "error": "80 of 100 documents landed",
        "failed": {"503:SERVER_BUSY": 1},
        "docs_per_s": None,
    }
    # a call timed out after its commit: every document landed, but its wait is not a rate
    run["first_batch"], run["landed"] = "timed out", 100
    assert leg() == {"error": None, "failed": {"ReadTimeout": 1}, "docs_per_s": None}


def test_only_a_postgres_deployment_with_no_org_directory_does_not_delete_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: dict[str, httpx.Response] = {}
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: answers[op])
    postgres = ladder.Stores(None, "", "http://x", "postgres")
    clickhouse = ladder.Stores(None, "", "http://x", "clickhouse")
    answers["org.get"] = _answer(503, code=ladder.NO_DIRECTORY)
    assert ladder.org_row(postgres) is None
    with pytest.raises(RuntimeError, match="503"):
        ladder.org_row(clickhouse)
    answers["org.get"] = _answer(403, code="AUTH_INSUFFICIENT")
    with pytest.raises(RuntimeError, match="403"):
        ladder.org_row(postgres)
    answers["org.get"] = _answer(404, code="NOT_FOUND")
    answers["org.create"] = httpx.Response(200, json={"state": "active", "version": 1})
    assert ladder.org_row(clickhouse) == {"state": "active", "version": 1}


def test_with_no_org_directory_the_largest_point_is_not_loaded_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    loads: list[Any] = []
    monkeypatch.setattr(ladder, "prepare_org", lambda stores, ns: False)
    monkeypatch.setattr(ladder, "allow_rates", lambda stores, namespaces: None)
    monkeypatch.setattr(ladder, "run_point", lambda lad, point, legs: None)

    def load(*a: Any, **k: Any) -> dict[str, Any]:
        loads.append(a)
        return {}

    monkeypatch.setattr(ladder, "load", load)
    lad = _lad(tmp_path, "postgres")
    ladder.run_rung(lad, ["org-deletion"])
    assert loads == []
    [row] = lad.result["rows"]
    assert (row["leg"], row["not_run"]) == ("org-deletion", ladder.NOT_RUN)


def test_the_tokens_are_signed_as_the_root_key_with_the_servers_issuer() -> None:
    import jwt

    from server.settings import Settings

    secret = "s" * 64
    env = {
        "LOOM_JWT_SECRET": secret,
        "LOOM_JWT_ISSUER": "https://issuer.example",
        "LOOM_JWT_AUDIENCE": "ladder-audience",
    }
    token = ladder.signed_bearer(env, ladder.ORG, "admin")["Authorization"].split()[1]
    assert jwt.get_unverified_header(token)["kid"] == "default"
    claims = jwt.decode(
        token,
        secret,
        algorithms=["HS256"],
        audience="ladder-audience",
        issuer=env["LOOM_JWT_ISSUER"],
    )
    assert (claims["org"], claims["roles"], claims["namespaces"]) == (ladder.ORG, ["admin"], ["*"])
    # an env that names neither: the server's defaults
    plain = ladder.signed_bearer({"LOOM_JWT_SECRET": secret}, "*", "platform_admin")
    claims = jwt.decode(
        plain["Authorization"].split()[1],
        secret,
        algorithms=["HS256"],
        audience=Settings.model_fields["jwt_audience"].default,
        issuer=Settings.model_fields["jwt_issuer"].default,
    )
    assert claims["roles"] == ["platform_admin"]


def test_a_refused_token_is_named_as_the_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: dict[str, httpx.Response] = {}
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: answers[op])
    tokens = Tokens(ops={"Authorization": "Bearer t"})
    signed = ladder.Stores(None, "", "http://x", "clickhouse", tokens=tokens)
    unsigned = ladder.Stores(None, "", "http://x", "clickhouse")
    answers["org.get"] = _answer(401, code="AUTH_INVALID")
    with pytest.raises(SystemExit, match="refused the harness's token"):
        ladder.prepare_org(signed, NS)
    answers["org.get"] = _answer(403, code="AUTH_INSUFFICIENT")
    with pytest.raises(SystemExit, match="need a server with auth on"):
        ladder.prepare_org(unsigned, NS)
    answers["org.get"] = _answer(500, code="INTERNAL")
    with pytest.raises(SystemExit, match="500") as refused:
        ladder.prepare_org(signed, NS)
    assert "token" not in str(refused.value) and "auth on" not in str(refused.value)


def _clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A clock the ladder's sleeps move."""
    now = [0.0]

    def sleep(s: float) -> None:
        now[0] += s

    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep, time=time.time)
    monkeypatch.setattr(ladder, "time", clock)
    return now


WORK = {"seconds": 12.5, "passes": 4, "outside_passes_s": 3.0}


def _deletion(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    records: Callable[[float], Any],
    work: dict[str, Any] | None = WORK,
) -> tuple[dict[str, Any], float]:
    """The deletion leg's row and the clock at its end, the job's record read off `records`
    at the clock's time, and its work `work`."""
    answers = {
        "org.get": httpx.Response(200, json={"state": "suspended", "version": 2}),
        "org.delete": httpx.Response(200, json={"state": "deleting"}),
    }
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: answers[op])
    lad = _lad(tmp_path)
    lad.stores.env = {"LOOM_ORG_DELETE_INTERVAL_SECONDS": "600"}
    now = _clock(monkeypatch)
    monkeypatch.setattr(ladder, "deletion_record", lambda stores: records(now[0]))
    monkeypatch.setattr(ladder, "deletion_work", lambda stores, record: work)
    monkeypatch.setattr(ladder, "org_residue", lambda stores: {})
    return ladder.deletion_leg(lad, ladder.Point(3000, 3000)), now[0]


def _record(step: str, age_s: float, done: bool = False) -> dict[str, Any]:
    return {
        "step": step,
        "d_s": 900.0,
        "final_sums": None,
        "stop_ms": 1,
        "done_ms": 2 if done else None,
        "age_s": age_s,
    }


def test_the_deletion_is_measured_by_the_jobs_work_once_its_record_completes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # recorded at the job's pass 300 s in; done 2,400 s in
    def records(now: float) -> dict[str, Any] | None:
        if now < 300:
            return None
        return _record("done" if now >= 2400 else "wait", now - 300, done=now >= 2400)

    row, ended = _deletion(monkeypatch, tmp_path, records)
    assert (row["status"], row["seconds"], row["passes"]) == ("completed", 12.5, 4)
    assert row["stop_wait_s"] == 600 + 900  # the default staleness and the record's d_s
    assert row["wall_s"] == ended < 2500
    # the completing pass's status row was never written: the time is not measured
    row, _ = _deletion(monkeypatch, tmp_path, records, work=None)
    assert row["status"] == "completed" and "seconds" not in row
    assert fits._answered(row) == "fail"


def test_a_deletion_that_never_completes_is_read_for_the_servers_own_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    row, ended = _deletion(monkeypatch, tmp_path, lambda now: _record("erase", now))
    assert row["status"] == "erase" and "seconds" not in row
    # the stop wait, two passes of the job, then the work's allowance
    bound = 600 + 900 + 2 * 600 + ladder.DELETION_WORK_S
    assert bound <= ended < bound + 60
    row, ended = _deletion(monkeypatch, tmp_path, lambda now: None)
    assert row["status"] == "not recorded" and ended < 2 * 600 + 60
    row, _ = _deletion(monkeypatch, tmp_path, lambda now: _record("stuck", now))
    assert row["status"] == "stuck" and "seconds" not in row


def test_a_deletion_whose_record_names_a_wait_past_the_limit_ends_the_leg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # a code index worker that had not run a pass before the loads: the job's D is its
    # 14-hour deadline, which the leg reads off the record at the job's first pass
    def records(now: float) -> dict[str, Any] | None:
        return {**_record("wait", now - 300), "d_s": 50_400.0} if now >= 300 else None

    row, ended = _deletion(monkeypatch, tmp_path, records)
    assert "waits 51,000 s" in row["error"] and fits._answered(row) == "fail"
    assert row["wall_s"] == ended < 400


def test_the_deletion_record_and_its_work_read_the_jobs_own_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH(
        {
            "org_deletions": [("done", 900.0, '{"2026-01": {}}', 1000, 9000, 8.0)],
            "system.clusters": [[1]],
            # two passes, 2 s and 3 s
            "worker_status": [(1000, 3000), (8000, 11000)],
            # parts mutated in the first pass and between the two
            "part_log": [(1500, 2500), (2500, 6000)],
        }
    )
    stores = ladder.Stores(ch, "", "http://x", "clickhouse")
    record = ladder.deletion_record(stores)
    assert record is not None
    assert (record["step"], record["d_s"], record["done_ms"]) == ("done", 900.0, 9000)
    assert record["final_sums"] == {"2026-01": {}}
    work = ladder.deletion_work(stores, record)
    assert work == {"seconds": 8.0, "passes": 2, "outside_passes_s": 3.0}
    assert ch.sent[-1][1] == {"stop": 0, "done": 10_000, "db": "loom"}
    assert ("SYSTEM FLUSH LOGS part_log", {}) in ch.sent
    # no status row of the pass that completed it: read for two flushes, then None
    ch.answers["worker_status"] = [(1000, 3000)]
    now = _clock(monkeypatch)
    assert ladder.deletion_work(stores, record) is None
    assert 30 <= now[0] < 40
    # the store's clock a few milliseconds past Loom's: the completing pass is still found
    ch.answers["worker_status"] = [(1000, 3000), (8000, 9000)]
    assert ladder.deletion_work(stores, {**record, "done_ms": 9004}) is not None
    assert ch.sent[-1][1] == {"stop": 0, "done": 10_004, "db": "loom"}


def test_spans_are_covered_once() -> None:
    assert ladder.covered_s([]) == 0
    assert ladder.covered_s([(0, 1000), (500, 1500), (3000, 3500), (3100, 3200)]) == 2.0


class _LocalCH:
    """`query` on clickhouse-local, over the database kept under `path`."""

    def __init__(self, path: Any) -> None:
        self.path = path

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = run(
            ["SET output_format_json_quote_64bit_integers = 0"], sql, parameters, path=self.path
        )
        return SimpleNamespace(result_rows=[list(r.values()) for r in rows])


@needs_clickhouse
def test_the_deletion_work_is_read_off_the_real_tables(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deletion started 40 minutes ago and completed a minute ago: the pass that started
    # its record (2.5 s), one between (10 s), the one that completed it (3 s) and a part its
    # delete mutated between passes (20 s) count; a pass before it, one after it, another
    # worker's, a part of a table the job did not delete from and a part mutated after the
    # deletion do not.
    passes = [
        ("org_delete", -2700, -2699),
        ("org_delete", -2401, -2398.5),
        ("org_delete", -1200, -1190),
        ("org_delete", -62, -59),
        ("org_delete", -30, -29),
        ("usage_fold", -1800, -1200),
    ]
    at = "now64(3) + toIntervalMillisecond({:d})"
    rows = ", ".join(
        f"(generateUUIDv4(), '{w}', 'a', {at.format(int(s * 1000))}, "
        f"{at.format(int(e * 1000))}, 'ok', 1)"
        for w, s, e in passes
    )
    parts = [("deleted", -1800, 20_000), ("kept", -1700, 20_000), ("deleted", -30, 5_000)]
    mutated = ", ".join(
        f"('MutatePart', 'loom', '{t}', today(), now64(6) + toIntervalMillisecond({e * 1000}), "
        f"{ms})"
        for t, e, ms in parts
    )
    run(
        [
            ddl("org_deletions"),
            ddl("worker_status"),
            "INSERT INTO loom.org_deletions (org, stop_from, d_s, step, cursor, rounds, "
            "final_sums, completed_at, version) SELECT 'scale-ladder', "
            "now64(3) - toIntervalSecond(2400), 900, 'done', '', 0, '{\"m\": 1}', "
            "now64(3) - toIntervalSecond(60), 1",
            "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
            f"pass_finished, status, version) VALUES {rows}",
            # the job's delete, which system.mutations names by its tag
            "CREATE TABLE loom.deleted (org String) ENGINE = MergeTree ORDER BY org",
            "INSERT INTO loom.deleted VALUES ('scale-ladder')",
            "DELETE FROM loom.deleted WHERE org = 'scale-ladder' "
            "AND 'loom.org_delete' = 'loom.org_delete'",
            # a stand-in for system.part_log, which clickhouse-local does not write
            "CREATE TABLE loom.part_log (event_type String, database String, table String, "
            "event_date Date, event_time_microseconds DateTime64(6), duration_ms UInt64) "
            "ENGINE = MergeTree ORDER BY tuple()",
            f"INSERT INTO loom.part_log VALUES {mutated}",
        ],
        "SELECT 1",
        path=tmp_path,
    )
    monkeypatch.setattr(ladder, "system_log", lambda ch, log: f"loom.{log}")
    stores = ladder.Stores(_LocalCH(tmp_path), "", "http://x", "clickhouse")
    record = ladder.deletion_record(stores)
    assert record is not None
    assert (record["step"], record["d_s"], record["final_sums"]) == ("done", 900.0, {"m": 1})
    assert record["done_ms"] - record["stop_ms"] == 2_340_000
    assert 2400 <= record["age_s"] < 2460
    work = ladder.deletion_work(stores, record)
    assert work == {"seconds": 35.5, "passes": 3, "outside_passes_s": 20.0}


def test_a_server_that_does_not_count_the_load_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores = ladder.Stores(None, "", "http://x", "clickhouse")
    counted: dict[str, Any] = {"rows": 1000}
    monkeypatch.setattr(ladder, "scope_status", lambda stores, ns: counted)
    ladder.check_served(stores, NS, 1000)
    counted["rows"] = 0
    with pytest.raises(SystemExit, match="does not read the ClickHouse"):
        ladder.check_served(stores, NS, 1000)

    def timed_out(stores: ladder.Stores, ns: str) -> dict[str, Any]:
        request = httpx.Request("POST", "http://x")
        raise httpx.HTTPStatusError("504", request=request, response=httpx.Response(504))

    monkeypatch.setattr(ladder, "scope_status", timed_out)
    ladder.check_served(stores, NS, 1000)  # a count past its deadline is no refusal


# --- the command --------------------------------------------------------------------------


def test_an_env_file_is_read_without_the_shells_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = tmp_path / "pg.env"
    path.write_text("LOOM_CH_HOST=mine\nLOOM_BASE_URL=http://pg\n")
    monkeypatch.setenv("LOOM_CH_HOST", "elsewhere")
    monkeypatch.setenv("LOOM_CH_PASSWORD", "other")
    assert ladder.env_file(str(path)) == {"LOOM_CH_HOST": "mine", "LOOM_BASE_URL": "http://pg"}
    with pytest.raises(SystemExit, match="no such file"):
        ladder.env_file(str(tmp_path / "missing.env"))


def test_the_command_refuses_what_it_could_not_judge() -> None:
    with pytest.raises(SystemExit, match="--predictions"):
        ladder.main(["--rung", "H2", "--spend-approved"])
    with pytest.raises(SystemExit, match="namespace-erasure"):
        ladder.main(["--rung", "smoke", "--leg", "postgres-bytes"])
    with pytest.raises(SystemExit, match="spends money"):
        ladder.main(["--rung", "H1"])


def test_a_hosted_rung_runs_one_server_an_authority_and_no_disk_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    guarded: list[Any] = []
    monkeypatch.setattr(ladder.Guard, "start", lambda self, points: guarded.append(points))
    ran: dict[str, Any] = {}

    def remote(path: str, authority: str) -> ladder.Stores:
        return ladder.Stores(None, "", f"http://{path}", authority)

    def run_on(stores: ladder.Stores, rung: ladder.Rung, *_: Any) -> None:
        ran[stores.authority] = stores.base_url

    checked: list[str] = []
    service = {"replicas": 3, "cpus": 16.0, "memory_gb": 64.0}
    monkeypatch.setattr(ladder, "remote_stores", remote)
    monkeypatch.setattr(ladder, "server_settings", lambda stores, **kw: {})
    monkeypatch.setattr(ladder, "service_size", lambda ch: service)
    monkeypatch.setattr(ladder, "check_stop_wait", lambda stores: checked.append(stores.base_url))
    monkeypatch.setattr(ladder, "run_on", run_on)
    monkeypatch.setattr(ladder, "conclude", lambda *a: 0)
    out = str(tmp_path / "h1.json")
    argv = ["--rung", "H1", "--spend-approved", "--out", out]
    assert ladder.main([*argv, "--env", "postgres=pg.env", "--env", "ch.env"]) == 0
    assert ran == {"clickhouse": "http://ch.env", "postgres": "http://pg.env"}
    assert guarded == []
    assert sorted(checked) == ["http://ch.env", "http://pg.env"]
    with pytest.raises(SystemExit, match="no --env for the clickhouse"):
        ladder.main([*argv, "--env", "postgres=pg.env"])
    # a service that publishes no CPU quota is refused before any spend
    ran.clear()
    service["cpus"] = 0.0
    with pytest.raises(SystemExit, match="CGroupMaxCPU"):
        ladder.main([*argv, "--env", "postgres=pg.env", "--env", "ch.env"])
    assert ran == {}


@pytest.mark.parametrize("rung", ["H1", "smoke"])
def test_stores_whose_database_has_not_applied_the_vectors_in_copy_migration_are_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, rung: str
) -> None:
    # The load stores each chunk as a server that applied the migration does, its vector
    # in its copy row alone, and a server of another build serves `--env` stores.
    monkeypatch.setattr(ladder.Guard, "start", lambda self, points: None)
    ledger = {"loom_bench._migrations": [(0, 1)]}
    ch = _CH(ledger)
    ran: list[str] = []
    monkeypatch.setattr(
        ladder,
        "remote_stores",
        lambda path, authority: ladder.Stores(ch, "", f"http://{path}", authority, "loom_bench"),
    )
    monkeypatch.setattr(
        ladder.httpx,
        "get",
        lambda url, **kw: httpx.Response(
            200,
            json={
                "build_commit": "test-build",
                "storage_authority": "clickhouse",
                "embedding_model": ladder.EMBED_MODEL,
                "embedding_dim_configured": ladder.EMBED_DIM,
                "schema": {"ledger_only": [], "applied": 2, "superseded": 0},
            },
        ),
    )
    monkeypatch.setattr(ladder, "service_size", lambda ch: {"cpus": 16.0})
    monkeypatch.setattr(ladder, "check_stop_wait", lambda stores: None)
    monkeypatch.setattr(ladder, "run_on", lambda stores, *_: ran.append(stores.authority))
    monkeypatch.setattr(ladder, "conclude", lambda *a: 0)
    argv = ["--rung", rung, "--spend-approved", "--authority", "clickhouse", "--env", "ch.env"]
    argv += ["--out", str(tmp_path / "out.json")]

    with pytest.raises(SystemExit, match="migration 441 .chunk_vectors_in_copy.sql") as refused:
        ladder.main(argv)
    assert "whose build applied it" in str(refused.value)
    # refused before any load, on the ledger of the database the env file names
    assert ran == []
    assert [sql for sql, _ in ch.sent if "_migrations" in sql] == [
        "SELECT countIf(endsWith(filename, '_chunk_vectors_in_copy.sql')), "
        "uniqExact(filename) FROM loom_bench._migrations FINAL"
    ]
    ledger["loom_bench._migrations"] = [(1, 2)]
    assert ladder.main(argv) == 0
    assert ran == ["clickhouse"]


async def test_cached_schema_before_vector_copy_migration_refuses_old_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import ch
    from server.core.schema import status

    files = ["440_documents_source_link_index.sql"]
    ledger = files.copy()

    class Client:
        async def query_all(self, sql: str) -> list[dict[str, str]]:
            return [{"filename": name} for name in ledger]

    monkeypatch.setattr(ch, "get_client", Client)
    monkeypatch.setattr(status, "repo_migrations", lambda: files)
    monkeypatch.setattr(status, "repo_baselines", lambda: {})
    monkeypatch.setattr(status, "_cache", {"at": 0.0, "value": None})
    before = await status.schema_status(ttl_s=60, now=100)
    ledger.append("441_chunk_vectors_in_copy.sql")
    stores = ladder.Stores(_CH({"loom._migrations": [(1, 2)]}), "", "http://server", "clickhouse")
    cached = await status.schema_status(ttl_s=60, now=101)
    assert cached == before and cached["ledger_only"] == []
    with pytest.raises(SystemExit, match="migration 441"):
        ladder.check_vectors_in_copy(stores, {"schema": cached})
    refreshed = await status.schema_status(ttl_s=60, now=161)
    assert refreshed["ledger_only"] == [ledger[-1]]
    with pytest.raises(SystemExit, match="migration 441"):
        ladder.check_vectors_in_copy(stores, {"schema": refreshed})
    files.append(ledger[-1])
    current = await status.schema_status(ttl_s=60, now=222)
    ladder.check_vectors_in_copy(stores, {"schema": current})


@pytest.mark.parametrize(
    ("schema", "compatible"),
    [
        pytest.param({"ledger_only": [], "applied": 1, "superseded": 1}, True, id="current-build"),
        pytest.param({"ledger_only": []}, False, id="missing-counts"),
        pytest.param(
            {"ledger_only": ["999_unrelated.sql"], "applied": 1, "superseded": 0},
            True,
            id="unrelated-migration",
        ),
        pytest.param(
            {"ledger_only": ["441_chunk_vectors_in_copy.sql"], "applied": 1, "superseded": 0},
            False,
            id="older-build",
        ),
        pytest.param(None, False, id="missing-schema"),
        pytest.param([], False, id="invalid-schema"),
        pytest.param({}, False, id="missing-ledger-only"),
        pytest.param({"ledger_only": None}, False, id="unknown-ledger"),
        pytest.param({"ledger_only": "not-a-list"}, False, id="invalid-ledger"),
        pytest.param(
            {"ledger_only": [1], "applied": 1, "superseded": 0}, False, id="invalid-filename"
        ),
        pytest.param(
            {"ledger_only": [], "applied": 2, "superseded": 0, "error": "unavailable"},
            False,
            id="schema-error",
        ),
    ],
)
@pytest.mark.parametrize("switch_build", [False, True], ids=["preflight", "before-load"])
def test_the_server_build_must_carry_the_vectors_in_copy_migration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    schema: Any,
    compatible: bool,
    switch_build: bool,
) -> None:
    ch = _CH({"loom_bench._migrations": [(1, 2)]})
    ran: list[str] = []
    monkeypatch.setattr(
        ladder,
        "remote_stores",
        lambda path, authority: ladder.Stores(ch, "", "http://server", authority, "loom_bench"),
    )
    health: dict[str, Any] = {
        "build_commit": "test-build",
        "storage_authority": "clickhouse",
        "embedding_model": ladder.EMBED_MODEL,
        "embedding_dim_configured": ladder.EMBED_DIM,
    }
    if schema is not None:
        health["schema"] = schema
    asked: list[str] = []

    def get(url: str, **kwargs: Any) -> httpx.Response:
        assert url == "http://server/v1/health"
        asked.append(url)
        if switch_build and len(asked) == 1:
            current = {"ledger_only": [], "applied": 2, "superseded": 0}
            return httpx.Response(200, json={**health, "schema": current})
        return httpx.Response(200, json=health)

    monkeypatch.setattr(ladder.httpx, "get", get)
    monkeypatch.setattr(ladder, "service_size", lambda ch: {"cpus": 16.0})
    monkeypatch.setattr(ladder, "check_stop_wait", lambda stores: None)
    monkeypatch.setattr(ladder, "run_rung", lambda lad, legs: ran.append(lad.stores.authority))
    monkeypatch.setattr(ladder, "conclude", lambda *a: 0)
    argv = ["--rung", "H1", "--spend-approved", "--authority", "clickhouse", "--env", "ch.env"]
    argv += ["--out", str(tmp_path / "out.json")]

    if compatible:
        assert ladder.main(argv) == 0
        assert ran == ["clickhouse"]
    else:
        with pytest.raises(SystemExit, match="test-build.*migration 441"):
            ladder.main(argv)
        assert ran == []
    assert len(asked) == (2 if compatible or switch_build else 1)


def _workers_status(monkeypatch: pytest.MonkeyPatch, enabled: dict[str, bool]) -> list[Any]:
    """`/v1/admin/workers.status` answering `enabled`; the requests it took."""
    asked: list[Any] = []

    def get(url: str, **kw: Any) -> httpx.Response:
        asked.append((url, kw["headers"]))
        workers = {name: {"enabled": on} for name, on in enabled.items()}
        return httpx.Response(200, json={"workers": workers}, request=httpx.Request("GET", url))

    monkeypatch.setattr(ladder.httpx, "get", get)
    return asked


def test_a_server_whose_org_deletion_would_wait_hours_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled = {
        "org_delete": True,
        "code_scip_full": True,
        "never_ran": True,
        "switched_off": False,
    }
    asked = _workers_status(monkeypatch, enabled)
    # each worker's longest deadline over its instances' last passes
    deadlines = [
        ("org_delete", 900.0),
        ("code_scip_full", 50_400.0),
        ("switched_off", 90_000.0),
    ]
    stores = ladder.Stores(_CH({"worker_status": deadlines}), "", "http://x", "postgres")
    stores.tokens = Tokens(ops={"a": "1"}, admin={"Authorization": "Bearer p"})
    with pytest.raises(SystemExit, match="code_scip_full") as refused:
        ladder.check_stop_wait(stores)
    assert "51,000 s" in str(refused.value) and "switched_off" not in str(refused.value)
    assert asked == [("http://x/v1/admin/workers.status", {"Authorization": "Bearer p"})]
    enabled["code_scip_full"] = False
    ladder.check_stop_wait(stores)  # 600 s of staleness and 900 s of D
    stores.env = {"LOOM_JWT_REVOCATION_MAX_STALE_SECONDS": "3000"}
    with pytest.raises(SystemExit, match="org_delete"):
        ladder.check_stop_wait(stores)


@needs_clickhouse
def test_the_stop_wait_reads_every_instances_last_pass_as_the_job_does(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The server restarted under a new label after its instance_transfer deadline was
    # lowered: the old label's last pass still sets the job's D. A pass a later one of its
    # instance replaced, and one older than 7 days, do not.
    passes = [
        ("instance_transfer", "old", -3600, 21_600, 1),
        ("instance_transfer", "new", -60, 900, 2),
        ("org_delete", "new", -7200, 90_000, 1),
        ("org_delete", "new", -60, 900, 2),
        ("usage_fold", "new", -8 * 86400, 90_000, 1),
    ]
    rows = ", ".join(
        f"(generateUUIDv4(), '{w}', '{label}', now64(3) + toIntervalSecond({at}), "
        f"now64(3) + toIntervalSecond({at + 1}), 'ok', {deadline}, {version})"
        for w, label, at, deadline, version in passes
    )
    run(
        [
            ddl("worker_status"),
            "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
            f"pass_finished, status, deadline_s, version) VALUES {rows}",
        ],
        "SELECT 1",
        path=tmp_path,
    )
    on = ("instance_transfer", "org_delete", "usage_fold")
    _workers_status(monkeypatch, dict.fromkeys(on, True))
    stores = ladder.Stores(_LocalCH(tmp_path), "", "http://x", "clickhouse")
    with pytest.raises(SystemExit, match=r"22,200 s .*instance_transfer\)"):
        ladder.check_stop_wait(stores)


class _CH:
    """A ClickHouse client that answers by the statement's text and records each one."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self.answers = answers
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def command(self, sql: str, **kw: Any) -> None:
        self.sent.append((sql, kw))

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, parameters or {}))
        rows = next(v for k, v in self.answers.items() if k in sql)
        return SimpleNamespace(result_rows=rows)


@pytest.mark.parametrize("replicas", [1, 3])
def test_each_row_records_the_services_size(replicas: int, tmp_path: Any) -> None:
    ch = _CH(
        {
            "system.clusters": [[replicas]],
            "asynchronous_metrics": [
                ("CGroupMaxCPU", 16.0),
                ("CGroupMemoryTotal", 64e9),
                ("OSMemoryTotal", 256e9),
            ],
            "version()": [["26.1"]],
        }
    )
    service = ladder.service_size(ch)
    assert service == {"replicas": replicas, "cpus": 16.0, "memory_gb": 64.0}
    read = next(sql for sql, _ in ch.sent if "asynchronous_metrics" in sql)
    assert ("clusterAllReplicas" in read) == (replicas > 1)
    lad = _lad(tmp_path)
    lad.stores.ch, lad.service = ch, service
    assert lad.row("ingest", ladder.Point(1000, 1000))["service"] == service
    # no cgroup memory limit: the host's
    ch.answers["asynchronous_metrics"] = [("CGroupMaxCPU", 16.0), ("OSMemoryTotal", 61e9)]
    assert ladder.service_size(ch)["memory_gb"] == 61.0


@pytest.mark.parametrize("replicas", [1, 3])
def test_search_costs_read_the_query_log_of_every_replica(replicas: int) -> None:
    ch = _CH(
        {
            "system.clusters": [[replicas]],
            "query_log": [("a", 2000, 10, 100, 2, 3, 1), ("b", 4000, 30, 300, 4, 5, 0)],
        }
    )
    got = ladder.statement_costs(ch, "p")
    assert (got["searches_logged"], got["searches_reading_codes"], got["cpu_ms"]) == (2, 1, 3.0)
    flush = next(sql for sql, _ in ch.sent if "FLUSH LOGS" in sql)
    read = next(sql for sql, _ in ch.sent if "GROUP BY rid" in sql)
    if replicas > 1:
        assert "ON CLUSTER 'default'" in flush
        assert "clusterAllReplicas('default', system.query_log)" in read
    else:
        assert "ON CLUSTER" not in flush
        assert "FROM system.query_log" in read


def test_a_hosted_rung_measures_bytes_with_no_final_merge_and_counts_its_namespace() -> None:
    ch = _CH(
        {
            "has_lightweight_delete": [("chunks",)],
            "sum(bytes_on_disk)": [
                ("documents", 2000),
                ("chunks", 80_000),
                ("chunk_vectors_3", 5000),
            ],
            "count()": [[10]],
        }
    )
    stores = ladder.Stores(ch, "", "http://x", "clickhouse")
    got = ladder.store_bytes(stores, NS, final=False)
    # A chunk row's bytes take in every document graph table a namespace's index may be in.
    assert (got["clickhouse_bytes_per_doc"], got["clickhouse_bytes_per_chunk"]) == (200, 8500)
    read = next(sql for sql, _ in ch.sent if "sum(bytes_on_disk)" in sql)
    assert all(f"'{t.removeprefix('loom.')}'" in read for t in DOCUMENT_INDEX.tables)
    assert not any("OPTIMIZE" in sql for sql, _ in ch.sent)
    assert [sql for sql, _ in ch.sent if "APPLY DELETED MASK" in sql] == [
        "ALTER TABLE loom.chunks APPLY DELETED MASK"
    ]
    counted = [kw for sql, kw in ch.sent if sql.startswith("SELECT count()")]
    assert counted and all(kw == {"org": ladder.ORG, "ns": NS} for kw in counted)


# --- a point ------------------------------------------------------------------------------


def test_the_ivf_leg_runs_first_and_recall_is_read_against_the_exact_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    order: list[str] = []
    hits = {
        "exact": {0: [("a", 0), ("b", 0)]},
        "ivf": {0: [("a", 0), ("c", 0)]},
        "hnsw": {0: [("b", 0), ("a", 0)]},
    }

    def method_leg(lad: ladder.Ladder, point: ladder.Point, method: str) -> dict[str, Any]:
        order.append(method)
        lad.answers.setdefault(point.namespace, {})[method] = hits[method]
        return lad.row(fits.leg_of(method), point, rates=[])

    monkeypatch.setattr(ladder, "method_leg", method_leg)
    monkeypatch.setattr(ladder, "load", lambda *a, **k: {"chunk_rows": 1000})
    monkeypatch.setattr(ladder, "check_served", lambda stores, ns, rows: None)
    monkeypatch.setattr(ladder, "store_bytes", lambda *a, **k: {})
    monkeypatch.setattr(ladder, "post", lambda stores, op, body: None)
    lad = _lad(tmp_path)
    ladder.run_point(lad, ladder.Point(1000, 1000), ["method-exact", "method-hnsw", "method-ivf"])
    assert order == ["ivf", "exact", "hnsw"]
    saved = {r["leg"]: r for r in json.loads((tmp_path / "out.json").read_text())["rows"]}
    assert saved["method-ivf"]["recall_at_10"] == 0.5
    assert saved["method-hnsw"]["recall_at_10"] == 1.0
    assert "recall_at_10" not in saved["method-exact"]


# --- the guard ----------------------------------------------------------------------------


def _guard(free_gb: float, memory_gb: float = 30.0) -> ladder.Guard:
    def statvfs(_path: str) -> Any:
        return SimpleNamespace(f_bavail=int(free_gb * ladder.GB / 4096), f_frsize=4096)

    return ladder.Guard("/", statvfs=statvfs, meminfo=lambda: memory_gb)


def test_the_guard_refuses_a_point_the_free_disk_does_not_hold() -> None:
    points = [ladder.Point(10**5, 10**5), ladder.Point(10**6, 10**6)]
    need = ladder.DISK_STOP_GB + ladder.peak_bytes(points[-1]) / ladder.GB
    _guard(need + 1).start(points)
    with pytest.raises(SystemExit, match="lower --chunks"):
        _guard(need - 1).start(points)
    with pytest.raises(SystemExit, match="memory available"):
        _guard(need + 1, memory_gb=2).start(points)


def test_the_guard_stops_a_load_below_its_floors() -> None:
    _guard(ladder.DISK_STOP_GB + 1).check()
    with pytest.raises(SystemExit, match="the load stopped"):
        _guard(ladder.DISK_STOP_GB - 1).check()
    with pytest.raises(SystemExit, match="the load stopped"):
        _guard(100, memory_gb=ladder.MEMORY_STOP_GB - 1).check()


# --- the local stack ----------------------------------------------------------------------


def _args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    local.add_local_args(p)
    return p.parse_args([])


def test_a_failed_start_removes_everything_the_stack_started_by_its_exact_name() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        if cmd[-1] == "migrate":
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)

    stack = local.LocalStack("postgres", _args(), run=fake_run, spawn=pytest.fail)
    with pytest.raises(subprocess.CalledProcessError), stack:
        pass
    assert calls[-3:] == [
        ["docker", "rm", "-f", "-v", stack.pg_name],
        ["docker", "network", "rm", f"{stack.pg_name}-net"],
        ["docker", "rm", "-f", "-v", stack.ch_name],
    ]
    assert stack.started == []


def test_a_server_that_never_serves_still_leaves_no_container(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local.time, "sleep", lambda _s: None)
    calls: list[list[str]] = []
    args = _args()
    args.server_log_dir = str(tmp_path)

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    exited = SimpleNamespace(poll=lambda: 1, pid=0)
    stack = local.LocalStack(
        "clickhouse",
        args,
        run=fake_run,
        spawn=lambda *a, **k: exited,
        healthy=lambda url, label: False,
    )
    with pytest.raises(SystemExit, match="did not serve"), stack:
        pass
    assert calls[-1] == ["docker", "rm", "-f", "-v", stack.ch_name]
    assert not any("network" in c for c in calls)


def _started_stack(tmp_path: Any, calls: list[list[str]]) -> local.LocalStack:
    args = _args()
    args.server_log_dir = str(tmp_path)

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    exited = SimpleNamespace(poll=lambda: 0, pid=0)  # nothing left to stop
    return local.LocalStack(
        "postgres",
        args,
        run=fake_run,
        spawn=lambda *a, **k: exited,
        healthy=lambda url, label: True,
    )


def test_a_failure_midway_removes_everything_and_closes_the_log(tmp_path: Any) -> None:
    calls: list[list[str]] = []
    stack = _started_stack(tmp_path, calls)
    with pytest.raises(RuntimeError, match="midway"), stack:
        assert stack.log is not None
        raise RuntimeError("a leg failed midway")
    assert calls[-3:] == [
        ["docker", "rm", "-f", "-v", stack.pg_name],
        ["docker", "network", "rm", f"{stack.pg_name}-net"],
        ["docker", "rm", "-f", "-v", stack.ch_name],
    ]
    assert stack.log is None


def test_a_sigterm_midway_still_removes_everything(tmp_path: Any) -> None:
    calls: list[list[str]] = []
    before = signal.getsignal(signal.SIGTERM)
    stack = _started_stack(tmp_path, calls)
    with pytest.raises(SystemExit, match="signal"), stack:
        # the handler is the stack's, so the signal below cannot end the test process
        assert signal.getsignal(signal.SIGTERM) is local._stopped
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
    assert calls[-1] == ["docker", "rm", "-f", "-v", stack.ch_name]
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_server_runs_with_auth_on_and_the_issuer_the_harness_signs_with() -> None:
    from server.settings import settings

    env = local.LocalStack("clickhouse", _args()).server_env()
    assert env["LOOM_AUTH_REQUIRED"] == "true"
    assert (env["LOOM_JWT_ISSUER"], env["LOOM_JWT_AUDIENCE"]) == (
        settings.jwt_issuer,
        settings.jwt_audience,
    )


def test_a_postgres_stack_commits_on_its_primary_alone() -> None:
    assert local.LocalStack("postgres", _args()).server_env()["LOOM_PG_DURABILITY"] == "local"
    assert "LOOM_PG_DURABILITY" not in local.LocalStack("clickhouse", _args()).server_env()


@pytest.mark.parametrize("authority", ladder.BOTH)
def test_the_stacks_workers_hold_an_org_deletions_stop_wait_to_a_quarter_hour(
    authority: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import TypeAdapter

    from server.settings import Settings, settings
    from server.workers import registry

    env = local.LocalStack(authority, _args()).server_env()
    for key, raw in env.items():
        name = key.removeprefix("LOOM_").lower()
        known = Settings.model_fields.get(name)
        if known is not None and known.annotation is not None:
            monkeypatch.setattr(settings, name, TypeAdapter(known.annotation).validate_python(raw))
    assert settings.org_delete_interval_seconds == local.ORG_DELETE_INTERVAL_S
    longest = max(registry.pass_deadline_seconds(n) for n in registry.enabled_worker_names())
    # a worker that may pass for longer joins OFF_WORKERS, or is held to MAX_PASS_S
    assert longest <= local.MAX_PASS_S


def test_the_server_gets_none_of_the_callers_loom_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOOM_CH_HOST", "elsewhere")
    monkeypatch.setenv("PATH", "/bin")
    env = local.child_env({"LOOM_CH_PORT": "1"})
    assert "LOOM_CH_HOST" not in env
    assert (env["LOOM_CH_PORT"], env["PATH"]) == ("1", "/bin")


class _ErasureRows:
    """An erasure's ledger census and residue, and its `erasure.completed` audit row's
    steps."""

    def __init__(self, census: str, residue: str, steps: list[dict[str, Any]] | None) -> None:
        self.census, self.residue, self.steps = census, residue, steps

    def query(self, sql: str, *, parameters: dict[str, Any]) -> Any:
        assert parameters == {"id": "e-1"}, parameters
        if ".erasure_requests" in sql:
            rows: list[tuple[str, ...]] = [(self.census, self.residue)]
        else:
            assert ".audit_log" in sql and "'erasure.completed'" in sql, sql
            rows = [] if self.steps is None else [(json.dumps(self.steps),)]
        return SimpleNamespace(result_rows=rows)


def _figures(rows: _ErasureRows) -> Any:
    return ladder.ledger_figures(SimpleNamespace(ch=rows, loom_db="loom"), "e-1")  # type: ignore[arg-type]


def test_a_withheld_namespace_erasure_is_counted_from_its_stored_rows() -> None:
    steps = [{"step": "chunks.supersede", "rows_affected": 7}]
    census = json.dumps({"loom.chunks": 0, "loom.memory": 2})
    assert _figures(_ErasureRows(census, json.dumps({"loom.memory": 2}), steps)) == (
        {"loom.chunks": 0, "loom.memory": 2},
        {"loom.memory": 2},
        {"chunks.supersede": 7},
    )
    # A failed run whose census left a store uncounted keeps its residue and no census.
    left = json.dumps({"loom.memory": 1, "loom.chunks": 0})
    assert _figures(_ErasureRows("", left, None)) == ({}, {"loom.memory": 1}, {})
    # A row written before its census, and a run that wrote no completed row.
    assert _figures(_ErasureRows("", "", None)) == ({}, {}, {})
